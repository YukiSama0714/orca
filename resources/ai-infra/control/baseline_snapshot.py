"""Verify the sealed G2 snapshot and the candidates that refer to it."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

import admission
from admission import checked_parents, hash_format, identity, safe_file
from comparison import (
    MAX_FAMILY_ROOTS, MAX_SQLITE_ROW_BYTES, MAX_VARIANTS, ReadBudget, bounded_tree_files,
    compare_variants, digest_file_streaming, environment_comparability,
)
import dispatch_lineage
from materials import digest
from pilot import encoded, require, stage_id
import plan_head
from ssh_target import validate_target
from stage_catalog import FORK_CAPABILITY
from task_inputs import latest_optional


WAL_ERROR = "WAL-mode workflow database is not supported for byte-preserving read-only access"
FAMILY_FIELDS = (
    "baseline_family_key", "source_run", "baseline_ref", "replication_ref", "plan_ref", "approval_ref", "template",
)


class PendingBaselineReplanError(ValueError):
    pass


def _check_physical_dir(path, label):
    path = Path(path)
    require(not path.is_symlink() and path.is_dir(), label + " must be a physical directory")
    return path.resolve(strict=True)


def _validate_sqlite_rollback_db(root):
    dbpath = safe_file(root, "workflow.sqlite")
    require(not any(os.path.lexists(dbpath.with_name(dbpath.name + suffix)) for suffix in ("-wal", "-shm")), WAL_ERROR)
    with dbpath.open("rb") as file:
        header = file.read(20)
    require(len(header) == 20 and header[:16] == b"SQLite format 3\0", "invalid workflow database")
    require(2 not in header[18:20], WAL_ERROR)
    return dbpath


def validate_workflow_database(root):
    dbpath = root / "workflow.sqlite"
    journal = root / "workflow.sqlite-journal"
    if os.path.lexists(journal):
        safe_file(root, journal.name)
    if not os.path.lexists(dbpath):
        return False
    safe_file(root, dbpath.name)
    if not dbpath.stat().st_size:
        return False
    _validate_sqlite_rollback_db(root)
    return True


def _read_sqlite_state_readonly(root, budget):
    require(validate_workflow_database(root), "no AI Infra run at selected location")
    dbpath = root / "workflow.sqlite"
    limit = min(MAX_SQLITE_ROW_BYTES, budget.remaining_bytes)
    with closing(sqlite3.connect(dbpath.resolve().as_uri() + "?mode=ro", timeout=15, uri=True)) as db:
        require(db.execute("PRAGMA encoding").fetchone() == ("UTF-8",), "workflow database is not UTF-8")
        row = db.execute(
            "SELECT length(CAST(body AS BLOB)), CASE WHEN length(CAST(body AS BLOB)) <= ? "
            "THEN body ELSE NULL END FROM workflow WHERE id=1", (limit,),
        ).fetchone()
    require(row and type(row[0]) is int and row[0] <= limit and isinstance(row[1], str),
            "workflow record exceeds read budget")
    budget.charge_bytes(row[0])
    state = json.loads(row[1])
    require(isinstance(state, dict) and isinstance(state.get("stages"), list), "invalid workflow record")
    return state


def verified_stage_criteria_sha(run_root, stage, budget):
    stage = identity(stage)
    names = [f"control/{folder}/{stage}.json" for folder in ("preflight", "mounts", "specs")]
    paths = [safe_file(run_root, name) if os.path.lexists(run_root / name) else None for name in names]
    if not all(paths):
        return None
    pre, mount, spec = [budget.read_file(path) for path in paths]
    preflight, mounts, assignment = [json.loads(raw) for raw in (pre, mount, spec)]
    require(digest(mount) == preflight["mounts_sha256"] and digest(spec) == mounts["spec_sha256"]
            and preflight["stage"] == mounts["stage"] == assignment["stage"] == stage,
            "criteria mount proof changed")
    sha = mounts["files"].get("criteria.json")
    return hash_format(sha) if sha is not None else None


def has_pending_replan(state, rep_ref, current_plan=None):
    return any(d.get("gate") == "G2" and d.get("decision") == "replan_baseline"
               and d.get("subjects", {}).get(rep_ref["stage"]) == rep_ref["sha256"] for d in state["decisions"]) or any(
        row["role"] == "plan" and row["status"] != "sealed"
        and (row["parents"].get("replication") == rep_ref["stage"] or
             current_plan is not None and row["parents"].get("previous_plan") == current_plan)
        for row in state["stages"]
    )


def _effective_facts(root, lock, budget):
    expected = dict(lock["facts"])
    if lock["meta"].get("factsConversation"):
        confirmation = json.loads(budget.read_file(safe_file(root, "control/fact-confirmation.json")))
        token = identity(confirmation["token"])
        raw = budget.read_file(safe_file(root, "decisions/" + token + ".json"))
        record = json.loads(raw)
        require(digest(raw) == confirmation["decisionSha256"]
                and (record["gate"], record["decision"], record["token"]) == ("facts", "confirm", token),
                "shared facts require verified user confirmation")
        expected["BRIEF.md"] = hash_format(record["briefSha256"])
    require(not (root / "origin").is_symlink(), "source origin is a symlink")
    facts = bounded_tree_files(root / "origin/facts", budget)
    require(facts and {name: digest(raw) for name, raw in facts.items()} == expected, "frozen facts changed")
    return expected


def _verify_pairs(root, state, records, budget):
    rows = {row["id"]: row for row in state["stages"]}
    drafts = {stage for stage, (_, receipt, _) in records.items() if receipt["kind"] in ("gemini_draft", "opus_draft")}
    while drafts:
        stage = min(drafts)
        pair = identity(rows[stage]["pair"])
        raw = budget.read_file(safe_file(root, "pairs/" + pair + ".json"))
        require(digest(raw) == state.get("publishedPairs", {}).get(pair), "source draft pair was not jointly released")
        release = json.loads(raw)
        require(release["pair"] == pair and len(release["authors"]) == 2, "invalid draft pair release")
        authors = release["authors"]
        stages = {identity(author["stage"]) for author in authors}
        require(stages <= drafts and {records[s][1]["kind"] for s in stages} == {"gemini_draft", "opus_draft"}
                and len({author["session"] for author in authors}) == 2, "draft pair ancestry or independence differs")
        for author in authors:
            s = author["stage"]
            sha, receipt, _ = records[s]
            require(author["sha256"] == sha and author["session"] == receipt["done"]["session"]
                    and author["dispatchId"] == receipt["done"]["dispatch"] and rows[s]["pair"] == pair
                    and rows[s]["packetSha"] == release["packetSha"], "draft pair release differs from sealed authors")
        if "blindSlots" in release:
            require(set(release["blindSlots"]) == {"proposal_a", "proposal_b"}
                    and set(release["blindSlots"].values()) == stages, "invalid blind draft slots")
        drafts.difference_update(stages)


def _verify_fcfs(root, store, baseline, replication, expected_raw, budget):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "experiments/fcfs"))
    try:
        from check_raw import verify
        from reconcile import reconcile
    finally:
        sys.path.pop(0)

    cache = {}

    def preload(path):
        if path not in cache:
            cache[path] = budget.read_file(safe_file(root, path.relative_to(root).as_posix()))
        return cache[path]

    preload(root / "origin/facts/provenance.json")
    for stage in (baseline, replication):
        folder = store / "stages" / stage
        receipt = json.loads(preload(folder / "receipt.json"))
        preload(folder / "files/results.json")
        preload(store / "stages" / identity(receipt["parents"]["plan"]["stage"]) / "files/bench.py")
        if "execution_target_sha256" in receipt:
            preload(folder / "files/remote-execution.json")
        prior, seen = receipt.get("technical_repair"), set()
        while prior:
            ident = stage_id(prior["stage"])
            require(ident not in seen, "cyclic FCFS technical repair")
            seen.add(ident)
            control = store.parent
            for name in (f"rejected/{ident}/decision.json", f"rejected/{ident}/files/results.json",
                         f"native/{ident}.done.json"):
                preload(control / name)
            prior = json.loads(preload(control / "specs" / (ident + ".json"))).get("technical_repair")
    try:
        report = reconcile(store, baseline, replication, read_file=cache.__getitem__)
        report["raw_checks"] = [verify(store, root / "origin/facts", stage, read_file=cache.__getitem__)
                                 for stage in (baseline, replication)]
    except AssertionError as error:
        raise ValueError("FCFS raw checks failed") from error
    require(report == json.loads(expected_raw), "FCFS reconciliation differs from the committed comparison")


def _verify_baseline_refs(fork, records):
    def reference(role, kind=None):
        ref = fork[admission.FORK_REFS[role]]
        sha, receipt, _ = records[ref["stage"]]
        require(sha == ref["sha256"] and receipt["kind"] == (kind or role), "baseline role or receipt differs: " + role)
        return receipt

    plan, approval = reference("plan"), reference("approval", "review")
    baseline, replica = reference("baseline"), reference("replication")
    reference("metrics")
    for role, receipt in (("baseline", baseline), ("replication", replica)):
        require(all(receipt["parents"].get(key) == fork[key + "_ref"] for key in ("plan", "approval")),
                role + " binds a different plan or approval")
    require(replica["parents"]["baseline"] == fork["baseline_ref"]
            and approval["parents"]["plan"] == fork["plan_ref"] and plan["parents"]["metrics"] == fork["metrics_ref"]
            and approval["decision"] == {"verdict": "approved", "subject_sha256": fork["plan_ref"]["sha256"]},
            "approval or measurement is for a different frozen plan")
    require(len({record["done"]["session"] for record in (plan, approval, baseline, replica)}) == 4,
            "baseline plan, approval and measurements need independent sessions")
    for record in (plan, approval, baseline, replica):
        done = record["done"]
        require(done["completed"] is True and done["outcome"] == "succeeded"
                and (done["run"], done["stage"]) == (record["run"], record["stage"]),
                "baseline stage has no matching successful native completion")
    if fork["analysis_ref"] is not None:
        analysis = reference("baseline_analysis")
        require(all(analysis["parents"].get(key) == fork[key + "_ref"] for key in ("plan", "baseline", "replication")),
                "baseline analysis refers to a different snapshot")
    for receipt in (baseline, replica):
        remote = receipt.get("remote_execution")
        if fork["source_execution_target_sha256"]:
            require(remote and remote.get("target_sha256") == fork["source_execution_target_sha256"]
                    and remote.get("facts_sha256") == fork["facts_sha256"], "SSH baseline evidence differs from frozen inputs")
        else:
            require(remote is None, "local baseline declares remote evidence")
    return baseline, replica


def verify_source_baseline(source_root, *, budget=None, preloaded_request=None):
    root = _check_physical_dir(source_root, "source Run")
    budget = budget if budget is not None else ReadBudget()
    state = _read_sqlite_state_readonly(root, budget)
    store = root / "control/store"
    read_file = budget.read_file

    def raw(name, sha=None):
        content = read_file(safe_file(root, name))
        if sha is not None:
            require(digest(content) == hash_format(sha), "frozen source artifact changed: " + name)
        return content

    def record(name):
        return json.loads(raw(name))

    lock_bytes = raw("control/input-lock.json")
    lock = json.loads(lock_bytes)
    meta = lock["meta"]
    initialized = record("control/initialized.json")
    require(initialized["input_lock_sha256"] == digest(lock_bytes) and meta == record("control/run-meta.json"),
            "source input lock or run metadata changed")
    request = record("origin/request.json") if preloaded_request is None else json.loads(preloaded_request)
    run_dir_id, native_id = stage_id(state["id"]), identity(meta["run"])
    require((request["id"], request["runId"], request["workspace"], request["workspaceId"], request["terminal"])
            == (run_dir_id, native_id, meta["workspace"], meta["workspaceId"], meta["terminal"]),
            "source Run request differs from frozen metadata")
    require(state.get("workspaceId") == request["workspaceId"], "source Run workspace differs from frozen metadata")
    anchor = record("control/store/anchor/anchor.json")
    for field in ("workflow_version", "workflow_sha256", "goal_sha256", "execution_target_sha256", "baseline_fork_sha256"):
        require((field in lock) == (field in anchor) and lock.get(field) == anchor.get(field) == initialized.get(field),
                "source input lock differs from Run anchor: " + field)
    require(anchor["run"] == initialized["run"] == native_id and anchor["workflow_version"] == "1.9",
            "unsupported workflow version or Run anchor")
    require(os.path.lexists(store / "anchor/baseline-fork.json") == ("baseline_fork_sha256" in anchor)
            == ("source_goal_sha256" in lock) == (FORK_CAPABILITY in lock.get("capabilities", ())),
            "source baseline fork differs from input lock")
    raw("control/store/anchor/workflow.md", hash_format(anchor["workflow_sha256"]))
    goal = raw("control/store/anchor/goal.md", hash_format(anchor["goal_sha256"]))
    require(goal == raw("origin/goal.md") == request["goal"].encode() == state["goal"].encode(), "frozen source goal changed")
    target_sha = anchor.get("execution_target_sha256")
    require(os.path.lexists(store / "anchor/execution-target.json") == (target_sha is not None), "SSH target differs from source anchor")
    if target_sha is not None:
        target = validate_target(json.loads(raw("control/store/anchor/execution-target.json", target_sha)))
        require(target == validate_target(request["executionTarget"]), "SSH target differs from source request")
        require(target["source_root"], "SSH baseline requires the remote source checkout")
    else:
        target = None
        require(request.get("executionTarget") is None, "source request declares a different execution target")
    facts = _effective_facts(root, lock, budget)
    template = state["template"]
    require(template in ("vllm", "fcfs") and ("template" not in meta or template == meta["template"]),
            "source template differs from input lock")
    require(template != "fcfs" or "provenance.json" in facts, "FCFS baseline is missing frozen provenance")
    criteria = state.get("criteria")
    require(isinstance(criteria, list) and criteria, "source Run has no approved criteria")
    inherited_sha = digest(encoded(criteria))
    memo = {}

    def stream(path):
        return digest_file_streaming(path, budget)

    def parents(refs, fork=None):
        return checked_parents(store, {**anchor, "stage": ":snapshot:", "parents": refs}, anchor=anchor,
                               fork=fork, memo=memo, file_digest=stream, read_file=read_file)

    if "baseline_fork_sha256" in anchor:
        installed, _ = admission.load_baseline_fork(store, lock["baseline_fork_sha256"], anchor=anchor, read_file=read_file)
        require(installed["facts_sha256"] == facts and installed["template"] == template
                and installed["source_execution_target_sha256"] == target_sha
                and installed["source_goal_sha256"] == lock["source_goal_sha256"], "fork inputs differ from the canonical baseline")
        raw("control/source-goal.md", installed["source_goal_sha256"])
        refs = {"replication": installed["replication_ref"]}
        if has_pending_replan(state, refs["replication"]):
            raise PendingBaselineReplanError("source Run has an uncommitted baseline replan")
        if installed["analysis_ref"] is not None:
            refs["analysis"] = installed["analysis_ref"]
        parents(refs, installed)
        require({stage: entry[0] for stage, entry in memo.items()} == installed["imported_stages"],
                "manifest differs from the complete imported ancestry")
        manifest = {**installed, "parent_run_dir_id": run_dir_id, "inherited_criteria_sha256": inherited_sha}
    else:
        chain = plan_head.chain(store, anchor, memo=memo, file_digest=stream, read_edge=read_file)
        require(chain, "source Run has no committed plan head")
        plan_ref = chain[-1]
        replication = latest_optional(state, "replication")
        require(replication and replication.get("summarySha"), "source Run has no committed baseline comparison")
        rep_ref = {"stage": replication["id"], "sha256": replication["sha256"]}
        if has_pending_replan(state, rep_ref, plan_ref["stage"]):
            raise PendingBaselineReplanError("source Run has an uncommitted baseline replan")
        replica = parents({"replication": rep_ref})["replication"]
        require(replica["parents"]["plan"] == plan_ref, "replication is for an older baseline plan")
        baseline_ref, approval_ref = (replica["parents"][key] for key in ("baseline", "approval"))
        require(dispatch_lineage.review_chain(
            store, plan_ref, read_file=lambda path: read_file(safe_file(store, path.relative_to(store).as_posix())),
        )[1] == approval_ref["stage"], "approval does not belong to the authoritative review chain")
        plan = memo[plan_ref["stage"]][1]
        analysis_ref = None
        links = {"replication": rep_ref, "baseline": baseline_ref, "plan": plan_ref}
        for row in reversed(state["stages"]):
            if row["role"] == "baseline_analysis" and row["status"] == "sealed" and all(
                row["parents"].get(key) == ref["stage"] for key, ref in links.items()
            ):
                candidate = {"stage": row["id"], "sha256": row["sha256"]}
                analysis = parents({"analysis": candidate})["analysis"]
                require(all(analysis["parents"].get(key) == ref for key, ref in links.items()),
                        "baseline analysis differs from its sealed workflow row")
                analysis_ref = candidate
                break
        imported = {}
        pending = [rep_ref, *([analysis_ref] if analysis_ref else [])]
        while pending:
            ref = pending.pop()
            stage = ref["stage"]
            if stage in imported:
                continue
            sha, receipt, _ = memo[stage]
            handoff = admission.read_sealed_json(store, ref, receipt, "handoff.json", read_file) if (
                receipt["kind"] in ("design_arbiter", "deadlock_triage")) else None
            admission.check_importable(receipt, handoff)
            imported[stage] = sha
            pending.extend(receipt["parents"].values())
        _verify_pairs(root, state, {stage: memo[stage] for stage in imported}, budget)
        manifest = admission.validate_baseline_fork({
            "version": 1, "source_run": native_id, "root_run_dir_id": run_dir_id, "parent_run_dir_id": run_dir_id,
            "baseline_family_key": admission.baseline_family_key(native_id, baseline_ref, rep_ref),
            "template": template, "source_goal_sha256": anchor["goal_sha256"],
            "source_workflow_sha256": anchor["workflow_sha256"], "source_execution_target_sha256": target_sha,
            "facts_sha256": facts, "baseline_criteria_sha256": verified_stage_criteria_sha(root, plan_ref["stage"], budget),
            "inherited_criteria_sha256": inherited_sha, "baseline_ref": baseline_ref, "replication_ref": rep_ref,
            "plan_ref": plan_ref, "approval_ref": approval_ref, "metrics_ref": plan["parents"]["metrics"],
            "analysis_ref": analysis_ref, "comparison_md_sha256": replication["summarySha"],
            "fcfs_comparison_sha256": replication["fcfsSha"] if template == "fcfs" else None,
            "imported_stages": imported,
        })
    baseline, replica = _verify_baseline_refs(manifest, memo)
    if target:
        for receipt in (baseline, replica):
            remote = receipt["remote_execution"]
            require(remote.get("source_root") == target["source_root"]
                    and json.loads(raw(f"control/store/stages/{receipt['stage']}/files/remote-execution.json",
                                       hash_format(receipt["files"]["remote-execution.json"]))) == remote,
                    "SSH evidence differs from the frozen source checkout")
    rep_stage = manifest["replication_ref"]["stage"]
    raw(f"comparisons/{rep_stage}.md", manifest["comparison_md_sha256"])
    if template == "fcfs":
        provenance = json.loads(raw("origin/facts/provenance.json", facts["provenance.json"]))
        require(all(facts.get("source/" + name) == item["sha256"] for name, item in provenance["files"].items()),
                "FCFS provenance differs from frozen source files")
        report = raw(f"comparisons/{rep_stage}.json", manifest["fcfs_comparison_sha256"])
        if "baseline_fork_sha256" not in anchor:
            _verify_fcfs(root, store, baseline["stage"], rep_stage, report, budget)
    indexed = {row["id"]: row for row in state["stages"]}
    require(len(indexed) == len(state["stages"]), "duplicate workflow stage")
    for stage, sha in manifest["imported_stages"].items():
        row = indexed[stage]
        require((row["status"], row["sha256"], row["role"]) == ("sealed", sha, memo[stage][1]["kind"]),
                "verified ancestor differs from its workflow stage")
    return {"root": root, "state": state, "request": request, "anchor": anchor, "memo": memo, "manifest": manifest}


def collect_verified_family_variants(member_root, expected_family, budget, *, verified=None, remaining=MAX_VARIANTS):
    member = verified if verified is not None else verify_source_baseline(member_root, budget=budget)
    info, memo, state = member["manifest"], member["memo"], member["state"]
    require(all(info[field] == expected_family[field] for field in FAMILY_FIELDS), "Run belongs to a different baseline family")
    root, anchor = member["root"], member["anchor"]
    store = root / "control/store"
    installed = info if "baseline_fork_sha256" in anchor else None
    baseline = memo[info["baseline_ref"]["stage"]][1]
    rows = [row for row in state["stages"] if row["role"] == "candidate_verification" and row["status"] == "sealed"]
    require(max(1, len(rows)) <= remaining, "too many variants")
    if not rows:
        terminal = state["status"] in ("completed", "archived", "stopped")
        return [{"label": state["id"], "verdict": "terminal_without_verification" if terminal else "pending",
                 "unknown_reasons": ["no_sealed_verification"]}]
    verified_rows = []
    for row in rows:
        ref = {"stage": row["id"], "sha256": row["sha256"]}
        record = checked_parents(
            store, {**anchor, "stage": ":candidate:", "parents": {"candidate": ref}}, anchor=anchor, fork=installed,
            memo=memo, file_digest=lambda path: digest_file_streaming(path, budget), read_file=budget.read_file,
        )["candidate"]
        require(record["kind"] == "candidate_verification" and all(
            record["parents"].get(key) == info[key + "_ref"] for key in ("baseline", "plan", "approval")
        ), "candidate does not bind the displayed baseline, plan and approval")
        hand = admission.read_sealed_json(store, ref, record, "handoff.json", budget.read_file)
        require(hand["verdict"] in ("passed", "failed", "inconclusive"), "invalid candidate verification verdict")
        raw = None
        if "results.json" in record["files"]:
            raw = budget.read_file(safe_file(store, "stages/" + ref["stage"] + "/files/results.json"))
            require(digest(raw) == record["files"]["results.json"], "candidate results changed")
        if target_sha := info["source_execution_target_sha256"]:
            remote = admission.read_sealed_json(store, ref, record, "remote-execution.json", budget.read_file)
            require(remote == record.get("remote_execution") and remote["target_sha256"] == target_sha
                    and remote["raw_sha256"] == record["files"]["results.json"]
                    and remote["facts_sha256"] == info["facts_sha256"], "candidate SSH evidence differs from frozen inputs")
        _, drift, unknown = environment_comparability(baseline, record)
        verified_rows.append({
            "label": state["id"] + " / " + row["id"], "verdict": hand["verdict"], "raw_bytes": raw,
            "criteria_sha256": verified_stage_criteria_sha(root, row["id"], budget),
            "drift_fields": drift, "unknown_reasons": unknown,
        })
    return verified_rows


def inspect_baseline(root):
    snapshot = verify_source_baseline(root)
    state, request, manifest = (snapshot[key] for key in ("state", "request", "manifest"))
    return {**{key: state[key] for key in ("id", "workspaceId", "goal", "location", "designRoute")},
            "template": manifest["template"], "opusProvider": request.get("opusProvider", "claude"),
            "executionTarget": request.get("executionTarget"),
            "baselineFamilyKey": manifest["baseline_family_key"],
            "snapshotSha256": digest(admission.encode(manifest))}


def compare_family(root, roots, *, single=False, expected_workspace_id=None):
    require(isinstance(roots, list), "family roots must be a list")
    primary = _check_physical_dir(root, "primary Run")
    members = {primary: None}
    for raw in roots:
        require(isinstance(raw, str) and Path(raw).is_absolute(), "family roots must be absolute physical directories")
        members[_check_physical_dir(raw, "family Run")] = None
        require(len(members) <= MAX_FAMILY_ROOTS, "too many family roots")
    budget = ReadBudget()
    verified = verify_source_baseline(primary, budget=budget)
    manifest = verified["manifest"]
    variants = []
    for member in members:
        snapshot = verified if member == primary else verify_source_baseline(member, budget=budget)
        if expected_workspace_id is not None:
            require(snapshot["state"]["workspaceId"] == snapshot["request"]["workspaceId"] == expected_workspace_id,
                    "Run belongs to a different workspace")
        variants.extend(collect_verified_family_variants(
            member, manifest, budget, verified=snapshot,
            remaining=MAX_VARIANTS - len(variants),
        ))
    require(not single or any(v["verdict"] in ("passed", "failed", "inconclusive") for v in variants),
            "variant comparison requires a sealed candidate verification")
    stage = manifest["baseline_ref"]["stage"]
    raw = budget.read_file(safe_file(primary, f"control/store/stages/{stage}/files/results.json"))
    require(digest(raw) == verified["memo"][stage][1]["files"]["results.json"], "baseline results changed")
    return {"baselineFamilyKey": manifest["baseline_family_key"], "variantCount": len(variants),
            "text": compare_variants(manifest, raw, variants, template=manifest["template"])}
