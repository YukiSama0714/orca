"""One desktop workflow operation. Native Tasks, Dispatches and immutable receipts own the evidence."""

import argparse
from contextlib import closing
import json
import os
import subprocess
from pathlib import Path
import re
import sqlite3
import sys
import uuid

BUNDLE = Path(__file__).resolve().parent
sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE / "tooling")]
from pilot import Pilot, encoded, fsync_directory, load, now, replace_unlocked, require, reserve_work_area, stage_id
from native_driver import activity_ms
from materials import checked_name, digest, immutable, install_inputs, physical_subdir
import admission
from admission import safe_file
from baseline_snapshot import (
    PendingBaselineReplanError, _check_physical_dir, compare_family, has_pending_replan, inspect_baseline,
    validate_workflow_database, verify_source_baseline,
)
from comparison import ReadBudget, environment_drift, environment_note
from development import git, commit, checkout
from experiment_ledger import commit_prepared_entry, prepare_entry, read_ledger_bytes, record_entry
from stage_catalog import (
    ALLOWED_DIRECT_IMPORTED_PARENTS, BUSINESS_REVIEWS, FOLLOW_PREDECESSORS, MEASUREMENT_KINDS, META_REVIEW_PARENTS,
    MODELS, OPUS_PROVIDERS, ROLES, SWARM_DESIGN_CAPABILITY, SWARM_DESIGN_STAGES, design_swarm_enabled,
    has_capability, model_effort, model_route,
)
from stage_context import chat_visibility, isolated_chat, stage_context
from task_inputs import (
    baseline_row, blind_slots, candidate_environment_note, facts_for, latest, latest_optional, package, prepare_task,
    row_for_ref, run_baseline_fork, sealed_file, sealed_receipt, stage_by_id,
)
from workspace_lessons import can_distill_lessons, needs_lesson_review, record_lessons

LEDGER_STAGES = {
    "baseline_analysis": "baseline_analysis", "implementation": "candidate",
    "code_review": "code_review", "candidate_verification": "verification", "assessment": "assessment",
}
WORKFLOW_TABLE = "CREATE TABLE IF NOT EXISTS workflow (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)"
FORK_NON_REQUEST_KEYS = frozenset(("sourceRoot", "expectedSnapshotSha256"))


def _max_stage_seq(stages):
    return max((int(match[1]) for row in stages if (match := re.match(r"s([0-9]+)-", row["id"]))), default=0)


def enqueue(state, role, parents=None, *, follow=None, repair=None, route=None):
    seq = max(len(state["stages"]), _max_stage_seq(state["stages"])) + 1
    resolved_route = route or ROLES[role][0]
    provider, model = model_route(state, resolved_route)
    effort = model_effort(state, resolved_route)
    if original := follow or repair:
        stage = stage_by_id(state, original)
        provider, model = stage.get("provider", provider), stage["model"]
        effort = stage.get("effort")
    row = {
        "id": f"s{seq:03d}-{role}",
        "role": role,
        "model": model,
        "provider": provider,
        "status": "ready",
        "parents": parents or {},
        "artifacts": [],
    }
    if effort:
        row["effort"] = effort
    if follow:
        row["follow"] = follow
    if repair:
        row["repair"] = repair
    if design_swarm_enabled(state) and role in SWARM_DESIGN_STAGES and not repair:
        row["designSwarm"] = True
    state["stages"].append(row)
    return row


def repair_delivery(state, row):
    revision = enqueue(state, row["role"], row["parents"], repair=row["id"])
    for field in ("pair", "strict", "replyToken", "pairTarget", "arbiterPair"):
        if field in row:
            revision[field] = row[field]


def parents(state, **mapping):
    return {key: latest(state, role)["id"] for key, role in mapping.items()}


def gate(state, name, choices):
    state.update(
        status="awaiting_decision",
        phase=name,
        gate={"id": name, "token": uuid.uuid4().hex, "choices": choices},
    )


def moving(state, phase):
    state["phase"] = phase
    state["status"] = "running"
    state.pop("gate", None)
    state.pop("error", None)


def pause(state):
    require(state["status"] in ("running", "paused"), "only a running workflow can be paused")
    if state["status"] == "running":
        state["status"] = "paused"


def resume(state):
    require(state["status"] in ("paused", "running"), "only a paused workflow can be resumed")
    if state["status"] == "paused":
        state["status"] = "running"
        state.pop("error", None)


def start_research(state, lock):
    moving(state, "research")
    if state["template"] == "vllm" and has_capability(lock, "parallel_research"):
        enqueue(state, "research_codebase")
        enqueue(state, "research_external")
    else:
        enqueue(state, "research")


def start_meta_review(state, lock, *, root=None):
    require(can_distill_lessons(state, lock), "this Run is not eligible to distill lessons")
    state["terminalState"] = {key: state[key] for key in ("status", "phase")}
    roles = META_REVIEW_PARENTS
    if lock.get("baseline_fork_sha256"):
        store = root / "control/store"
        fork, _ = admission.load_baseline_fork(store, lock["baseline_fork_sha256"])
        anchor = load(safe_file(store, "anchor/anchor.json"))
        memo = {}
        admission.checked_parents(store, {**anchor, "stage": ":meta-review:", "parents": {"metrics": fork["metrics_ref"]}},
                                  memo=memo, anchor=anchor, fork=fork)
        refs = {**admission.fork_research_refs(fork, memo),
                "metrics": fork["metrics_ref"], "baseline_analysis": fork["analysis_ref"]}
        links = {}
        for role in roles:
            native = next((row for row in reversed(state["stages"]) if row["role"] == role and row["status"] == "sealed"
                           and not row.get("imported") and row["id"] not in fork["imported_stages"]
                           and (role != "candidate_verification" or row.get("deliverySummarySha"))), None)
            if native:
                links[role] = native["id"]
            elif role in ALLOWED_DIRECT_IMPORTED_PARENTS["meta_review"] and refs.get(role):
                links[role] = row_for_ref(state, refs[role], role)["id"]
    else:
        if not has_capability(lock, "direct_scout_metrics"):
            roles = tuple(role for role in roles if role not in ("research_codebase", "research_external"))
        links = {role: row["id"] for role in roles if (row := latest_optional(state, role))
                 and (role != "candidate_verification" or row.get("deliverySummarySha"))}
    moving(state, "meta_review")
    enqueue(state, "meta_review", links)


def normalize_create_request(req):
    if "skipFacts" in req:
        require(isinstance(req["skipFacts"], bool), "skipFacts must be a boolean")
    if req.get("facts") is not None:
        require(isinstance(req["facts"], str), "facts must be a string")
    filtered = {key: value for key, value in req.items() if key != "skipFacts" or value is True}
    return {
        **filtered,
        "opusProvider": req.get("opusProvider", "claude"),
        "template": req.get("template", "vllm"),
        "designRoute": req.get("designRoute", "single"),
    }


def create(root, req):
    for name in ("id", "workspaceId", "goal", "workspace", "terminal", "runId"):
        require(isinstance(req.get(name), str) and req[name].strip(), "missing " + name)
    require(req.get("template", "vllm") in ("vllm", "fcfs"), "unknown template")
    require(
        req.get("designRoute", "single") in ("single", "dual", "strict"),
        "unknown design route",
    )
    require(
        req.get("opusProvider", "claude") in OPUS_PROVIDERS,
        "unsupported Opus provider",
    )
    model_route(req, "opus")
    origin = root / "origin"
    immutable(origin / "request.json", encoded(req))
    immutable(origin / "goal.md", req["goal"].encode())
    p = Pilot(root)
    prior_lock = p.control / "input-lock.json"
    previous = (load(safe_file(root, "control/input-lock.json"))["meta"]
                if prior_lock.exists() or prior_lock.is_symlink() else None)
    skip_facts = bool(req.get("skipFacts", False))
    converse = (
        previous.get("factsConversation", False) if previous is not None
        else (not skip_facts and not (origin / "facts/BRIEF.md").is_file())
    )
    freeze_template = previous is None or "template" in previous
    install_inputs(origin / "facts", facts_for(req, confirmed_at_creation=not converse))
    p.initialize(
        {
            "workspace": req["workspace"],
            "workspaceId": req["workspaceId"],
            "run": req["runId"],
            "terminal": req["terminal"],
            "opusProvider": req["opusProvider"],
            **({"factsConversation": True} if converse else {}),
            **({"template":req["template"]} if freeze_template else {}),
            **({"opusModel": req["opusModel"]} if "opusModel" in req else {}),
        },
        origin / "goal.md",
        origin / "facts",
        BUNDLE / "roles",
        ssh_target=req.get("executionTarget"),
    )
    state = {
        k: req[k]
        for k in (
            "id",
            "workspaceId",
            "workspace",
            "goal",
            "designRoute",
            "template",
            "opusProvider",
        )
    }
    if "opusModel" in req:
        state["opusModel"] = req["opusModel"]
    state.update(
        status="running",
        phase="facts" if converse else "research",
        location=(req.get("executionTarget") or {}).get("destination", "local"),
        stages=[],
        decisions=[],
        updatedAt=now(),
    )
    if converse:
        enqueue(state, "facts")
    else:
        start_research(state, p.lock())
    return state


