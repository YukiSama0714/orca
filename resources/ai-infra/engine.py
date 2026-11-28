"""One desktop workflow operation. Native Tasks, Dispatches and immutable receipts own the evidence."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
import subprocess
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import uuid

BUNDLE = Path(__file__).resolve().parent
sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE / "tooling")]
from pilot import Pilot, ROLES, encoded, has_capability, load, require
from native_driver import MODELS, activity_ms, model_route
from materials import digest, immutable, install_inputs, physical_subdir
from admission import MEASUREMENT_KINDS, safe_file
from development import BUSINESS_REVIEWS, META_REVIEW_PARENTS, git, commit, checkout
from stage_context import chat_visibility, isolated_chat, stage_context


def now():
    return datetime.now(timezone.utc).isoformat()


def latest(state, role):
    row = latest_optional(state, role)
    if row is None:
        raise StopIteration
    return row


def latest_optional(state, role):
    return next((s for s in reversed(state["stages"])
                 if s["role"] == role and s["status"] == "sealed"), None)


def stage_by_id(state, ident):
    return next(s for s in state["stages"] if s["id"] == ident)


def enqueue(state, role, parents=None, *, follow=None, repair=None, route=None):
    seq = len(state["stages"]) + 1
    provider, model = model_route(state, route or ROLES[role][0])
    if original := follow or repair:
        stage = stage_by_id(state, original)
        provider, model = stage.get("provider", provider), stage["model"]
    row = {
        "id": f"s{seq:03d}-{role}",
        "role": role,
        "model": model,
        "provider": provider,
        "status": "ready",
        "parents": parents or {},
        "artifacts": [],
    }
    if follow:
        row["follow"] = follow
    if repair:
        row["repair"] = repair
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


def start_research(root, state):
    moving(state, "research")
    if state["template"] == "vllm" and has_capability(Pilot(root).lock(), "parallel_research"):
        enqueue(state, "research_codebase")
        enqueue(state, "research_external")
    else:
        enqueue(state, "research")


def can_distill_lessons(root, state):
    return (
        state["status"] in ("completed", "archived", "stopped")
        and not any(row["role"] == "meta_review" and row["status"] in ("ready", "running", "sealed")
                    for row in state["stages"])
        and has_capability(Pilot(root).lock(), "meta_review")
    )


def start_meta_review(root, state):
    require(can_distill_lessons(root, state), "this Run is not eligible to distill lessons")
    state["terminalState"] = {key: state[key] for key in ("status", "phase")}
    roles = META_REVIEW_PARENTS
    if not has_capability(Pilot(root).lock(), "direct_scout_metrics"):
        roles = tuple(role for role in roles if role not in ("research_codebase", "research_external"))
    links = {role: row["id"] for role in roles if (row := latest_optional(state, role))
             and (role != "candidate_verification" or row.get("deliverySummarySha"))}
    moving(state, "meta_review")
    enqueue(state, "meta_review", links)


def lessons_path(root, state):
    return root.parent / "workspace-lessons" / (digest(state["workspaceId"].encode())[:16] + ".json")


def record_lessons(root, state, handoff):
    path = lessons_path(root, state)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    run_id = load(root / "origin/request.json")["runId"]
    entry = {"runId": run_id, "lessons": handoff["lessons"], "summary": handoff["summary"]}
    # The lock spans Run databases so concurrent reviews preserve both entries.
    with closing(sqlite3.connect(path.parent / "writes.sqlite", timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        entries = load(path) if path.is_file() else []
        if any(row == entry for row in entries):
            return
        entries = [row for row in entries if row["runId"] != run_id]
        draft = NamedTemporaryFile(dir=path.parent, delete=False)
        tmp = Path(draft.name)
        try:
            with draft:
                draft.write(encoded([entry, *entries[:9]]))
                draft.flush()
                os.fsync(draft.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def prior_lessons(root, p, state, row):
    snapshot = p.control / "facts-recall" / (row["id"] + ".md")
    if not snapshot.is_file():
        path = lessons_path(root, state)
        content = bytearray()
        for entry in load(path) if path.is_file() else []:
            for lesson in entry["lessons"]:
                line = ("- " + " ".join(lesson.split()) + "\n").encode()
                if len(content) + len(line) <= 16 * 1024:
                    content.extend(line)
        immutable(snapshot, bytes(content))
    return snapshot.read_bytes()


def package(root, row):
    return root / "control/store/stages" / row["id"]


def sealed_receipt(root, row):
    raw = safe_file(package(root, row), "receipt.json").read_bytes()
    require(digest(raw) == row["sha256"], "sealed receipt changed")
    return json.loads(raw)


def sealed_file(root, row, receipt, name):
    raw = safe_file(package(root, row) / "files", name).read_bytes()
    require(digest(raw) == receipt["files"][name], "sealed artifact changed: " + name)
    return raw


def blind_slots(root, state, pair):
    raw = safe_file(root / "pairs", pair + ".json").read_bytes()
    require(digest(raw) == state["publishedPairs"][pair], "sealed draft pair changed")
    return {slot: stage_by_id(state, stage)
            for slot, stage in json.loads(raw)["blindSlots"].items()}


def facts_for(request, *, confirmed_at_creation=False):
    facts = {}
    if confirmed_at_creation:
        text = request.get("facts") or "No additional user-supplied facts."
        facts["BRIEF.md"] = text.encode()
    if request["template"] == "fcfs":
        profile = BUNDLE / "experiments/fcfs"
        manifest = load(profile / "provenance.json")
        target = request.get("executionTarget")
        source = target["source_root"] if target else request["workspace"]
        require(source, "FCFS requires the pinned vLLM source directory")
        manifest.update(
            local_source_root=source,
            local_python=target["python"] if target else sys.executable,
        )
        facts["provenance.json"] = encoded(manifest)
        facts["FCFS-CONTRACT.md"] = (profile / "contract.md").read_bytes()
        for name, file in manifest["files"].items():
            raw = (profile / "source" / name).read_bytes()
            require(digest(raw) == file["sha256"], "bundled source fixture changed")
            facts["source/" + name] = raw
        if confirmed_at_creation:
            facts["BRIEF.md"] += (
                "\nFCFS benchmark source commit "
                + manifest["commit"]
                + "; GPU budget is zero."
            ).encode()
    return facts


def create(root, req):
    for name in ("id", "workspaceId", "goal", "workspace", "terminal", "runId"):
        require(isinstance(req.get(name), str) and req[name].strip(), "missing " + name)
    require(req.get("template", "vllm") in ("vllm", "fcfs"), "unknown template")
    require(
        req.get("designRoute", "single") in ("single", "dual", "strict"),
        "unknown design route",
    )
    require(
        req.get("opusProvider", "claude") in ("claude", "antigravity"),
        "unsupported Opus provider",
    )
    req = {
        **req,
        "opusProvider": req.get("opusProvider", "claude"),
        "template": req.get("template", "vllm"),
        "designRoute": req.get("designRoute", "single"),
    }
    model_route(req, "opus")
    origin = root / "origin"
    immutable(origin / "request.json", encoded(req))
    immutable(origin / "goal.md", req["goal"].encode())
    p = Pilot(root)
    prior_lock = p.control / "input-lock.json"
    previous = load(prior_lock)["meta"] if prior_lock.is_file() else None
    converse = (
        previous.get("factsConversation", False) if previous is not None
        else not (origin / "facts/BRIEF.md").is_file()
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
        start_research(root, state)
    return state


def author_parents(state, kind):
    if kind == "plan":
        metrics = latest(state, "metrics")
        return {**metrics["parents"], "metrics": metrics["id"]}
    links = parents(
        state, baseline="baseline", replication="replication", metrics="metrics"
    )
    if analysis := latest_optional(state, "baseline_analysis"):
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
        enqueue(state, kind, author_parents(state, kind))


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


def start_candidate_verification(state, candidate):
    enqueue(
        state,
        "candidate_verification",
        {
            **parents(
                state,
                baseline="baseline",
                plan="plan",
                approval="review",
                design="design",
                design_approval="design_review",
            ),
            "candidate": candidate,
        },
    )


def revise(state, kind, review, **feedback):
    lookup = {
        "plan": ("previous_plan", "previous_review"),
        "design": ("previous_design", "previous_design_review"),
        "implementation": ("previous_candidate", "previous_code_review"),
    }
    author = latest(state, kind)
    oldkey, reviewkey = lookup[kind]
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


def offer_criteria_amendment(root, state, index, *sources):
    lock = Pilot(root).lock()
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


def open_review_budget(root, state, author_kind, review, triage=None):
    choices = ["revise", "revise_design", "stop"] if author_kind == "implementation" else ["revise", "stop"]
    gate(state, "review_budget", choices)
    offer_criteria_amendment(root, state, -1, triage, review)


def return_review(root, state, author_kind, review, **feedback):
    role = review["role"]
    previous_id = review["parents"].get("previous_" + role)
    previous = stage_by_id(state, previous_id) if previous_id else None
    if not previous or load(package(root, previous) / "receipt.json")["decision"]["verdict"] != "changes_requested":
        revise(state, author_kind, review, **feedback)
        return
    state["returnTo"] = {"authorKind": author_kind, "reviewId": review["id"]}
    if not has_capability(Pilot(root).lock(), "deadlock_triage"):
        open_review_budget(root, state, author_kind, review)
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


def revise_design(state, review, **feedback):
    design = latest(state, "design")
    candidate = review["parents"]["candidate"]
    moving(state, "design")
    enqueue(
        state,
        "design",
        {
            **author_parents(state, "design"),
            **parents(state, previous_design_review="design_review"),
            "previous_design": design["id"],
            "previous_candidate": candidate,
            "previous_code_review": review["id"],
            **verification_feedback(state, review),
            **feedback,
        },
        follow=design["id"],
    )


def open_g2(root, state):
    analyzes = has_capability(Pilot(root).lock(), "baseline_analysis")
    choices = ["develop", "replan_baseline", "supplement", "stop"] if analyzes else ["develop", "supplement", "stop"]
    gate(state, "G2", choices)
    analysis = latest_optional(state, "baseline_analysis") if analyzes else None
    if analysis:
        hand = json.loads(sealed_file(root, analysis, sealed_receipt(root, analysis), "handoff.json"))
        state["gate"].update(summary=hand["summary"], recommendation=hand["recommendation"],
                             analysisStageId=analysis["id"])
    offer_criteria_amendment(root, state, -2, analysis, latest_optional(state, "review"))


def open_g3(root, state, review, verdict):
    choices = ["revise", "revise_design", "archive"]
    if verdict == "passed":
        choices.insert(0, "deliver")
    gate(state, "G3", choices)
    offer_criteria_amendment(root, state, -1, review)


def clean_delivery(root, state, review, verified):
    if not has_capability(Pilot(root).lock(), "direct_g3_on_clean_pass"):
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
    lines = ["# Candidate delivery", "", f"Candidate commit: `{candidate}`", "", summary, ""]
    for result in criteria:
        lines.extend([
            f'- **{result["id"]}** ({result["status"]}): {result["observation"]}',
            f'  Evidence ID: `{result["evidence_id"]}`',
        ])
    content = ("\n".join(lines) + "\n").encode()
    immutable(root / "comparisons" / (verified["id"] + "-delivery.md"), content)
    verified["deliverySummarySha"] = digest(content)
    if "delivery-summary.md" not in verified["artifacts"]:
        verified["artifacts"].append("delivery-summary.md")
    open_g3(root, state, review, verified_hand["verdict"])
    state["gate"].update(summary=summary, analysisStageId=verified["id"])
    return True


def finish_phase(root, state, rows):
    kind = rows[-1]["role"]
    row = rows[-1]

    def receipt(s):
        return load(package(root, s) / "receipt.json")

    if row.get("pair"):
        drafts = [
            r
            for r in state["stages"]
            if r.get("pair") == row["pair"] and r["status"] == "sealed"
        ]
        require(
            len(drafts) == 2 and all(r["status"] == "sealed" for r in drafts),
            "both drafts must be sealed",
        )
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
        arbitrate = has_capability(Pilot(root).lock(), "design_arbiter")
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
        links = author_parents(state, target)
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
        enqueue(state, target, {**author_parents(state, target),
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
        if has_capability(Pilot(root).lock(), "direct_scout_metrics"):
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
        previous = "previous_" + review_type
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
            return_review(root, state, author_kind, row)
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
            base = receipt(latest(state, "baseline")).get("remote_execution")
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
            from comparison import compare

            if state["template"] == "fcfs":
                sys.path.insert(0, str(BUNDLE / "experiments/fcfs"))
                from reconcile import reconcile
                from check_raw import verify

                store = root / "control/store"
                report = reconcile(store, latest(state, "baseline")["id"], row["id"])
                report["raw_checks"] = [
                    verify(store, root / "origin/facts", s["id"])
                    for s in (latest(state, "baseline"), row)
                ]
                content = encoded(report)
                immutable(root / "comparisons" / (row["id"] + ".json"), content)
                row["fcfsSha"] = digest(content)
                if "fcfs-comparison.json" not in row["artifacts"]:
                    row["artifacts"].append("fcfs-comparison.json")
                summary = (
                    f"# FCFS baseline and independent replication\n\n{report['pairs_per_run']} measured pairs per run. "
                    f"{report['benefiting_large_positions']} large-queue positions met the template's benefit screen. "
                    f"Small-queue guards met: {report['all_small_guards_met']}. "
                    f"Maximum relative difference: {report['worst_large_relative_difference']:.2%}.\n\n"
                    "Compare the frozen user criteria before the investment decision. Full data: fcfs-comparison.json.\n"
                ).encode()
            else:
                summary = compare(Pilot(root), latest(state, "baseline"), row)
            immutable(root / "comparisons" / (row["id"] + ".md"), summary)
            row["summarySha"] = digest(summary)
            if "baseline-comparison.md" not in row["artifacts"]:
                row["artifacts"].append("baseline-comparison.md")
            if has_capability(Pilot(root).lock(), "baseline_analysis"):
                moving(state, "baseline_analysis")
                enqueue(state, "baseline_analysis", parents(
                    state, plan="plan", baseline="baseline", replication="replication", metrics="metrics"
                ))
                return
        open_g2(root, state)
    elif kind == "baseline_analysis":
        open_g2(root, state)
    elif kind == "implementation":
        moving(state, "candidate_checks")
        start_code_review(state, row)
        if not Pilot(root).lock().get("execution_target_sha256"):
            start_candidate_verification(state, row["id"])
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
            return_review(root, state, "implementation", review, **verification_feedback(state, review))
        elif not verified:
            start_candidate_verification(state, candidate)
        elif not clean_delivery(root, state, review, verified):
            moving(state, "assessment")
            enqueue(
                state,
                "assessment",
                {"candidate": candidate, "code_review": review["id"], "verification": verified["id"]},
            )
    elif kind == "deadlock_triage":
        author_kind, review_id = return_target(state)
        hand = json.loads(artifact(root, state, {"stageId": row["id"], "name": "handoff.json"})["text"])
        open_review_budget(root, state, author_kind, stage_by_id(state, review_id), row)
        state["gate"].update(summary=hand["summary"], recommendation=hand["recommended_action"], triageStageId=row["id"])
    elif kind == "assessment":
        review = stage_by_id(state, row["parents"]["code_review"])
        verified = stage_by_id(state, row["parents"]["verification"])
        hand = load(package(root, verified) / "files/handoff.json")
        open_g3(root, state, review, hand["verdict"])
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
        pinned = (
            load(root / "origin/facts/provenance.json")["commit"]
            if state["template"] == "fcfs"
            else None
        )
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
            start_research(root, state)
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
        links = {**author_parents(state, "plan"), **parents(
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
        open_g2(root, state)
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
                revise_design(state, review, **feedback)
            else:
                if kind == "implementation":
                    feedback.update(verification_feedback(state, review))
                revise(state, kind, review, **feedback)
    elif g["id"] == "G3":
        review = latest(state, "code_review")
        assessment = candidate_receipt(state, "assessment", review["parents"]["candidate"])
        feedback = {"assessment": assessment["id"]} if assessment else {}
        if choice in ("revise_design", "amend_criteria"):
            revise_design(state, review, **feedback)
        elif choice == "revise":
            revise(state, "implementation", review, **verification_feedback(state, review), **feedback)
    immutable(receipt_path, encoded(d))


def neutral_source_packet(root, state):
    source = state["source"]
    repo, revision = Path(source["repository"]), source["commit"]
    tree = {}
    for entry in git(repo, "ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            tree[name.decode("utf-8", errors="surrogateescape")] = meta.split()[0]
    listing = bytearray()
    truncation = b"[source tree truncated]\n"
    for index, name in enumerate(sorted(tree)):
        line = name.replace("\n", "\\n").replace("\r", "\\r").encode("utf-8", errors="backslashreplace") + b"\n"
        if index >= 1999 or len(listing) + len(line) + len(truncation) > 256 * 1024:
            listing.extend(truncation)
            break
        listing.extend(line)
    candidates = set()
    research = "research" if latest_optional(state, "research") else "metrics"
    for role in (research, "research_codebase", "plan", "baseline", "replication"):
        if row := latest_optional(state, role):
            report = sealed_file(root, row, sealed_receipt(root, row), "report.md").decode("utf-8")
            for quoted, token in re.findall(r"[`<]([^`<>\n]+)[`>]|([\w./+@%~:#\\-]+)", report):
                path = (quoted or token.rstrip(".")).removeprefix("./")
                if path not in tree:
                    path = re.sub(r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$", "", path)
                if path in tree:
                    candidates.add(path)
    sources, omitted, byte_count = {}, [], 0
    for name in sorted(candidates):
        object_name = revision + ":" + name
        if (len(sources) >= 20 or tree[name] not in (b"100644", b"100755")
                or re.search(r'[\\:*?"<>|\x00-\x1f\udc80-\udcff]', name)
                or any(n.casefold() == name.casefold() for n in sources)):
            omitted.append(name)
            continue
        size = int(git(repo, "cat-file", "-s", object_name))
        if size > 64 * 1024 or byte_count + size > 512 * 1024:
            omitted.append(name)
            continue
        raw = git(repo, "show", object_name)
        if b"\x00" in raw:
            omitted.append(name)
            continue
        sources[name] = raw
        byte_count += size
    return {"neutral/source-tree.txt": bytes(listing),
            "neutral/source-manifest.json": encoded({"commit": revision, "files": list(sources), "omitted": omitted}),
            **{"neutral/source/" + name: raw for name, raw in sources.items()}}


def prepare_task(root, p, state, row):
    role = row["role"]
    inputs = {}
    fix = ""
    blind_proposals = None
    lock = p.lock()
    design_smoke = role in ("design", "design_review") and has_capability(lock, "design_smoke")
    # Only signed user decisions reach both independent authors, without prior authors' recommendations.
    if state.get("criteria"):
        inputs["criteria.json"] = encoded(state["criteria"])
    decisions = [record for record in state["decisions"] if role == "meta_review" or record["gate"] != "facts"]
    if role == "meta_review":
        for record in decisions:
            require(load(root / "decisions" / (record["token"] + ".json")) == record,
                    "signed decision differs from its recorded receipt")
    if decisions:
        inputs["decisions.json"] = encoded(
            [
                {
                    k: v
                    for k, v in record.items()
                    if k not in ("subjects", "token", "requestSha")
                    and (k != "repository" or not row.get("pair") and role != "design_arbiter")
                }
                for record in decisions
            ]
        )
    if role == "facts":
        if lessons := prior_lessons(root, p, state, row):
            inputs["prior-lessons.md"] = lessons
        initial = load(root / "origin/request.json").get("facts")
        if initial:
            inputs["user-notes.md"] = initial.encode()
    if row.get("replyToken"):
        token = row["replyToken"]
        decision = next(r for r in state["decisions"] if r["token"] == token)
        require(load(root / "decisions" / (token + ".json")) == decision,
                "the user's reply differs from its decision record")
        inputs["user-reply.md"] = decision["note"].encode()
    if row.get("pair"):
        if state["phase"] == "design":
            for role_name in ("baseline", "replication"):
                upstream = latest(state, role_name)
                inputs[f"neutral/{role_name}-results.json"] = sealed_file(
                    root, upstream, sealed_receipt(root, upstream), "results.json"
                )
            if state.get("source"):
                inputs.update(neutral_source_packet(root, state))
        identity = {
            k: digest(v)
            for k, v in {**p.initial_inputs(lock, role), **inputs}.items()
            if k != "role.md"
        }
        row["packetSha"] = digest(encoded(identity))
    if role == "design_arbiter":
        pair = row["arbiterPair"]
        blind_proposals = {"pair": pair, "target_phase": row["pairTarget"]}
        for slot, draft in blind_slots(root, state, pair).items():
            receipt = sealed_receipt(root, draft)
            report = sealed_file(root, draft, receipt, "report.md")
            inputs[f"{slot}/report.md"] = report
            blind_proposals[slot + "_sha256"] = digest(report)
            for item in receipt["evidence"].values():
                name = item["path"]
                if name in ("handoff.json", "evidence.json", "report.md"):
                    continue
                raw = sealed_file(root, draft, receipt, name)
                require(digest(raw) == item["sha256"], "draft evidence changed")
                inputs[f"{slot}/{name}"] = raw
    if role in ("plan", "design") and "arbiter" in row["parents"]:
        arbiter = stage_by_id(state, row["parents"]["arbiter"])
        inputs["arbiter-unblinding.json"] = encoded({
            slot: draft["id"] for slot, draft in blind_slots(root, state, arbiter["arbiterPair"]).items()
        })
    if role == "baseline_analysis":
        replication = stage_by_id(state, row["parents"]["replication"])
        for name, ext, sha in (("baseline-comparison.md", ".md", "summarySha"),
                               ("fcfs-comparison.json", ".json", "fcfsSha")):
            if ext == ".json" and state["template"] != "fcfs":
                continue
            raw = safe_file(root / "comparisons", replication["id"] + ext).read_bytes()
            require(digest(raw) == replication[sha], "baseline comparison changed")
            inputs[name] = raw
    if state["template"] == "fcfs" and role == "plan" and "previous_plan" not in row["parents"]:
        inputs["reuse/bench.py"] = (BUNDLE / "experiments/fcfs/bench.py").read_bytes()
    if design_smoke and not lock.get("execution_target_sha256"):
        source = state["source"]
        repo = physical_subdir(p.work, "checkouts") / row["id"]
        checkout(repo, Path(source["repository"]), source["commit"])
        inputs["checkout.json"] = encoded({"path": str(repo), "base": source["commit"]})
    if role in ("implementation", "code_review", "candidate_verification"):
        source = state["source"]
        if role == "implementation":
            repo = p.work / "candidate"
            previous = []
            if repo.exists() and not (row.get("follow") or row.get("repair") or p.spec_file(row["id"]).exists()):
                previous = [
                    load(package(root, prior) / "files/handoff.json")["candidate_sha"]
                    for prior in state["stages"]
                    if prior["role"] == "implementation" and prior["status"] == "sealed"
                ]
            checkout(repo, Path(source["repository"]), source["commit"], preserve_candidates=previous)
        else:
            candidate = stage_by_id(state, row["parents"]["candidate"])
            version = load(package(root, candidate) / "files/handoff.json")[
                "candidate_sha"
            ]
            repo = physical_subdir(p.work, "checkouts") / row["id"]
            checkout(repo, p.work / "candidate", version)
            require(
                git(repo, "rev-parse", "HEAD").decode().strip() == version,
                "review checkout differs from candidate",
            )
        inputs["checkout.json"] = encoded({"path": str(repo), "base": source["commit"]})
    if role in ("research", "research_codebase", "design", "plan"):
        workspace = state["source"]["repository"] if role == "design" else state["workspace"]
        fix = "Source project for authorized inspection: " + workspace
    if row.get("strict"):
        routing = {
            k: row[k]
            for k in (
                "id",
                "role",
                "model",
                "provider",
                "status",
                "pair",
                "follow",
                "repair",
            )
            if k in row
        }
        routing.update(row["strict"])
        immutable(
            p.control / "strict-routing" / (row["id"] + ".json"), encoded(routing)
        )
    return inputs, fix, blind_proposals


def stall_ms(key, default):
    try:
        seconds = int(os.environ.get("ORCA_AI_INFRA_" + key + "_STALL_SECONDS", default))
    except ValueError:
        seconds = default
    return max(seconds, 0) * 1000


def pending_wait(p, row, pending):
    wait = pending.get("wait")
    if wait and wait["kind"] == "provider_usage_limit":
        return wait
    clock = activity_ms(now())
    if (wait and wait["kind"] == "waiting_worker_receipt"
            and clock - wait["endedAt"] >= stall_ms("RECEIPT", 600)):
        return {**wait, "stalled": True}
    remote = row["role"] in MEASUREMENT_KINDS and p.lock().get("execution_target_sha256")
    limit = stall_ms("REMOTE", 3600) if remote else stall_ms("STAGE", 1500)
    activity = activity_ms(pending.get("lastActivityAt")) or activity_ms(row.get("dispatchedAt"))
    if activity and clock - activity >= limit:
        return {"kind": "stalled", "endedAt": activity, "stalled": True}
    return wait


def active_stages(state):
    return [row for row in state["stages"] if row["status"] in ("ready", "running")
            and (state["phase"] != "meta_review" or row["role"] == "meta_review")]


def advance(root, state, recover):
    if state["status"] == "blocked":
        require(recover, "use collect to retry a blocked dispatch")
        moving(state, state["phase"])
    if state["status"] != "running":
        return
    p = Pilot(root)
    active = active_stages(state)
    if not active:
        tail = state["stages"][-1]
        require(tail["status"] == "sealed", "no runnable stage")
        finish_phase(root, state, [tail])
        return
    # Commit one native launch receipt before another potentially slow launch.
    for row in sorted(active, key=lambda s: s["status"] != "ready"):
        if row["status"] == "ready":
            data, fix, blind_proposals = prepare_task(root, p, state, row)
            assigned_model = (row["provider"], row["model"])
            route = next(
                (name for name in MODELS if model_route(state, name) == assigned_model),
                ROLES[row["role"]][0],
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
            )
            row.update(status="running", dispatchId=launch["dispatchId"])
            row.setdefault("dispatchedAt", now())
            if launch.get("session"):
                row["session"] = launch["session"]
            return
        try:
            receipt = p.settle(row["id"])
        except (ValueError, KeyError, OSError, TypeError) as exc:
            if not (p.control / "rejected" / row["id"] / "decision.json").is_file():
                raise
            row["status"] = "rejected"
            rejection = load(p.control / "rejected" / row["id"] / "decision.json")
            formal = row["role"] in ("baseline", "replication") or (
                row["role"] == "candidate_verification"
                and p.lock().get("execution_target_sha256")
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
            if wait := pending_wait(p, row, receipt):
                row["wait"] = wait
            else:
                row.pop("wait", None)
            continue
        row.pop("wait", None)
        canonical = load(package(root, row) / "receipt.json")
        row.update(
            status="sealed",
            artifacts=sorted(canonical["files"]),
            sha256=receipt["sha256"],
            session=canonical["done"]["session"],
            provider=canonical["done"].get("provider", row["provider"]),
            **({"resolvedModel": canonical["done"]["resolvedModel"]} if "resolvedModel" in canonical["done"] else {}),
        )
    if not active_stages(state):
        finish_phase(root, state, [row for row in active if row["status"] == "sealed"])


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
                "status",
                "session",
                "dispatchId",
                "artifacts",
                "wait",
            )
            if k in row
        }
        visibility = chat_visibility(state, row)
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
    visible["canDistillLessons"] = can_distill_lessons(root, state)
    return visible


def artifact(root, state, req):
    row = stage_by_id(state, req["stageId"])
    name = req["name"]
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


def operate(root, action, req):
    if action == "create":
        root.mkdir(parents=True, exist_ok=True)
    require(root.is_dir() and not root.is_symlink(), "run folder does not exist")
    dbpath = root / "workflow.sqlite"
    if action != "create":
        require(dbpath.is_file(), "no AI Infra run at selected location")
    readonly = action in ("status", "artifact", "context", "context-material", "isolated-chat")
    uri = dbpath.resolve().as_uri() + "?mode=ro" if readonly else str(dbpath)
    with closing(sqlite3.connect(uri, timeout=15, uri=readonly)) as db, db:
        if action == "create":
            db.execute(
                "CREATE TABLE IF NOT EXISTS workflow (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)"
            )
        if not readonly:
            db.execute("BEGIN IMMEDIATE")
        record = db.execute("SELECT body FROM workflow WHERE id=1").fetchone()
        state = json.loads(record[0]) if record else None
        if action == "create":
            if state:
                normalized = {
                    "template": "vllm",
                    "designRoute": "single",
                    "opusProvider": "claude",
                    **req,
                }
                require(
                    load(root / "origin/request.json") == normalized,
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
                start_meta_review(root, state)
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
        choices=("create", "status", "advance", "collect", "decide", "artifact", "context", "context-material", "isolated-chat", "meta-review"),
    )
    args = parser.parse_args()
    try:
        response = operate(args.root.resolve(), args.action, json.load(sys.stdin))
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
