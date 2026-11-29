"""Preflight and freeze handoffs for an Orca run. The coordinator owns the store and supplies verified native completion events."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

import evidence
import dispatch_lineage
from materials import checked_name, digest, immutable
import review_verdict
from stage_catalog import (
    ALLOWED_DIRECT_IMPORTED_PARENTS, BASELINE_KINDS, FOLLOW_PREDECESSORS,
    IMPORTABLE_BASELINE_KINDS, MEASUREMENT_KINDS, META_REVIEW_PARENTS, POST_G2_KINDS,
    PROFILE_FILES, SMOKE_AUTHORS, SMOKE_REVIEWERS, Rejected, profile_claim_names, remote_kind, require, research_dependencies,
    stage_parent_kinds,
)


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def read(path):
    return json.loads(path.read_bytes())


def identity(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value), "invalid stage/run identifier")
    return value


def hash_format(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "invalid SHA-256")
    return value


def safe_file(root, name):
    require(isinstance(name,str) and name and "\\" not in name, "invalid artifact name")
    rel = PurePosixPath(name)
    require(rel.parts and not rel.is_absolute() and str(rel) == name
            and not any(p in ("..", ".") or Path(p).drive for p in rel.parts), "artifact escapes stage")
    node = root
    for part in rel.parts:
        node = node / part
        require(not node.is_symlink(), "symlink artifact: "+name)
    require(node.is_file(), "missing regular artifact: "+name)
    return node


FORK_REFS = {
    "baseline": "baseline_ref", "replication": "replication_ref", "plan": "plan_ref",
    "approval": "approval_ref", "metrics": "metrics_ref", "baseline_analysis": "analysis_ref",
}
FORK_HASHES = (
    "baseline_family_key", "source_goal_sha256", "source_workflow_sha256",
    "inherited_criteria_sha256", "comparison_md_sha256",
)
FORK_OPTIONAL_HASHES = ("source_execution_target_sha256", "baseline_criteria_sha256", "fcfs_comparison_sha256")
FORK_IDS = ("source_run", "root_run_dir_id", "parent_run_dir_id")


def baseline_family_key(source_run, baseline_ref, replication_ref):
    return digest(encode({"source_run": source_run, "baseline_sha256": baseline_ref["sha256"],
                          "replication_sha256": replication_ref["sha256"]}))


def validate_baseline_fork(fork):
    require(isinstance(fork, dict) and set(fork) == {
        "version", "template", "facts_sha256", "imported_stages", *FORK_IDS, *FORK_HASHES,
        *FORK_OPTIONAL_HASHES, *FORK_REFS.values(),
    }, "invalid baseline fork manifest fields")
    require(type(fork["version"]) is int and fork["version"] == 1
            and fork["template"] in ("vllm", "fcfs"), "invalid baseline fork version or template")
    for field in FORK_IDS:
        identity(fork[field])
    for field in FORK_HASHES:
        hash_format(fork[field])
    for field in FORK_OPTIONAL_HASHES:
        if fork[field] is not None:
            hash_format(fork[field])
    require((fork["fcfs_comparison_sha256"] is not None) == (fork["template"] == "fcfs"),
            "invalid FCFS comparison digest")
    facts, imported = fork["facts_sha256"], fork["imported_stages"]
    require(isinstance(facts, dict) and facts and isinstance(imported, dict), "invalid frozen facts or imported stages")
    for name, sha in facts.items():
        checked_name(name)
        require(not any(Path(part).drive for part in PurePosixPath(name).parts), "invalid frozen fact path")
        hash_format(sha)
    for stage, sha in imported.items():
        identity(stage)
        hash_format(sha)
    for field in FORK_REFS.values():
        ref = fork[field]
        if field == "analysis_ref" and ref is None:
            continue
        require(isinstance(ref, dict) and set(ref) == {"stage", "sha256"} and
                imported.get(identity(ref["stage"])) == hash_format(ref["sha256"]), "unbound imported reference: " + field)
    require(fork["baseline_family_key"] == baseline_family_key(fork["source_run"], fork["baseline_ref"],
                                                              fork["replication_ref"]), "baseline family key differs")
    return fork


def load_baseline_fork(store, expected_sha=None, *, read_file=None, anchor=None):
    read_file = read_file or Path.read_bytes
    if anchor is None:
        anchor = json.loads(read_file(safe_file(store, "anchor/anchor.json")))
    raw = read_file(safe_file(store, "anchor/baseline-fork.json"))
    sha = digest(raw)
    require(sha == anchor.get("baseline_fork_sha256") and (expected_sha is None or sha == expected_sha),
            "frozen baseline fork manifest changed")
    return validate_baseline_fork(json.loads(raw)), sha


def sealed_handoff(store, ref):
    stage = safe_file(store, "stages/" + identity(ref["stage"]) + "/receipt.json")
    raw = stage.read_bytes()
    require(digest(raw) == ref["sha256"], "sealed handoff receipt changed")
    handoff = safe_file(stage.parent, "files/handoff.json").read_bytes()
    require(digest(handoff) == json.loads(raw)["files"]["handoff.json"], "sealed handoff changed")
    return json.loads(handoff)


def validate_profile_budget(budget, criteria_ids):
    keys = {"enabled", "max_seconds", "criterion_id"}
    require(isinstance(budget, dict) and type(budget.get("enabled")) is bool and budget.keys() <= keys,
            "invalid diagnostic profile budget")
    if budget["enabled"]:
        cap = budget.get("max_seconds")
        require(budget.keys() == keys and type(cap) is int and 1 <= cap <= 600
                and budget["criterion_id"] in criteria_ids, "profile budget requires a frozen criterion and cap of 1–600 seconds")


def profile_proof(store, spec, files, original):
    from remote_experiment import receipt_bytes

    checkpoint = read(safe_file(store, "remote-verifications/" + spec["stage"] + ".profile.json"))
    proof = checkpoint["receipt"]
    expected_id = {k: original[k] for k in ("run", "task", "dispatch")}
    require(checkpoint["assignment_sha256"] == digest(encode(spec))
            and proof.get("mode") == "profile" and proof.get("guardrails") is True
            and proof.get("identity") == expected_id and proof.get("kind") == spec["kind"]
            and proof.get("target_sha256") == spec["execution_target_sha256"]
            and proof.get("bench_sha256") == spec["execution_bench_sha256"]
            and proof.get("profile_timeout_seconds") == spec["profile_max_seconds"]
            and proof.get("raw_sha256") == files[PROFILE_FILES[0]]
            and checkpoint["receipt_sha256"] == files[PROFILE_FILES[1]] == digest(receipt_bytes(proof)),
            "profile evidence differs from independently collected bytes or assignment")
    return proof


def publish(temp, target):
    try:
        os.rename(temp, target)
    except OSError:
        if not target.is_dir():
            raise
        return False
    return True


def init(store, run, goal, workflow, execution_target=None, *, restore_missing=False, baseline_fork=None):
    identity(run)
    store.mkdir(parents=True, exist_ok=True)
    anchor = store/"anchor"
    contents = goal.read_bytes()
    require(isinstance(workflow, bytes) and bool(workflow.strip()), "invalid workflow rules")
    record = dict(run=run, goal_sha256=digest(contents), workflow_version="1.9", workflow_sha256=digest(workflow))
    files = {"goal.md": contents, "workflow.md": workflow}
    if execution_target is not None:
        record["execution_target_sha256"] = digest(execution_target)
        files["execution-target.json"] = execution_target
    if baseline_fork is not None:
        fork = validate_baseline_fork(json.loads(baseline_fork))
        require(record.get("execution_target_sha256") == fork["source_execution_target_sha256"],
                "SSH target differs from frozen baseline")
        record["baseline_fork_sha256"] = digest(baseline_fork)
        files["baseline-fork.json"] = baseline_fork
    files["anchor.json"] = encode(record)
    with tempfile.TemporaryDirectory(dir=store, prefix=".init-") as tmp:
        new = Path(tmp)/"anchor"
        new.mkdir()
        for name, raw in files.items():
            (new/name).write_bytes(raw)
        if not publish(new, anchor):
            require(not anchor.is_symlink(), "store anchor cannot be a symlink")
            missing = []
            for name, raw in files.items():
                path = anchor/name
                if restore_missing and not (path.exists() or path.is_symlink()):
                    missing.append(name)
                    continue
                existing = safe_file(store, "anchor/"+name).read_bytes()
                matches = json.loads(existing) == record if name == "anchor.json" else existing == raw
                require(matches, "store already bound to a different goal/run" if name in ("anchor.json", "goal.md")
                        else "frozen workflow rules changed" if name == "workflow.md" else "frozen SSH target changed")
            for name in missing:
                immutable(anchor/name, files[name])
    (store/"stages").mkdir(exist_ok=True)
    return record


def anchor_for(store, spec):
    anchor = store/"anchor"
    record = read(safe_file(store, "anchor/anchor.json"))
    expected = {"run":identity(spec["run"]), "goal_sha256":hash_format(spec["goal_sha256"])}
    require(record.get("workflow_version") == spec.get("workflow_version") == "1.9",
            "unsupported workflow version")
    expected.update(workflow_version="1.9", workflow_sha256=hash_format(spec.get("workflow_sha256")))
    require(digest(safe_file(anchor, "workflow.md").read_bytes()) == record.get("workflow_sha256"),
            "frozen workflow rules changed")
    require(spec.get("execution_target_sha256") == record.get("execution_target_sha256"), "SSH target differs from Run anchor")
    if "execution_target_sha256" in record:
        expected["execution_target_sha256"] = digest(safe_file(anchor, "execution-target.json").read_bytes())
    if "baseline_fork_sha256" in record:
        require(spec.get("baseline_fork_sha256") == record["baseline_fork_sha256"], "assignment baseline fork changed")
        fork, sha = load_baseline_fork(store, record["baseline_fork_sha256"], anchor=record)
        require(record.get("execution_target_sha256") == fork["source_execution_target_sha256"],
                "SSH target differs from frozen baseline")
        expected["baseline_fork_sha256"] = sha
    else:
        require("baseline_fork_sha256" not in spec, "assignment baseline fork has no Run anchor")
    require(record == expected, "wrong run, goal or workflow rules")
    require(digest((anchor/"goal.md").read_bytes()) == record["goal_sha256"], "frozen goal changed")
    return record


def check_importable(record, handoff=None):
    kind = record["kind"]
    require(kind in IMPORTABLE_BASELINE_KINDS, "stage is outside the baseline ancestry: " + kind)
    if kind == "design_arbiter":
        require(handoff.get("target_phase") == "plan", "imported arbiter belongs to post-G2 design")
    if kind == "deadlock_triage":
        require(handoff.get("deadlock_kind") == "plan", "imported triage belongs to post-G2 review")


def checked_parents(store, spec, *, memo=None, file_digest=None, read_file=None, anchor=None, fork=None):
    read_file = read_file or Path.read_bytes
    file_digest = file_digest or (lambda path: digest(read_file(path)))
    if anchor is None:
        anchor = json.loads(read_file(safe_file(store, "anchor/anchor.json")))
    require(("baseline_fork_sha256" in anchor) == ("baseline_fork_sha256" in spec)
            and anchor.get("baseline_fork_sha256") == spec.get("baseline_fork_sha256"),
            "assignment baseline fork differs from Run anchor")
    if "baseline_fork_sha256" in anchor:
        if fork is None:
            fork, _ = load_baseline_fork(store, spec["baseline_fork_sha256"], read_file=read_file, anchor=anchor)
        require(spec["stage"] not in fork["imported_stages"], "assignment targets an imported stage")
    verified = {} if memo is None else memo
    active = set()

    def inspect(ref, *, from_imported=False):
        stage = identity(ref["stage"])
        sha = hash_format(ref["sha256"])
        prefix = "stages/" + stage + "/"
        is_imported = fork is not None and stage in fork["imported_stages"]
        require(not from_imported or is_imported, "imported stage has a native ancestor: "+stage)
        require(stage not in active and stage != spec["stage"], "cyclic ancestry")
        if stage in verified:
            require(verified[stage][0] == sha and verified[stage][2] == is_imported, "conflicting ancestry: "+stage)
            return verified[stage][1]
        active.add(stage)
        body = read_file(safe_file(store, prefix+"receipt.json"))
        require(digest(body)==sha,"stale or substituted parent: "+stage)
        record = json.loads(body)
        if is_imported:
            require(sha == fork["imported_stages"][stage], "imported receipt differs from frozen baseline fork")
            run, goal = fork["source_run"], fork["source_goal_sha256"]
            workflow, target = fork["source_workflow_sha256"], fork["source_execution_target_sha256"]
        else:
            run, goal = spec["run"], spec["goal_sha256"]
            workflow, target = spec["workflow_sha256"], spec.get("execution_target_sha256")
        require((record["stage"], record["run"], record["goal_sha256"]) == (stage, run, goal), "parent identity or goal mismatch: "+stage)
        require(record.get("workflow_version") == "1.9" and record.get("workflow_sha256") == workflow,
                "parent workflow rules differ: " + stage)
        require(record.get("execution_target_sha256") == target, "parent execution target differs: "+stage)
        for name, expected in record["files"].items():
            require(file_digest(safe_file(store, prefix+"files/"+name)) == expected, "frozen artifact changed: "+stage+"/"+name)
        if is_imported:
            check_importable(record, read_sealed_json(store, ref, record, "handoff.json", read_file)
                             if record["kind"] in ("design_arbiter", "deadlock_triage") else None)
        for ancestor in record["parents"].values():
            inspect(ancestor, from_imported=is_imported)
        active.remove(stage)
        verified[stage] = (sha, record, is_imported)
        return record

    require(isinstance(spec["parents"],dict), "parents must be named refs")
    return {name:inspect(ref) for name,ref in spec["parents"].items()}


def read_sealed_json(store, ref, record, name, read_file=Path.read_bytes):
    raw = read_file(safe_file(store, "stages/" + identity(ref["stage"]) + "/files/" + name))
    require(digest(raw) == record["files"][name], "frozen artifact changed: " + name)
    return json.loads(raw)


def fork_research_refs(fork, records):
    def children(record):
        return {records[ref["stage"]][1]["kind"]: ref for ref in record["parents"].values()}

    metrics = records[fork["metrics_ref"]["stage"]][1]
    refs = children(metrics)
    if research := refs.get("research"):
        refs = {**children(records[research["stage"]][1]), **refs}
    return {role: refs[role] for role in ("research", "research_codebase", "research_external") if role in refs}


def check_plan_revision(refs, parents):
    prior, review = parents.get("previous_plan"), parents.get("previous_review")
    ref = refs.get("previous_plan")
    require(prior and prior["kind"] == "plan" and review and review["kind"] == "review"
            and review["parents"]["plan"] == ref
            and review["decision"]["subject_sha256"] == ref["sha256"],
            "revision must bind the previous plan and its review")
    verdict = review["decision"]["verdict"]
    require(verdict == "changes_requested" or (verdict == "approved" and all(
        (parent := parents.get(kind)) and parent["kind"] == kind and parent["parents"].get("plan") == ref
        for kind in ("baseline", "replication")
    )), "approved plan revision requires baseline and replication of that plan")


def preflight(store, spec, session=None, *, require_reserved=False):
    identity(spec["stage"])
    evidence.contract(spec)
    anchor = anchor_for(store,spec)
    require(spec["kind"] and isinstance(spec["kind"], str), "missing stage kind")
    fork = None
    memo = {}
    if "baseline_fork_sha256" in spec:
        fork, _ = load_baseline_fork(store, spec["baseline_fork_sha256"], anchor=anchor)
        require(spec["kind"] in POST_G2_KINDS, "role cannot be dispatched on a frozen baseline")
    parents = checked_parents(store,spec,memo=memo,anchor=anchor,fork=fork)
    if fork is not None:
        kind = spec["kind"]
        if kind == "design_arbiter":
            require(spec.get("blind_proposals", {}).get("target_phase") == "design", "fork arbiter must target design")
        if kind == "deadlock_triage":
            require(parents.get("review", {}).get("kind") in ("design_review", "code_review"),
                    "fork triage must target post-G2 review")
        allowed = ALLOWED_DIRECT_IMPORTED_PARENTS.get(kind, frozenset())
        canonical = {alias: fork[key] for alias, key in FORK_REFS.items()
                     if alias != "approval" or kind == "candidate_verification"}
        if kind == "meta_review":
            checked_parents(store, {**spec, "parents": {"metrics": fork["metrics_ref"]}},
                            memo=memo, anchor=anchor, fork=fork)
            canonical.update(fork_research_refs(fork, memo))
        for alias, ref in spec["parents"].items():
            if ref["stage"] in fork["imported_stages"]:
                require(alias in allowed and ref == canonical.get(alias), "unapproved direct imported parent: "+alias)
            if alias in FORK_REFS and alias in canonical:
                require(ref == canonical[alias], "parent differs from frozen baseline: "+alias)
    kinds = stage_parent_kinds(spec, parents)
    for name,kind in kinds.items():
        require(name in parents and parents[name]["kind"] == kind, "missing or wrong dependency: "+name)
    previous = parents.get("previous_review")
    if previous and spec["kind"] in ("review", "plan"):
        predecessor = FOLLOW_PREDECESSORS[spec["kind"]]
        route = "revision_predecessor" if "technical_repair" in spec else "continue_from"
        require(spec.get(route) == predecessor, "revision must keep its original follow-up chain")
    if spec["kind"] == "plan" and (previous or "previous_plan" in parents):
        check_plan_revision(spec["parents"], parents)
        require(not session or session == parents["previous_plan"]["done"]["session"], "revision lost original author")
    if spec["kind"] == "review":
        require(parents["plan"]["parents"].get("previous_review") == spec["parents"].get("previous_review"),
                "rereview must bind the previous review of this plan revision")
        if previous:
            require(previous["kind"] == "review" and (not session or session == previous["done"]["session"]),
                    "rereview lost original reviewer")
    if spec["kind"] == "review" and session:
        require(session != parents["plan"]["done"]["session"], "reviewer is the author")
    if spec["kind"] in ("baseline", "replication"):
        plan = spec["parents"]["plan"]
        review = parents["approval"]
        require(review["parents"]["plan"] == plan and review["decision"] == {"verdict":"approved","subject_sha256":plan["sha256"]}, "approval is not for this frozen plan")
        require(review["done"]["session"] != parents["plan"]["done"]["session"], "author approved own plan")
        if session:
            require(session not in (parents["plan"]["done"]["session"], review["done"]["session"]), "measurement needs its own session")
    if spec["kind"] == "replication":
        baseline = parents["baseline"]
        require(all(baseline["parents"].get(key) == spec["parents"][key] for key in ("plan","approval")), "replication binds a different plan or approval than the baseline")
        if session:
            require(session != baseline["done"]["session"], "replication must have a different session from the baseline runner")
    if "continue_from" in spec:
        key = spec["continue_from"]
        require(key in parents and parents[key]["kind"] == spec["kind"], "continuation points at wrong role")
        if session:
            require(session == parents[key]["done"]["session"], "follow-up lost original session")
    dispatch_lineage.check(store,spec,require_reserved=require_reserved)
    return {"stage":spec["stage"], "kind":spec["kind"], "status":"admitted", "checked_parents":sorted(parents)}


def freeze(store, spec, work, done, *, stage_validator=None):
    if spec["kind"] not in BASELINE_KINDS:
        require(stage_validator is not None, "missing stage validator for " + spec["kind"])

    fields=("run","stage","task","dispatch","session","outcome","message_id","completed")
    require(all(done.get(k) for k in fields), "native completion missing identity or evidence")
    require(done["completed"] is True and done["outcome"] == "succeeded", "native task did not complete successfully")
    require((done["run"], done["stage"]) == (spec["run"],spec["stage"]), "native completion is for another stage/run")
    preflight(store, spec, done["session"], require_reserved=True)
    if "technical_repair" in spec:
        returned = spec["technical_repair"]
        require(isinstance(returned, dict) and returned.get("session") == done["session"]
                and returned.get("dispatch") and done.get("follow_up_of") == returned["dispatch"]
                and all(returned.get(k) and returned[k] != done[k] for k in ("stage","task","dispatch")),
                "technical repair must bind the original author and a new Task and Dispatch")
    names=spec["files"]
    require(isinstance(names,list) and all(isinstance(n,str) for n in names) and len({n.casefold() for n in names})==len(names), "invalid or duplicate artifacts")
    require({"report.md","handoff.json"} <= set(names),"report.md and handoff.json must be declared")
    with tempfile.TemporaryDirectory(dir=store/"stages",prefix=".freeze-") as tmp:
        new=Path(tmp)/"package"
        (new/"files").mkdir(parents=True)
        files={}
        required_evidence=evidence.contract(spec)
        entries={}
        manifest = work/evidence.MANIFEST
        if evidence.MANIFEST in names or manifest.exists() or manifest.is_symlink():
            indexed=safe_file(work,evidence.MANIFEST).read_bytes()
            entries=evidence.items_from_bytes(indexed,required_evidence)
            names=sorted(set(names) | {evidence.MANIFEST} | {item["path"] for item in entries.values()})
            require(len({n.casefold() for n in names})==len(names), "case-colliding artifact names")
            (new/"files"/evidence.MANIFEST).write_bytes(indexed)
            files[evidence.MANIFEST]=digest(indexed)
        remote = None
        kind = spec["kind"]
        guarded = spec.get("inference_engine_guardrails") is True
        claimed_profile = profile_claim_names(work, names) if guarded else set()
        if claimed_profile:
            require(not work.is_symlink() and spec.get("profile_enabled") is True and claimed_profile <= set(PROFILE_FILES),
                    "profile files require an approved profile assignment and canonical names")
            names = sorted(set(names) | set(PROFILE_FILES))
        if spec.get("execution_target_sha256") and remote_kind(kind, spec.get("design_smoke")):
            # The copied handoff determines whether a review requires positive smoke proof.
            hand = safe_file(work, "handoff.json").read_bytes()
            (new/"files"/"handoff.json").write_bytes(hand)
            files["handoff.json"] = digest(hand)
            if kind not in SMOKE_REVIEWERS or json.loads(hand).get("verdict") != "changes_requested":
                remote = read(safe_file(store/"remote-verifications", spec["stage"]+".json"))
                require(remote["assignment_sha256"] == digest(encode(spec)), "remote confirmation belongs to another assignment")
                smoke = kind in SMOKE_AUTHORS or kind in SMOKE_REVIEWERS
                raw_name, proof_name = (("remote-smoke.json","remote-smoke-execution.json") if smoke
                                        else ("results.json","remote-execution.json"))
                names = sorted(set(names) | {raw_name, proof_name})
        for name in sorted(names):
            if name in files:
                continue
            source=safe_file(work,name)
            dest=new/"files"/name
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,dest)
            files[name]=digest(dest.read_bytes())
        handoff=read(new/"files"/"handoff.json")
        for key in ("run","stage","goal_sha256","parents"):
            require(handoff.get(key)==spec[key], "handoff differs from assignment: "+key)
        for key in ("task","dispatch"):
            require(handoff.get(key)==done[key], "handoff does not match native event: "+key)
        if "session" in handoff:
            require(handoff["session"]==done["session"],"handoff session differs from completion")
        if guarded:
            criteria_ids = spec.get("criteria_ids", [])
            if kind == "plan" and "profile_budget" in handoff:
                budget = handoff["profile_budget"]
                validate_profile_budget(budget, criteria_ids)
                require(not budget["enabled"] or (spec.get("template") == "vllm" and spec.get("execution_target_sha256")),
                        "an enabled profile budget requires the SSH vllm template")
            if kind == "review" and "profile_budget_approved" in handoff:
                budget = handoff["profile_budget_approved"]
                validate_profile_budget(budget, criteria_ids)
                plan = sealed_handoff(store, spec["parents"]["plan"])
                require(handoff.get("verdict") == "approved" and plan.get("profile_budget") == budget,
                        "profile approval must match the approved plan budget")
            if kind in MEASUREMENT_KINDS and "results.json" in files:
                raw = read(new/"files"/"results.json")
                require(isinstance(raw, dict) and raw.get("profiled") is not True, "formal measurement was profiled")
        if "continue_from" in spec:
            prev=read(store/"stages"/spec["parents"][spec["continue_from"]]["stage"]/"receipt.json")["done"]
            require(done.get("follow_up_of") == prev["dispatch"] and done["task"] != prev["task"] and done["dispatch"] != prev["dispatch"], "follow-up does not reference the original dispatch")
        canonical_done={k:done[k] for k in fields}
        for field in ("model","provider","resolvedModel"):
            if done.get(field):
                canonical_done[field]=done[field]
        if done.get("remote_environment"):
            canonical_done.update(remote_environment=done["remote_environment"],remote_run=done["remote_run"],model=done["model"])
        if done.get("follow_up_of"):
            canonical_done["follow_up_of"]=done["follow_up_of"]
        record={"run":spec["run"],"stage":spec["stage"],"kind":spec["kind"],"goal_sha256":spec["goal_sha256"],"parents":spec["parents"],"done":canonical_done,"decision":None,"files":files}
        if spec.get("execution_target_sha256"):
            record["execution_target_sha256"] = spec["execution_target_sha256"]
        if remote:
            proof = remote["receipt"]
            require(remote["receipt_sha256"] == files[proof_name] and proof["raw_sha256"] == files[raw_name]
                    and proof["target_sha256"] == spec["execution_target_sha256"],
                    "remote result or execution receipt differs from independently collected bytes")
            require(proof["bench_sha256"] == (files.get(SMOKE_AUTHORS[kind]) if kind in SMOKE_AUTHORS
                    else spec["execution_bench_sha256"]), "remote execution used a different script")
            if spec.get("design_smoke"):
                require(proof.get("source_base") == spec["source_base"], "remote smoke used a different base commit")
            record["remote_execution"] = proof
        if claimed_profile:
            from remote_experiment import validate_profile_result

            original = done
            if "technical_repair" in spec or "profile_source" in spec:
                original = spec.get("profile_source")
                require(isinstance(original, dict) and "technical_repair" in spec
                        and original.get("session") == done["session"] and original.get("run") == done["run"]
                        and original.get("files") == {name: files[name] for name in PROFILE_FILES},
                        "technical repair changed the original profile identity or bytes")
                record["profile_source"] = original
            proof = profile_proof(store, spec, files, original)
            validate_profile_result(read(new/"files"/PROFILE_FILES[0]), proof["identity"])
            record["remote_profile"] = proof
        if kind in ("plan", "review"):
            states = {}
            previous = spec["parents"].get("previous_review")
            if previous:
                source = safe_file(store/"stages"/previous["stage"], "receipt.json").read_bytes()
                require(digest(source) == previous["sha256"], "previous review changed")
                states = json.loads(source)["blocker_states"]
            if kind == "review":
                plan = spec["parents"]["plan"]
                author = read(safe_file(store/"stages"/plan["stage"], "receipt.json"))["done"]["session"]
                require_basis = spec.get("review_proof_basis", False)
                commands = None
                if require_basis and "reviewer-smoke" in entries:
                    commands = {"reviewer-smoke": evidence.observed_smoke_commands(new/"files", entries["reviewer-smoke"])}
                record.update(review_verdict.validate_review_delivery(
                    handoff, plan["sha256"], states, author, done["session"],
                    require_basis=require_basis, evidence_ids=entries, evidence_commands=commands,
                ))
            elif previous:
                review_verdict.check_author_responses(handoff, states)
        evidence.verify(new/"files", entries, files, spec, handoff, done)
        record.update(workflow_version=spec["workflow_version"], workflow_sha256=spec["workflow_sha256"],
                      evidence_required=sorted(required_evidence), evidence=entries)
        if "role_sha256" in spec:
            record["role_sha256"]=hash_format(spec["role_sha256"])
        for field in ("technical_repair", "measurement_source"):
            if field in spec:
                record[field]=spec[field]
        if kind not in BASELINE_KINDS:
            record.update(stage_validator(spec, new / "files", done, store))
        data=encode(record)
        (new/"receipt.json").write_bytes(data)
        target=store/"stages"/spec["stage"]
        created=publish(new,target)
        require(safe_file(target,"receipt.json").read_bytes()==data,"stage already frozen with different bytes or identity")
        for name,expected in files.items():
            require(digest(safe_file(target/"files",name).read_bytes())==expected,"frozen content corrupt: "+name)
    return {"stage":spec["stage"],"sha256":digest(data),"path":str(target),"status":"created" if created else "already_frozen"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    init_cmd=sub.add_parser("init")
    init_cmd.add_argument("--run",required=True)
    init_cmd.add_argument("--goal",required=True,type=Path)
    init_cmd.add_argument("--workflow", type=Path, default=Path(__file__).resolve().parents[1]/"AGENTS.md")
    pre=sub.add_parser("preflight")
    pre.add_argument("--session")
    fr=sub.add_parser("freeze")
    for cmd in (init_cmd,pre,fr):
        cmd.add_argument("--store",type=Path,required=True)
    for cmd in (pre,fr):
        cmd.add_argument("--spec",type=Path,required=True)
    fr.add_argument("--work",type=Path,required=True)
    fr.add_argument("--done",type=Path,required=True)
    args=p.parse_args()
    try:
        if args.command=="init":
            result=init(args.store,args.run,args.goal,args.workflow.read_bytes())
        elif args.command=="preflight":
            result=preflight(args.store,read(args.spec),args.session)
        else:
            result=freeze(args.store,read(args.spec),args.work,read(args.done))
    except (KeyError,ValueError,OSError,TypeError) as exc:
        print(json.dumps({"status":"rejected","reason":str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