def _overlaps(left, right):
    return left == right or left in right.parents or right in left.parents


def _fork_request(req):
    mandatory = {"id", "workspaceId", "workspace", "terminal", "runId", "sourceRoot"}
    require(isinstance(req, dict) and mandatory <= req.keys()
            and req.keys() <= mandatory | {"goal", "designRoute", "opusProvider", "opusModel", "expectedSnapshotSha256"},
            "fork needs Run and workspace identities and cannot override frozen inputs")
    require(all(isinstance(value, str) and value.strip() for value in req.values()), "fork fields must be nonblank strings")
    if "expectedSnapshotSha256" in req:
        admission.hash_format(req["expectedSnapshotSha256"])
    stage_id(req["id"])
    stage_id(req["runId"])
    source = Path(req["sourceRoot"])
    require(not source.is_symlink(), "source Run must be a physical directory")
    workspace = Path(req["workspace"]).resolve(strict=True)
    require(workspace.is_dir(), "Orca project workspace is unavailable")
    normalized = {**req, "workspace": str(workspace), "sourceRoot": str(source.resolve()),
                  "designRoute": req.get("designRoute", "single"), "opusProvider": req.get("opusProvider", "claude")}
    require(normalized["designRoute"] in ("single", "dual", "strict"), "unknown design route")
    require(normalized["opusProvider"] in OPUS_PROVIDERS, "unsupported Opus provider")
    model_route(normalized, "opus")
    return normalized


def _fork_checkpoint(req, snapshot):
    manifest, source, source_request = (snapshot[key] for key in ("manifest", "state", "request"))
    require(req["id"] not in (manifest["root_run_dir_id"], source["id"])
            and req["runId"] not in (manifest["source_run"], source_request["runId"]),
            "fork requires new Run identities")
    request = {key: value for key, value in req.items() if key not in FORK_NON_REQUEST_KEYS}
    request.update(template=manifest["template"], goal=req.get("goal", source["goal"]))
    if manifest["source_execution_target_sha256"] is not None:
        request["executionTarget"] = source_request["executionTarget"]
    stages = [{key: row[key] for key in ("id", "provider", "model", "resolvedModel") if key in row}
              for row in source["stages"] if row["id"] in manifest["imported_stages"]]
    return {
        "source_root": req["sourceRoot"], "source_work": str(Path(source_request["workspace"]).resolve()
                  / ".orca" / "ai-infra" / stage_id(source["id"])),
        "source_goal_path": "control/source-goal.md" if "baseline_fork_sha256" in snapshot["anchor"]
                            else "control/store/anchor/goal.md",
        "fork_manifest": manifest, "criteria": source["criteria"], "request": request, "stages": stages,
    }


def _publish_fork(root, checkpoint, manifest):
    source = Path(checkpoint["source_root"])
    request = checkpoint["request"]
    budget = ReadBudget()
    imported = {}

    def transfer(name, expected, *, from_name=None):
        path = root / checked_name(name)
        read_root = root if os.path.lexists(path) else source
        require(not read_root.is_symlink() and read_root.is_dir(), "pinned fork source is unavailable")
        raw = budget.read_file(safe_file(read_root, name if read_root == root else from_name or name))
        require(digest(raw) == admission.hash_format(expected), "fork snapshot bytes changed: " + name)
        if read_root != root:
            parent = root
            for part in path.relative_to(root).parts[:-1]:
                parent = physical_subdir(parent, part)
            immutable(path, raw)
        return raw

    origin = physical_subdir(root, "origin")
    immutable(origin / "request.json", encoded(request))
    immutable(origin / "goal.md", request["goal"].encode())
    for name, sha in manifest["facts_sha256"].items():
        transfer("origin/facts/" + name, sha)
    source_goal = transfer("control/source-goal.md", manifest["source_goal_sha256"],
                           from_name=checkpoint["source_goal_path"])
    # Initialization publishes the destination anchor with its own goal and workflow.
    target = None
    if manifest["source_execution_target_sha256"] is not None:
        target_path = "control/store/anchor/execution-target.json"
        read_root = root if os.path.lexists(root / target_path) else source
        require(not read_root.is_symlink() and read_root.is_dir(), "pinned SSH target is unavailable")
        target = budget.read_file(safe_file(read_root, target_path))
        require(digest(target) == manifest["source_execution_target_sha256"], "frozen SSH target bytes changed")
    rep = manifest["replication_ref"]["stage"]
    transfer(f"comparisons/{rep}.md", manifest["comparison_md_sha256"])
    if manifest["fcfs_comparison_sha256"] is not None:
        transfer(f"comparisons/{rep}.json", manifest["fcfs_comparison_sha256"])
    for row in checkpoint["stages"]:
        stage = admission.identity(row["id"])
        require(stage not in imported and stage in manifest["imported_stages"],
                "checkpoint stage differs from imported manifest")
        sha = manifest["imported_stages"][stage]
        prefix = "control/store/stages/" + stage + "/"
        receipt = json.loads(transfer(prefix + "receipt.json", sha))
        require(receipt["stage"] == stage, "checkpoint stage identity changed")
        for name, sha in receipt["files"].items():
            transfer(prefix + "files/" + name, sha)
        imported[stage] = {
            **{key: row[key] for key in ("id", "provider", "model", "resolvedModel") if key in row},
            "role": receipt["kind"], "status": "sealed", "sha256": manifest["imported_stages"][stage], "imported": True,
            "parents": {alias: ref["stage"] for alias, ref in receipt["parents"].items()},
            "artifacts": sorted(receipt["files"]),
        }
        if stage == rep:
            imported[stage]["summarySha"] = manifest["comparison_md_sha256"]
            imported[stage]["artifacts"].append("baseline-comparison.md")
            if manifest["fcfs_comparison_sha256"]:
                imported[stage]["fcfsSha"] = manifest["fcfs_comparison_sha256"]
                imported[stage]["artifacts"].append("fcfs-comparison.json")
    require(imported.keys() == manifest["imported_stages"].keys(), "checkpoint is missing imported stages")
    pilot = Pilot(root)
    pilot.initialize(
        {"workspace": request["workspace"], "workspaceId": request["workspaceId"], "run": request["runId"],
         "terminal": request["terminal"], "opusProvider": request["opusProvider"], "template": manifest["template"],
         **({"opusModel": request["opusModel"]} if "opusModel" in request else {})},
        origin / "goal.md", origin / "facts", BUNDLE / "roles", ssh_target=target,
        baseline_fork=admission.encode(manifest), source_goal=source_goal,
    )
    return pilot.lock(), list(imported.values())


def fork_run(root, req):
    budget = ReadBudget()
    require(not root.is_symlink(), "fork destination cannot be a symlink")
    root = root.resolve()
    req = _fork_request(req)
    source = Path(req["sourceRoot"])
    work = Path(req["workspace"]) / ".orca" / "ai-infra" / req["id"]
    require(not _overlaps(root, work) and not any(_overlaps(destination, source) for destination in (root, work)),
            "fork destination overlaps the source or its own work area")
    checkpoint_path = root / "origin/fork-checkpoint.json"
    request_path = root / "origin/fork-request.json"

    def load_checkpoint():
        require(load(safe_file(root, "origin/fork-request.json")) == req, "fork request differs from the prepared snapshot")
        checkpoint = load(safe_file(root, "origin/fork-checkpoint.json"))
        manifest = admission.validate_baseline_fork(checkpoint["fork_manifest"])
        require("expectedSnapshotSha256" not in req or
                digest(admission.encode(manifest)) == req["expectedSnapshotSha256"],
                "fork checkpoint differs from its inspected snapshot")
        require(checkpoint["source_root"] == req["sourceRoot"] and
                digest(encoded(checkpoint["criteria"])) == manifest["inherited_criteria_sha256"],
                "fork checkpoint differs from its pinned source or criteria")
        require(all(checkpoint["request"].get(key) == value for key, value in req.items()
                    if key not in FORK_NON_REQUEST_KEYS)
                and checkpoint["request"]["template"] == manifest["template"],
                "fork checkpoint differs from its normalized request")
        return checkpoint

    source_req_raw = None
    if os.path.lexists(checkpoint_path):
        source_work = Path(load_checkpoint()["source_work"])
    else:
        source_req_raw = budget.read_file(safe_file(_check_physical_dir(source, "source Run"), "origin/request.json"))
        source_request = json.loads(source_req_raw)
        source_work = Path(source_request["workspace"]).resolve() / ".orca" / "ai-infra" / stage_id(source_request["id"])
    require(not any(_overlaps(destination, source_work) for destination in (root, work)),
            "fork destination overlaps the source work area")
    root.mkdir(parents=True, exist_ok=True)
    dbpath = root / "workflow.sqlite"
    validate_workflow_database(root)
    with closing(sqlite3.connect(dbpath, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(WORKFLOW_TABLE)
        record = db.execute("SELECT body FROM workflow WHERE id=1").fetchone()
        if os.path.lexists(checkpoint_path):
            checkpoint = load_checkpoint()
        else:
            require(not record and not any(os.path.lexists(root / name) for name in
                    ("origin/request.json", "control/input-lock.json")), "fork destination already belongs to a Run")
            try:
                snapshot = verify_source_baseline(source, budget=budget, preloaded_request=source_req_raw)
            except PendingBaselineReplanError:
                if "expectedSnapshotSha256" not in req:
                    raise
                db.rollback()
                return {"staleSnapshot": True, "error": "Source baseline started a replan since inspection. "
                        "Refresh and start a new fork after replanning completes."}
            if ("expectedSnapshotSha256" in req
                    and digest(admission.encode(snapshot["manifest"])) != req["expectedSnapshotSha256"]):
                db.rollback()
                return {"staleSnapshot": True, "error": "Source baseline or criteria changed since inspection. "
                        "Refresh and start a new fork."}
            checkpoint = _fork_checkpoint(req, snapshot)
        require(Path(checkpoint["source_work"]) == source_work, "fork source work area changed")
        manifest = checkpoint["fork_manifest"]
        sha = digest(admission.encode(manifest))
        if record:
            admission.load_baseline_fork(root / "control/store", sha)
            return shown(root, json.loads(record[0]))
        reserve_work_area(work, {"root": str(root), "id": req["id"], "runId": req["runId"]},
                          require_owner_for_existing=True)
        if not os.path.lexists(checkpoint_path):
            origin = physical_subdir(root, "origin")
            if os.path.lexists(request_path):
                require(load(safe_file(root, "origin/fork-request.json")) == req, "fork request differs")
            else:
                replace_unlocked(request_path, encoded(req))
            replace_unlocked(checkpoint_path, encoded(checkpoint))
            fsync_directory(origin)
        lock, imported = _publish_fork(root, checkpoint, manifest)
        request = checkpoint["request"]
        state = {key: request[key] for key in ("id", "workspaceId", "workspace", "goal", "designRoute",
                 "template", "opusProvider", "opusModel") if key in request}
        state.update(stages=imported, decisions=[], criteria=checkpoint["criteria"], updatedAt=now(),
                     location=(request.get("executionTarget") or {}).get("destination", "local"),
                     baselineFamilyKey=manifest["baseline_family_key"],
                     forkedFrom={"sourceRun": manifest["source_run"], "rootRunId": manifest["root_run_dir_id"],
                                 "parentRunId": manifest["parent_run_dir_id"]})
        record_entry(state, dict(ts=state["updatedAt"], stage=state["id"], kind="fork_origin", commit="",
                                 verdict="imported", summary="Frozen baseline from " + manifest["parent_run_dir_id"],
                                 evidence="control/store/anchor/baseline-fork.json"))
        open_g2(root, state, lock)
        db.execute("INSERT INTO workflow(id,body) VALUES (1,?)", (json.dumps(state, ensure_ascii=False),))
        return shown(root, state)


def author_parents(root, state, kind):
    if kind == "plan":
        metrics = latest(state, "metrics")
        return {**metrics["parents"], "metrics": metrics["id"]}
    fork = run_baseline_fork(root, required=bool(state.get("forkedFrom")))
    links = {role: baseline_row(root, state, role, fork=fork)["id"] for role in ("baseline", "replication", "metrics")}
    if analysis := baseline_row(root, state, "baseline_analysis", fork=fork):
        links["baseline_analysis"] = analysis["id"]
    return links


def begin_design(root, state, kind):
    moving(state, kind)
    if state["designRoute"] in ("dual", "strict"):
        cohort = uuid.uuid4().hex
        attested = {}
        if state["designRoute"] == "strict":
            config_file = root / "strict-pair.json"
            try:
                require(os.name == "posix", "strict coordination needs private POSIX run directories")
                if not config_file.is_file():
                    raise ValueError(
                        "Configure two independently administered author environments for strict mode"
                    )
                import strict_pair

                config = config_file.read_bytes()
                proof = encoded(strict_pair.preflight(json.loads(config)))
                folder = root / "control/strict" / cohort
                immutable(folder / "config.json", config)
                immutable(folder / "attestation.json", proof)
                attested = {"configSha": digest(config), "proofSha": digest(proof)}
            except (
                ImportError,
                OSError,
                ValueError,
                KeyError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as exc:
                state["pendingDesign"] = kind
                gate(state, "isolation", ["retry", "dual", "single", "stop"])
                state["error"] = str(exc)
                return
        for role in ("gemini_draft", "opus_draft"):
            row = enqueue(state, role)
            row["pair"] = cohort
            if attested:
                row["strict"] = attested
    else:
        enqueue(state, kind, author_parents(root, state, kind))


def initial_review(state, kind, author):
    enqueue(state, kind, {("plan" if kind == "review" else "design"): author["id"]})


def start_code_review(state, author):
    enqueue(
        state,
        "code_review",
        {
            **parents(state, design="design", approval="design_review"),
            "candidate": author["id"],
            **(
                {"previous_code_review": author["parents"]["previous_code_review"]}
                if "previous_code_review" in author["parents"]
                else {}
            ),
        },
        follow=author["parents"].get("previous_code_review"),
    )


def start_candidate_verification(root, state, candidate):
    fork = run_baseline_fork(root, required=bool(state.get("forkedFrom")))
    enqueue(
        state,
        "candidate_verification",
        {
            **{role: baseline_row(root, state, role, fork=fork)["id"] for role in ("baseline", "plan", "approval")},
            **parents(state, design="design", design_approval="design_review"),
            "candidate": candidate,
        },
    )


def revise(state, kind, review, **feedback):
    author = latest(state, kind)
    oldkey = FOLLOW_PREDECESSORS[kind]
    reviewkey = FOLLOW_PREDECESSORS[review["role"]]
    links = dict(author["parents"])
    links.pop("triage", None)
    if kind == "plan":
        for key in ("baseline", "replication", "baseline_analysis", "supplement"):
            links.pop(key, None)
    if kind == "implementation":
        links.pop("assessment", None)
        links.pop("previous_verification", None)
    links.update({oldkey: author["id"], reviewkey: review["id"], **feedback})
    moving(state, kind)
    enqueue(state, kind, links, follow=author["id"])


def candidate_receipt(state, role, candidate):
    return next(
        (row for row in reversed(state["stages"])
         if row["role"] == role and row["status"] == "sealed"
         and row["parents"]["candidate"] == candidate),
        None,
    )


def verification_feedback(state, review):
    verified = candidate_receipt(state, "candidate_verification", review["parents"]["candidate"])
    return {"previous_verification": verified["id"]} if verified else {}


def return_target(state):
    target = state["returnTo"]
    return (target["authorKind"], target["reviewId"]) if isinstance(target, dict) else target


def offer_criteria_amendment(root, state, lock, index, *sources):
    if not state.get("criteria") or not has_capability(lock, "amend_criteria"):
        return
    current_gate = state["gate"]
    if current_gate["id"] != "G3" or not has_capability(lock, "direct_g3_on_clean_pass"):
        current_gate["choices"].insert(index, "amend_criteria")
    current_gate["currentCriteria"] = "\n".join(row["statement"] for row in state["criteria"])
    for source in sources:
        if not source or any(
            "previousCriteria" in record and source["id"] in record["subjects"]
            for record in state["decisions"]
        ):
            continue
        hand = json.loads(sealed_file(root, source, sealed_receipt(root, source), "handoff.json"))
        if proposal := hand.get("proposed_amendment"):
            current_gate["proposedAmendment"] = proposal
            break


def open_review_budget(root, state, lock, author_kind, review, triage=None):
    choices = ["revise", "revise_design", "stop"] if author_kind == "implementation" else ["revise", "stop"]
    gate(state, "review_budget", choices)
    offer_criteria_amendment(root, state, lock, -1, triage, review)


def return_review(root, state, lock, author_kind, review, **feedback):
    role = review["role"]
    previous_id = review["parents"].get(FOLLOW_PREDECESSORS[role])
    previous = stage_by_id(state, previous_id) if previous_id else None
    if not previous or load(package(root, previous) / "receipt.json")["decision"]["verdict"] != "changes_requested":
        revise(state, author_kind, review, **feedback)
        return
    state["returnTo"] = {"authorKind": author_kind, "reviewId": review["id"]}
    if not has_capability(lock, "deadlock_triage"):
        open_review_budget(root, state, lock, author_kind, review)
        return
    subject_key = BUSINESS_REVIEWS[role]
    links = {
        "subject": review["parents"][subject_key],
        "previous_subject": previous["parents"][subject_key],
        "review": review["id"],
        "previous_review": previous_id,
    }
    if "previous_verification" in feedback:
        links["verification"] = feedback["previous_verification"]
    moving(state, "deadlock_triage")
    enqueue(state, "deadlock_triage", links)


def revise_design(root, state, review, **feedback):
    design = latest(state, "design")
    candidate = review["parents"]["candidate"]
    moving(state, "design")
    enqueue(
        state,
        "design",
        {
            **author_parents(root, state, "design"),
            **parents(state, previous_design_review="design_review"),
            "previous_design": design["id"],
            "previous_candidate": candidate,
            "previous_code_review": review["id"],
            **verification_feedback(state, review),
            **feedback,
        },
        follow=design["id"],
    )


def open_g2(root, state, lock):
    fork = run_baseline_fork(root, required=bool(state.get("forkedFrom")))
    analyzes = has_capability(lock, "baseline_analysis")
    choices = ["develop", "replan_baseline", "supplement", "stop"] if analyzes else ["develop", "supplement", "stop"]
    gate(state, "G2", ["develop", "stop"] if fork else choices)
    analysis = baseline_row(root, state, "baseline_analysis", fork=fork) if analyzes else None
    if analysis:
        hand = json.loads(sealed_file(root, analysis, sealed_receipt(root, analysis), "handoff.json"))
        state["gate"].update(summary=hand["summary"], recommendation=hand["recommendation"],
                             analysisStageId=analysis["id"])
    offer_criteria_amendment(root, state, lock, -1 if fork else -2, analysis, baseline_row(root, state, "approval", fork=fork))


def open_g3(root, state, lock, review, verdict):
    choices = ["revise", "revise_design", "archive"]
    if verdict == "passed":
        choices.insert(0, "deliver")
    gate(state, "G3", choices)
    offer_criteria_amendment(root, state, lock, -1, review)


def clean_delivery(root, state, lock, review, verified):
    if not has_capability(lock, "direct_g3_on_clean_pass"):
        return False
    reviewed, verification = (sealed_receipt(root, stage) for stage in (review, verified))
    review_hand = json.loads(sealed_file(root, review, reviewed, "handoff.json"))
    verified_hand = json.loads(sealed_file(root, verified, verification, "handoff.json"))
    if verified_hand["verdict"] != "passed" or review_hand.get("findings"):
        return False
    candidate = verified_hand["candidate_sha"]
    require(reviewed["parents"]["candidate"] == verification["parents"]["candidate"]
            and review_hand["candidate_sha"] == candidate, "candidate changed between reviews")
    criteria = verified_hand["criterion_results"]
    summary = f"Code review approved candidate {candidate[:12]} with no findings. All acceptance criteria met."
    env_lines = []
    if has_capability(lock, "inference_engine_guardrails"):
        env_lines, drift = candidate_environment_note(root, state, verified)
        if drift:
            summary += " " + environment_drift(drift)
    lines = ["# Candidate delivery", "", f"Candidate commit: `{candidate}`", "", summary, ""]
    for result in criteria:
        lines.extend([
            f'- **{result["id"]}** ({result["status"]}): {result["observation"]}',
            f'  Evidence ID: `{result["evidence_id"]}`',
        ])
    content = ("\n".join(lines + env_lines) + "\n").encode()
    immutable(root / "comparisons" / (verified["id"] + "-delivery.md"), content)
    if has_capability(lock, "experiment_ledger"):
        record_entry(state, dict(ts=now(), stage=verified["id"], kind="clean_delivery", commit=candidate[:12],
                                 verdict="ready_for_g3", summary=summary, evidence=f"{verified['id']}/delivery-summary.md"))
    verified["deliverySummarySha"] = digest(content)
    if "delivery-summary.md" not in verified["artifacts"]:
        verified["artifacts"].append("delivery-summary.md")
    open_g3(root, state, lock, review, verified_hand["verdict"])
    state["gate"].update(summary=summary, analysisStageId=verified["id"])
    return True


def finish_phase(root, state, rows, *, lock=None):
    if lock is None:
        lock = Pilot(root).lock()
    row = rows[-1]
    kind = row["role"]

    def receipt(s):
        return load(package(root, s) / "receipt.json")

    if row.get("pair"):
        drafts = [
            r
            for r in state["stages"]
            if r.get("pair") == row["pair"] and r["status"] == "sealed"
        ]
        require(len(drafts) == 2, "both drafts must be sealed")
        require(
            drafts[0]["session"] != drafts[1]["session"],
            "independent designs share a session",
        )
        require(
            drafts[0]["packetSha"] == drafts[1]["packetSha"], "neutral inputs differ"
        )
        if drafts[0].get("strict"):
            witnesses = [receipt(s)["done"] for s in drafts]
            require(
                drafts[0]["strict"] == drafts[1].get("strict")
                and witnesses[0]["remote_environment"]
                != witnesses[1]["remote_environment"],
                "strict authors did not originate in two attested environments",
            )
        pair_receipt = {
            "pair": row["pair"],
            "packetSha": drafts[0]["packetSha"],
            "authors": [
                {
                    "stage": s["id"],
                    "sha256": s["sha256"],
                    "session": s["session"],
                    "dispatchId": s["dispatchId"],
                }
                for s in drafts
            ],
        }
        arbitrate = has_capability(lock, "design_arbiter")
        path = root / "pairs" / (row["pair"] + ".json")
        if arbitrate or not path.exists() or "blindSlots" in load(path):
            ordered = sorted(drafts, key=lambda s: s["role"])
            if int(digest(row["pair"].encode())[0], 16) % 2:
                ordered.reverse()
            pair_receipt["blindSlots"] = dict(zip(
                ("proposal_a", "proposal_b"), (s["id"] for s in ordered)
            ))
        content = encoded(pair_receipt)
        immutable(path, content)
        state.setdefault("publishedPairs", {})[row["pair"]] = digest(content)
        target = state["phase"]
        links = author_parents(root, state, target)
        if arbitrate:
            arbiter = enqueue(state, "design_arbiter", links)
            arbiter.update(pairTarget=target, arbiterPair=row["pair"])
            moving(state, "design_arbiter")
        else:
            enqueue(state, target, {**links, **{s["role"]: s["id"] for s in drafts}})
    elif kind == "design_arbiter":
        drafts = blind_slots(root, state, row["arbiterPair"]).values()
        require(all(row["session"] != sealed_receipt(root, s)["done"]["session"] for s in drafts),
                "arbiter must use a session distinct from both drafts")
        target = row["pairTarget"]
        moving(state, target)
        enqueue(state, target, {**author_parents(root, state, target),
                                **{s["role"]: s["id"] for s in drafts}, "arbiter": row["id"]})
    elif kind == "facts":
        gate(state, "facts", ["confirm", "clarify", "stop"])
        proposed = artifact(root, state, {"stageId": row["id"], "name": "report.md"})
        evidence = artifact(root, state, {"stageId": row["id"], "name": "handoff.json"})
        state["gate"]["draft"] = proposed["text"]
        questions = json.loads(evidence["text"]).get("questions")
        if questions:
            state["gate"]["questions"] = questions
    elif kind in ("research_codebase", "research_external"):
        codebase, external = (latest_optional(state, role) for role in ("research_codebase", "research_external"))
        require(codebase and external, "both research scouts must be sealed")
        require(codebase["session"] != external["session"], "research scouts share a session")
        scouts = {"codebase": codebase["id"], "external": external["id"]}
        if has_capability(lock, "direct_scout_metrics"):
            moving(state, "metrics")
            enqueue(state, "metrics", scouts, route="astra")
        else:
            enqueue(state, "research", scouts)
    elif kind == "research":
        moving(state, "metrics")
        enqueue(state, "metrics", parents(state, research="research"))
    elif kind == "metrics":
        gate(state, "G1", ["approve", "stop"])
    elif kind in ("plan", "design"):
        review_type = "review" if kind == "plan" else "design_review"
        previous = FOLLOW_PREDECESSORS[review_type]
        if previous in row["parents"]:
            reviewer = row["parents"][previous]
            enqueue(
                state,
                review_type,
                {kind: row["id"], previous: reviewer},
                follow=reviewer,
            )
        else:
            initial_review(state, review_type, row)
    elif kind in ("review", "design_review"):
        author_kind = "plan" if kind == "review" else "design"
        if receipt(row)["decision"]["verdict"] == "changes_requested":
            return_review(root, state, lock, author_kind, row)
        elif kind == "review":
            moving(state, "baseline")
            enqueue(state, "baseline", parents(state, plan="plan", approval="review"))
        else:
            moving(state, "implementation")
            enqueue(
                state,
                "implementation",
                parents(state, design="design", approval="design_review"),
            )
    elif kind == "baseline":
        moving(state, "replication")
        enqueue(
            state,
            "replication",
            parents(state, plan="plan", approval="review", baseline="baseline"),
        )
    elif kind in ("replication", "supplement"):
        if kind == "replication":
            baseline = latest(state, "baseline")
            base = receipt(baseline).get("remote_execution")
            replica = receipt(row).get("remote_execution")
            if base or replica:
                keys = (
                    "target_sha256",
                    "host",
                    "machine",
                    "python",
                    "python_version",
                    "bench_sha256",
                    "facts_sha256",
                    "source_root",
                )
                require(
                    base
                    and replica
                    and all(base.get(k) == replica.get(k) for k in keys),
                    "Remote environments differ between runs",
                )
            from comparison import compare, comparison_observations, summarize_comparison

            ledger_enabled = has_capability(lock, "experiment_ledger")
            baseline_commit = ""
            if state["template"] == "fcfs":
                sys.path.insert(0, str(BUNDLE / "experiments/fcfs"))
                from reconcile import reconcile
                from check_raw import verify

                store = root / "control/store"
                report = reconcile(store, baseline["id"], row["id"])
                report["raw_checks"] = [
                    verify(store, root / "origin/facts", s["id"])
                    for s in (baseline, row)
                ]
                content = encoded(report)
                immutable(root / "comparisons" / (row["id"] + ".json"), content)
                row["fcfsSha"] = digest(content)
                if "fcfs-comparison.json" not in row["artifacts"]:
                    row["artifacts"].append("fcfs-comparison.json")
                comparison_summary = (
                    f"{report['pairs_per_run']} measured pairs per run. "
                    f"{report['benefiting_large_positions']} large-queue positions met the template's benefit screen. "
                    f"Small-queue guards met: {report['all_small_guards_met']}. "
                    f"Maximum relative difference: {report['worst_large_relative_difference']:.2%}."
                )
                summary = (
                    f"# FCFS baseline and independent replication\n\n{comparison_summary}\n\n"
                    "Compare the frozen user criteria before the investment decision. Full data: fcfs-comparison.json.\n"
                ).encode()
                if ledger_enabled:
                    provenance = safe_file(root, "origin/facts/provenance.json").read_bytes()
                    require(digest(provenance) == lock["facts"]["provenance.json"], "FCFS provenance changed")
                    baseline_commit = json.loads(provenance)["commit"][:12]
            else:
                pilot = Pilot(root)
                observations = comparison_observations(pilot, baseline, row)
                summary = compare(pilot, baseline, row, observations=observations)
                if ledger_enabled:
                    comparison_summary = summarize_comparison(pilot, baseline, row, observations=observations)
            if has_capability(lock, "inference_engine_guardrails"):
                env_lines, drift = environment_note(sealed_receipt(root, baseline), sealed_receipt(root, row))
                if env_lines:
                    summary += ("\n".join(env_lines) + "\n").encode()
                if drift and ledger_enabled:
                    comparison_summary += " " + environment_drift(drift)
            immutable(root / "comparisons" / (row["id"] + ".md"), summary)
            row["summarySha"] = digest(summary)
            if "baseline-comparison.md" not in row["artifacts"]:
                row["artifacts"].append("baseline-comparison.md")
            if ledger_enabled:
                record_entry(state, dict(ts=now(), stage=row["id"], kind="baseline", commit=baseline_commit,
                                         verdict="reconciled", summary=comparison_summary,
                                         evidence=f"{row['id']}/baseline-comparison.md"))
            if has_capability(lock, "baseline_analysis"):
                moving(state, "baseline_analysis")
                enqueue(state, "baseline_analysis", parents(
                    state, plan="plan", baseline="baseline", replication="replication", metrics="metrics"
                ))
                return
        open_g2(root, state, lock)
    elif kind == "baseline_analysis":
        open_g2(root, state, lock)
    elif kind == "implementation":
        moving(state, "candidate_checks")
        start_code_review(state, row)
        if not lock.get("execution_target_sha256"):
            start_candidate_verification(root, state, row["id"])
    elif kind in ("candidate_verification", "code_review"):
        candidate = row["parents"]["candidate"]
        review = candidate_receipt(state, "code_review", candidate)
        verified = candidate_receipt(state, "candidate_verification", candidate)
        require(review, "candidate has no sealed code review")
        require(
            not verified or verified["session"] != review["session"],
            "independent reviewer and verifier cannot share a session",
        )
        if receipt(review)["decision"]["verdict"] == "changes_requested":
            return_review(root, state, lock, "implementation", review, **verification_feedback(state, review))
        elif not verified:
            start_candidate_verification(root, state, candidate)
        elif not clean_delivery(root, state, lock, review, verified):
            moving(state, "assessment")
            enqueue(
                state,
                "assessment",
                {"candidate": candidate, "code_review": review["id"], "verification": verified["id"]},
            )
    elif kind == "deadlock_triage":
        author_kind, review_id = return_target(state)
        hand = json.loads(artifact(root, state, {"stageId": row["id"], "name": "handoff.json"})["text"])
        open_review_budget(root, state, lock, author_kind, stage_by_id(state, review_id), row)
        state["gate"].update(summary=hand["summary"], recommendation=hand["recommended_action"], triageStageId=row["id"])
    elif kind == "assessment":
        review = stage_by_id(state, row["parents"]["code_review"])
        verified = stage_by_id(state, row["parents"]["verification"])
        hand = load(package(root, verified) / "files/handoff.json")
        open_g3(root, state, lock, review, hand["verdict"])
        if has_capability(lock, "inference_engine_guardrails"):
            _, drift = candidate_environment_note(root, state, verified)
            if drift:
                state["gate"]["summary"] = environment_drift(drift)
    elif kind == "meta_review":
        hand = json.loads(sealed_file(root, row, sealed_receipt(root, row), "handoff.json"))
        record_lessons(root, state, hand)
        state.update(state.pop("terminalState"))


def decide(root, state, req):
    fingerprint = digest(json.dumps(req, sort_keys=True, ensure_ascii=False).encode())
    for record in state["decisions"]:
        if record["token"] == req.get("token"):
            require(
                record.get("requestSha") == fingerprint,
                "this decision token already has a different response",
            )
            return
    g = state.get("gate")
    require(
        g and (g["id"], g["token"]) == (req.get("gate"), req.get("token")),
        "decision is stale",
    )
    choice = req.get("decision")
    require(choice in g["choices"], "decision is unavailable")
    note = req.get("note", "")
    if choice in ("supplement", "revise", "revise_design", "clarify", "replan_baseline") and g["id"] != "review_budget":
        require(isinstance(note, str) and note.strip(), "specify the requested changes")
    if choice == "amend_criteria":
        require(isinstance(note, str) and note.strip(), "specify the reason for amending criteria")
    receipt_path = root / "decisions" / (g["token"] + ".json")
    d = {"gate": g["id"], "token": g["token"], "decision": choice, "note": note}
    if receipt_path.exists():
        saved = load(receipt_path)
        require(saved.get("requestSha") == fingerprint, "this gate already recorded a different decision")
        if "at" in saved:
            d["at"] = saved["at"]
    else:
        d["at"] = now()
    d["requestSha"] = fingerprint
    d["subjects"] = {
        s["id"]: s["sha256"] for s in state["stages"] if s["status"] == "sealed"
    }
    if g["id"] == "facts" and choice == "confirm":
        stage = latest(state, "facts")
        brief = artifact(root, state, {"stageId": stage["id"], "name": "report.md"})["text"]
        require(brief == g["draft"], "the shared facts draft differs from the user preview")
        raw = brief.encode()
        d.update(briefSha256=digest(raw), stage=stage["id"])
        # Persist the user's exact choice before publishing files so a retry cannot choose another draft.
        immutable(receipt_path, encoded(d))
        pilot = Pilot(root)
        for parent in (root / "origin", pilot.work):
            immutable(physical_subdir(parent, "facts") / "BRIEF.md", raw)
        immutable(pilot.control / "fact-confirmation.json", encoded({
            "token": g["token"], "decisionSha256": digest(encoded(d)),
        }))
    amends = choice == "amend_criteria" or (
        g["id"] == "G3" and choice == "revise_design" and g.get("currentCriteria")
        and "amend_criteria" not in g["choices"] and req.get("criteria")
    )
    if (g["id"] == "G1" and choice == "approve") or amends:
        require(
            isinstance(req.get("criteria"), str) and req["criteria"].strip(),
            "Provide the full updated criteria" if amends
            else "G1 needs the approved scope, criteria, guardrails and budget",
        )
        if amends:
            d["previousCriteria"] = state["criteria"]
        d["criteria"] = req["criteria"]
        state["criteria"] = [
            {"id": f"G1-{i:02d}", "statement": line}
            for i, line in enumerate(
                [text.strip() for text in req["criteria"].splitlines() if text.strip()],
                1,
            )
        ]
        if choice == "approve" and req.get("designRoute"):
            require(req["designRoute"] in ("single", "dual", "strict"), "invalid route")
            state["designRoute"] = req["designRoute"]
    if g["id"] == "G2" and choice == "develop":
        target = load(root / "origin/request.json").get("executionTarget")
        require(
            not target or target.get("source_root"),
            "SSH candidate verification needs the remote source checkout; initialize a new run with its source root",
        )
        repo = Path(req.get("repository") or state["workspace"]).resolve(strict=True)
        require(repo.is_dir(), "select a local Git repository for implementation")
        require(
            git(repo, "rev-parse", "--is-inside-work-tree").strip() == b"true",
            "implementation requires a Git checkout",
        )
        pinned = None
        if state["template"] == "fcfs":
            provenance = safe_file(root, "origin/facts/provenance.json").read_bytes()
            require(digest(provenance) == Pilot(root).lock()["facts"]["provenance.json"], "FCFS provenance changed")
            pinned = json.loads(provenance)["commit"]
        supplied = req.get("commit") or pinned or "HEAD"
        require(
            supplied == "HEAD" or re.fullmatch(r"[0-9a-fA-F]{7,64}", supplied),
            "invalid candidate base",
        )
        sha = (
            git(repo, "rev-parse", "--verify", supplied + "^{commit}").decode().strip()
        )
        require(
            not pinned or sha == pinned,
            "FCFS implementation must start from the source commit of the measured baseline",
        )
        d.update(repository=str(repo), commit=commit(repo, sha))
        state["source"] = {"repository": str(repo), "commit": sha}
        if req.get("designRoute"):
            require(req["designRoute"] in ("single", "dual", "strict"), "invalid route")
        state["designRoute"] = req.get("designRoute", state["designRoute"])
    state["decisions"].append(d)
    state.pop("gate")
    if choice == "stop" and "terminalState" in state:
        state.update(state.pop("terminalState"))
        state.pop("technicalReturn", None)
    elif choice in ("stop", "deliver", "archive"):
        state.update(
            status={"stop": "stopped", "deliver": "completed", "archive": "archived"}[
                choice
            ],
            phase=choice,
        )
    elif g["id"] == "facts":
        if choice == "confirm":
            start_research(state, pilot.lock())
        else:
            author = latest(state, "facts")
            moving(state, "facts")
            revision = enqueue(state, "facts", {"previous_facts": author["id"]}, follow=author["id"])
            revision["replyToken"] = g["token"]
    elif g["id"] == "isolation":
        state["designRoute"] = "strict" if choice == "retry" else choice
        begin_design(root, state, state.pop("pendingDesign"))
    elif choice in ("approve", "develop"):
        kind = "plan" if choice == "approve" else "design"
        begin_design(root, state, kind)
    elif g["id"] == "G2" and choice == "replan_baseline":
        links = {**author_parents(root, state, "plan"), **parents(
            state, previous_plan="plan", previous_review="review", baseline="baseline", replication="replication"
        )}
        if analysis := latest_optional(state, "baseline_analysis"):
            links["baseline_analysis"] = analysis["id"]
        supplement = latest_optional(state, "supplement")
        if (supplement and not has_capability(Pilot(root).lock(), "baseline_analysis_followup")
                and supplement["parents"].get("replication") == links["replication"]):
            links["supplement"] = supplement["id"]
        moving(state, "plan")
        enqueue(state, "plan", links, follow=links["previous_plan"])
    elif g["id"] == "G2" and choice == "amend_criteria":
        open_g2(root, state, Pilot(root).lock())
    elif choice == "supplement":
        links = parents(state, baseline="baseline", replication="replication", metrics="metrics")
        analysis = latest_optional(state, "baseline_analysis")
        if analysis and has_capability(Pilot(root).lock(), "baseline_analysis_followup"):
            moving(state, "baseline_analysis")
            analysis_id = analysis["id"]
            revision = enqueue(state, "baseline_analysis", {
                **links, **parents(state, plan="plan"), "previous_analysis": analysis_id,
            }, follow=analysis_id)
            revision["replyToken"] = g["token"]
        else:
            moving(state, "supplement")
            enqueue(state, "supplement", links)
    elif g["id"] == "review_budget":
        if "technicalReturn" in state:
            failed = state.pop("technicalReturn")
            moving(state, failed["phase"])
            repair_delivery(state, stage_by_id(state, failed["stage"]))
        else:
            kind, review_id = return_target(state)
            state.pop("returnTo")
            review = stage_by_id(state, review_id)
            feedback = {"triage": g["triageStageId"]} if "triageStageId" in g else {}
            if choice == "revise_design":
                revise_design(root, state, review, **feedback)
            else:
                if kind == "implementation":
                    feedback.update(verification_feedback(state, review))
                revise(state, kind, review, **feedback)
    elif g["id"] == "G3":
        review = latest(state, "code_review")
        assessment = candidate_receipt(state, "assessment", review["parents"]["candidate"])
        feedback = {"assessment": assessment["id"]} if assessment else {}
        if choice in ("revise_design", "amend_criteria"):
            revise_design(root, state, review, **feedback)
        elif choice == "revise":
            revise(state, "implementation", review, **verification_feedback(state, review), **feedback)
    immutable(receipt_path, encoded(d))
    if g["id"] in ("G1", "G2", "G3", "review_budget") and has_capability(Pilot(root).lock(), "experiment_ledger"):
        record_entry(state, dict(ts=d["at"], stage=d["token"], kind=f"gate:{g['id']}", commit=d.get("commit", "")[:12],
                                 verdict=choice, summary=d["note"] or d.get("criteria", ""),
                                 evidence=f"decisions/{d['token']}.json"))


def stall_ms(key, default):
    try:
        seconds = int(os.environ.get("ORCA_AI_INFRA_" + key + "_STALL_SECONDS", default))
    except ValueError:
        seconds = default
    return max(seconds, 0) * 1000


def pending_wait(lock, row, pending):
    wait = pending.get("wait")
    if wait and wait["kind"] == "provider_usage_limit":
        return wait
    clock = activity_ms(now())
    swarm_stage = (
        has_capability(lock, SWARM_DESIGN_CAPABILITY)
        and row["role"] in SWARM_DESIGN_STAGES
        and not row.get("repair")
    )
    if (wait and wait["kind"] == "waiting_worker_receipt"
            and clock - wait["endedAt"] >= stall_ms("RECEIPT", 1200 if swarm_stage else 600)):
        return {**wait, "stalled": True}
    remote = row["role"] in MEASUREMENT_KINDS and lock.get("execution_target_sha256")
    limit = stall_ms("REMOTE", 3600) if remote else stall_ms("STAGE", 1500)
    activity = activity_ms(pending.get("lastActivityAt")) or activity_ms(row.get("dispatchedAt"))
    if activity and clock - activity >= limit:
        return {"kind": "stalled", "endedAt": activity, "stalled": True}
    return wait


def active_stages(state):
    return [row for row in state["stages"] if row["status"] in ("ready", "running")
            and (state["phase"] != "meta_review" or row["role"] == "meta_review")]


def stage_ledger_entry(root, state, row, canonical, ts, *, lock):
    kind = LEDGER_STAGES[row["role"]]
    hand = json.loads(sealed_file(root, row, canonical, "handoff.json"))
    evidence = "report.md"
    if kind == "baseline_analysis":
        candidate = ""
        verdict, summary = f"{hand['reproducibility']}:{hand['recommendation']}", hand["summary"]
    elif kind == "assessment":
        parent = stage_by_id(state, row["parents"]["candidate"])
        candidate = json.loads(sealed_file(root, parent, sealed_receipt(root, parent), "handoff.json"))["candidate_sha"]
        verdict, summary = "assessed", "candidate assessment sealed"
        if has_capability(lock, "inference_engine_guardrails"):
            verified = stage_by_id(state, row["parents"]["verification"])
            _, drift = candidate_environment_note(root, state, verified)
            if drift:
                summary += ". " + environment_drift(drift)
    else:
        candidate = hand["candidate_sha"]
        if kind == "candidate":
            verdict, summary, evidence = "submitted", "candidate patch sealed", "candidate.patch"
        elif kind == "code_review":
            blockers = sorted(key for key, status in canonical["blocker_states"].items() if status == "open")
            verdict = f"changes_requested ({len(blockers)} blockers)" if blockers else "approved"
            summary = ",".join(blockers) if blockers else "no blockers"
        else:
            results = hand["criterion_results"]
            met = sum(result["status"] == "met" for result in results)
            verdict = f"{hand['verdict']} ({met}/{len(results)} met)"
            summary = ",".join(f"{r['id']}:{r['status']}" for r in results)
    return dict(ts=ts, stage=row["id"], kind=kind, commit=candidate[:12], verdict=verdict,
                summary=summary, evidence=f"{row['id']}/{evidence}")


def advance(root, state, recover):
    if state["status"] == "blocked":
        require(recover, "use collect to retry a blocked dispatch")
        moving(state, state["phase"])
    if state["status"] != "running":
        return
    p = Pilot(root)
    lock = p.lock()
    active = active_stages(state)
    if not active:
        tail = state["stages"][-1]
        require(tail["status"] == "sealed", "no runnable stage")
        finish_phase(root, state, [tail], lock=lock)
        return
    # Commit one native launch receipt before another potentially slow launch.
    for row in sorted(active, key=lambda s: s["status"] != "ready"):
        if row["status"] == "ready":
            data, fix, blind_proposals = prepare_task(root, p, state, row, lock=lock)
            assigned_model = (row["provider"], row["model"])
            default_route = ROLES[row["role"]][0]
            route = (
                default_route
                if model_route(state, default_route) == assigned_model
                else next(
                    (
                        name
                        for name in ("gemini", "sol", "astra", "opus")
                        if model_route(state, name) == assigned_model
                    ),
                    default_route,
                )
            )
            launch = p.start(
                row["id"],
                row["role"],
                row["parents"],
                follow=row.get("follow"),
                repair=row.get("repair"),
                fix=fix,
                supplied=data,
                route=route,
                blind_proposals=blind_proposals,
                source_base=state.get("source", {}).get("commit"),
                lock=lock,
            )
            row.update(status="running", dispatchId=launch["dispatchId"])
            row.setdefault("dispatchedAt", now())
            if launch.get("session"):
                row["session"] = launch["session"]
            return
        try:
            receipt = p.settle(row["id"], lock=lock)
        except (ValueError, KeyError, OSError, TypeError) as exc:
            if not (p.control / "rejected" / row["id"] / "decision.json").is_file():
                raise
            row["status"] = "rejected"
            rejection = load(p.control / "rejected" / row["id"] / "decision.json")
            formal = row["role"] in ("baseline", "replication") or (
                row["role"] == "candidate_verification"
                and lock.get("execution_target_sha256")
            )
            if formal and "measurement_source" not in rejection:
                gate(state, "review_budget", ["stop"])
                state["error"] = (
                    "The original authorized measurement cannot be recovered. Stop and open a new run to approve another measurement. "
                    + str(exc)
                )
                return
            if row.get("repair"):
                state["technicalReturn"] = {"stage": row["id"], "phase": state["phase"]}
                gate(state, "review_budget", ["revise", "stop"])
                state["error"] = (
                    "The corrected delivery still failed admission. " + str(exc)
                )
                return
            repair_delivery(state, row)
            continue
        if receipt.get("state") in ("pending", "await_native_settlement"):
            if receipt.get("session"):
                row["session"] = receipt["session"]
            if wait := pending_wait(lock, row, receipt):
                row["wait"] = wait
            else:
                row.pop("wait", None)
            continue
        canonical = sealed_receipt(root, {**row, "sha256": receipt["sha256"]})
        ledger = None
        if row["role"] in LEDGER_STAGES and has_capability(lock, "experiment_ledger"):
            entry = stage_ledger_entry(root, state, row, canonical, now(), lock=lock)
            ledger = prepare_entry(state, entry, extra_identities=(canonical["done"]["session"],))
        row.pop("wait", None)
        row.update(
            status="sealed",
            artifacts=sorted(canonical["files"]),
            sha256=receipt["sha256"],
            session=canonical["done"]["session"],
            provider=canonical["done"].get("provider", row["provider"]),
            **({"resolvedModel": canonical["done"]["resolvedModel"]} if "resolvedModel" in canonical["done"] else {}),
        )
        if ledger is not None:
            commit_prepared_entry(state, *ledger)
    if not active_stages(state):
        finish_phase(root, state, [row for row in active if row["status"] == "sealed"], lock=lock)


def shown(root, state):
    visible = {
        k: state[k]
        for k in (
            "id",
            "workspaceId",
            "goal",
            "status",
            "phase",
            "updatedAt",
            "location",
            "designRoute",
            "template",
            "opusProvider",
            "gate",
            "error",
        )
        if k in state
    }
    rows = []
    for row in state["stages"]:
        public = {
            k: row[k]
            for k in (
                "id",
                "role",
                "model",
                "resolvedModel",
                "provider",
                "designSwarm",
                "status",
                "session",
                "dispatchId",
                "artifacts",
                "wait",
            )
            if k in row
        }
        visibility = chat_visibility(state, row)
        if row.get("imported"):
            public["imported"] = True
            public.pop("dispatchId", None)
            public.pop("session", None)
        if visibility:
            public["chatVisibility"] = visibility
            if visibility == "awaiting_pair":
                public["artifacts"] = []
            public.pop("dispatchId", None)
            public.pop("session", None)
        rows.append(public)
    visible["stages"] = rows
    visible["decisions"] = [
        {
            "id": record["token"],
            **{k: record[k] for k in ("gate", "decision", "note", "criteria", "commit", "at", "subjects") if k in record},
        }
        for record in state["decisions"]
    ]
    lock = Pilot(root).lock() if needs_lesson_review(state) else None
    visible["canDistillLessons"] = can_distill_lessons(state, lock)
    visible["hasExperimentLedger"] = bool(state.get("ledgerSha"))
    visible["hasVariantComparison"] = latest_optional(state, "candidate_verification") is not None
    rep = latest_optional(state, "replication")
    plan = latest_optional(state, "plan")
    observed = bool(rep and rep.get("summarySha") and rep.get("sha256") and plan and state.get("criteria"))
    request = load(safe_file(root, "origin/request.json")) if observed else {}
    target = request.get("executionTarget")
    visible["canForkBaseline"] = (observed and (target is None or bool(target.get("source_root")))
        and rep["parents"].get("plan") == plan["id"] and not has_pending_replan(
            state, {"stage": rep["id"], "sha256": rep["sha256"]}, plan["id"]))
    if state.get("baselineFamilyKey"):
        visible["baselineFamilyKey"] = state["baselineFamilyKey"]
        visible["forkedFrom"] = state["forkedFrom"]
    elif visible["canForkBaseline"] and (baseline := latest_optional(state, "baseline")):
        visible["baselineFamilyKey"] = admission.baseline_family_key(request["runId"], baseline, rep)
    return visible


def artifact(root, state, req):
    name = req["name"]
    if req["stageId"] == "__run__" and name == "experiments.tsv":
        return {"text": read_ledger_bytes(state, max_bytes=4 * 1024 * 1024).decode("utf-8")}
    if req["stageId"] == "__run__" and name == "variant-comparison.md":
        return {"text": compare_family(root, [], single=True)["text"]}
    row = stage_by_id(state, req["stageId"])
    allowed = next(r for r in shown(root, state)["stages"] if r["id"] == row["id"])[
        "artifacts"
    ]
    require(name in allowed, "artifact is unavailable or not jointly released")
    if row.get("fcfsSha") and name == "fcfs-comparison.json":
        content = safe_file(root / "comparisons", row["id"] + ".json").read_bytes()
        require(digest(content) == row["fcfsSha"], "FCFS report changed")
        return {"text": content.decode()}
    if row.get("summarySha") and name == "baseline-comparison.md":
        content = safe_file(root / "comparisons", row["id"] + ".md").read_bytes()
        require(digest(content) == row["summarySha"], "comparison changed")
        return {"text": content.decode()}
    if row.get("deliverySummarySha") and name == "delivery-summary.md":
        content = safe_file(root / "comparisons", row["id"] + "-delivery.md").read_bytes()
        require(digest(content) == row["deliverySummarySha"], "delivery summary changed")
        return {"text": content.decode()}
    folder = package(root, row)
    manifest = safe_file(folder, "receipt.json").read_bytes()
    require(digest(manifest) == row["sha256"], "frozen receipt changed")
    path = safe_file(folder / "files", name)
    require(
        path.stat().st_size <= 4 * 1024 * 1024, "artifact is too large for text preview"
    )
    data = path.read_bytes()
    require(
        digest(data) == json.loads(manifest)["files"][name], "artifact digest differs"
    )
    return {"text": data.decode("utf-8")}


def _can_recover_db(root, dbpath, journal):
    return (os.access(root, os.W_OK | os.X_OK) and os.access(dbpath, os.R_OK | os.W_OK)
            and (journal is None or os.access(journal, os.R_OK | os.W_OK)))


def _is_hot_rollback_error(exc, root):
    code = getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", None)
    if code is not None:
        return getattr(exc, "sqlite_errorcode", None) == code
    if str(exc).lower() != "attempt to write a readonly database":
        return False
    try:
        journal = safe_file(root, "workflow.sqlite-journal")
        with journal.open("rb") as file:
            return (file.read(8) == b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"
                    and _can_recover_db(root, root / "workflow.sqlite", journal))
    except (OSError, ValueError):
        return False


def operate(root, action, req):
    root = Path(root)
    require(not root.is_symlink(), "run folder cannot be a symlink")
    root = root.resolve()
    if action == "fork":
        return fork_run(root, req)
    if action == "create":
        req = normalize_create_request(req)
        root.mkdir(parents=True, exist_ok=True)
    require(root.is_dir() and not root.is_symlink(), "run folder does not exist")
    dbpath = root / "workflow.sqlite"
    initialized_db = validate_workflow_database(root)
    if action == "inspect-baseline":
        return inspect_baseline(root)
    if action == "compare-family":
        return compare_family(root, req["roots"], expected_workspace_id=req.get("expectedWorkspaceId"))
    if action == "artifact" and req["stageId"] == "__run__" and req["name"] == "variant-comparison.md":
        return artifact(root, None, req)
    allow_uninitialized = action == "status" and req.get("allowUninitialized") is True
    if not initialized_db and allow_uninitialized:
        return {"uninitialized": True}
    if action != "create":
        require(initialized_db, "no AI Infra run at selected location")
    if action == "recover-status":
        journal = root / "workflow.sqlite-journal"
        require(_can_recover_db(root, dbpath, journal if os.path.lexists(journal) else None),
                "workflow rollback recovery requires a writable directory, database and journal")
    readonly = action in ("status", "artifact", "context", "context-material", "isolated-chat")
    uri = dbpath.resolve().as_uri() + "?mode=ro" if readonly else str(dbpath)
    with closing(sqlite3.connect(uri, timeout=15, uri=readonly)) as db, db:
        if not readonly:
            db.execute("BEGIN IMMEDIATE")
        if action == "create":
            db.execute(WORKFLOW_TABLE)
        if allow_uninitialized or action == "recover-status":
            try:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow'").fetchone()
                row = db.execute("SELECT body FROM workflow WHERE id=1").fetchone() if table else None
            except sqlite3.OperationalError as exc:
                if allow_uninitialized and _is_hot_rollback_error(exc, root):
                    return {"needsRollback": True}
                raise
            return shown(root, json.loads(row[0])) if row else {"uninitialized": True}
        record = db.execute("SELECT body FROM workflow WHERE id=1").fetchone()
        state = json.loads(record[0]) if record else None
        if action == "create":
            require(not os.path.lexists(root / "origin/fork-checkpoint.json"), "run folder belongs to a baseline fork")
            if state:
                require(
                    load(root / "origin/request.json") == req,
                    "Run already exists with a different request",
                )
                return shown(root, state)
            state = create(root, req)
        else:
            require(state, "run was not initialized")
            if action == "status":
                return shown(root, state)
            if action == "artifact":
                return artifact(root, state, req)
            if action == "isolated-chat":
                return isolated_chat(root, state, stage_by_id(state, req["stageId"]), req.get("cursor"))
            if action in ("context", "context-material"):
                return stage_context(root, state, stage_by_id(state, req["stageId"]), req,
                                     material=action == "context-material")
            before = encoded(state)
            if action == "decide":
                decide(root, state, req)
            elif action == "meta-review":
                start_meta_review(state, Pilot(root).lock(), root=root)
            elif action == "pause":
                pause(state)
            elif action == "resume":
                resume(state)
            else:
                try:
                    advance(root, state, action == "collect")
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    RuntimeError,
                    TypeError,
                    AssertionError,
                    StopIteration,
                    subprocess.SubprocessError,
                ) as exc:
                    state.update(
                        status="blocked",
                        error=str(exc) or "Missing required upstream receipt",
                    )
            if encoded(state) == before:
                return shown(root, state)
        state["updatedAt"] = now()
        db.execute(
            "INSERT OR REPLACE INTO workflow(id,body) VALUES (1,?)",
            (json.dumps(state, ensure_ascii=False),),
        )
        return shown(root, state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument(
        "action",
        choices=("create", "status", "advance", "collect", "pause", "resume", "decide", "artifact",
                 "context", "context-material", "isolated-chat", "meta-review", "fork", "compare-family",
                 "inspect-baseline", "recover-status"),
    )
    args = parser.parse_args()
    try:
        response = operate(args.root, args.action, json.load(sys.stdin))
    except (
        ValueError,
        KeyError,
        OSError,
        TypeError,
        RuntimeError,
        sqlite3.Error,
        StopIteration,
        subprocess.SubprocessError,
    ) as exc:
        print(
            json.dumps(
                {"error": str(exc) or "Invalid workflow request"}, ensure_ascii=False
            )
        )
        sys.exit(1)
    print(json.dumps(response, ensure_ascii=False))
