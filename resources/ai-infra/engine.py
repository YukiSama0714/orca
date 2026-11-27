"""One desktop workflow operation. Native Tasks, Dispatches and immutable receipts own the evidence."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import subprocess
from pathlib import Path
import re
import sqlite3
import sys
import uuid

BUNDLE = Path(__file__).resolve().parent
sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE / "tooling")]
from pilot import Pilot, ROLES, encoded, load, require
from native_driver import model_route
from materials import digest, immutable, install_inputs, physical_subdir
from admission import safe_file
from development import git, commit, checkout
from stage_context import chat_visibility, isolated_chat, stage_context


def now():
    return datetime.now(timezone.utc).isoformat()


def latest(state, role):
    return next(
        s
        for s in reversed(state["stages"])
        if s["role"] == role and s["status"] == "sealed"
    )


def stage_by_id(state, ident):
    return next(s for s in state["stages"] if s["id"] == ident)


def enqueue(state, role, parents=None, *, follow=None, repair=None):
    seq = len(state["stages"]) + 1
    provider, model = model_route(state, ROLES[role][0])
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
    for field in ("pair", "strict", "replyToken"):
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


def package(root, row):
    return root / "control/store/stages" / row["id"]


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
    enqueue(state, state["phase"])
    return state


def author_parents(state, kind):
    if kind == "plan":
        return parents(state, research="research", metrics="metrics")
    return parents(
        state, baseline="baseline", replication="replication", metrics="metrics"
    )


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


def code_checks(state, author):
    shared = parents(state, design="design")
    enqueue(
        state,
        "code_review",
        {
            **shared,
            **parents(state, approval="design_review"),
            "candidate": author["id"],
            **(
                {"previous_code_review": author["parents"]["previous_code_review"]}
                if "previous_code_review" in author["parents"]
                else {}
            ),
        },
        follow=author["parents"].get("previous_code_review"),
    )
    enqueue(
        state,
        "candidate_verification",
        {
            **shared,
            **parents(
                state,
                baseline="baseline",
                plan="plan",
                approval="review",
                design_approval="design_review",
            ),
            "candidate": author["id"],
        },
    )


def revise(state, kind, review):
    lookup = {
        "plan": ("previous_plan", "previous_review"),
        "design": ("previous_design", "previous_design_review"),
        "implementation": ("previous_candidate", "previous_code_review"),
    }
    author = latest(state, kind)
    oldkey, reviewkey = lookup[kind]
    links = {**author["parents"], oldkey: author["id"], reviewkey: review["id"]}
    moving(state, kind)
    enqueue(state, kind, links, follow=author["id"])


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
        immutable(root / "pairs" / (row["pair"] + ".json"), encoded(pair_receipt))
        state.setdefault("publishedPairs", {})[row["pair"]] = digest(
            encoded(pair_receipt)
        )
        enqueue(
            state,
            state["phase"],
            {
                **author_parents(state, state["phase"]),
                **{s["role"]: s["id"] for s in drafts},
            },
        )
    elif kind == "facts":
        gate(state, "facts", ["confirm", "clarify", "stop"])
        proposed = artifact(root, state, {"stageId": row["id"], "name": "report.md"})
        evidence = artifact(root, state, {"stageId": row["id"], "name": "handoff.json"})
        state["gate"]["draft"] = proposed["text"]
        questions = json.loads(evidence["text"]).get("questions")
        if questions:
            state["gate"]["questions"] = questions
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
            if "previous_" + kind in row["parents"]:
                state["returnTo"] = [author_kind, row["id"]]
                gate(state, "review_budget", ["revise", "stop"])
            else:
                revise(state, author_kind, row)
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
        gate(state, "G2", ["develop", "supplement", "stop"])
    elif kind == "implementation":
        moving(state, "candidate_checks")
        code_checks(state, row)
    elif kind in ("candidate_verification", "code_review"):
        review = latest(state, "code_review")
        verified = latest(state, "candidate_verification")
        require(
            verified["session"] != review["session"],
            "independent reviewer and verifier cannot share a session",
        )
        require(
            verified["parents"]["candidate"] == review["parents"]["candidate"],
            "candidate changed before review/verification join",
        )
        if receipt(review)["decision"]["verdict"] == "changes_requested":
            if "previous_code_review" in review["parents"]:
                state["returnTo"] = ["implementation", review["id"]]
                gate(state, "review_budget", ["revise", "stop"])
            else:
                revise(state, "implementation", review)
        else:
            moving(state, "assessment")
            enqueue(
                state,
                "assessment",
                parents(
                    state,
                    candidate="implementation",
                    code_review="code_review",
                    verification="candidate_verification",
                ),
            )
    elif kind == "assessment":
        verified = load(
            package(root, latest(state, "candidate_verification"))
            / "files/handoff.json"
        )
        choices = ["revise", "archive"]
        if verified["verdict"] == "passed":
            choices.insert(0, "deliver")
        gate(state, "G3", choices)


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
    if choice in ("supplement", "revise", "clarify") and g["id"] != "review_budget":
        require(isinstance(note, str) and note.strip(), "specify the requested changes")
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
    if g["id"] == "G1" and choice == "approve":
        require(
            isinstance(req.get("criteria"), str) and req["criteria"].strip(),
            "G1 needs the approved scope, criteria, guardrails and budget",
        )
        d["criteria"] = req["criteria"]
        state["criteria"] = [
            {"id": f"G1-{i:02d}", "statement": line}
            for i, line in enumerate(
                [text.strip() for text in req["criteria"].splitlines() if text.strip()],
                1,
            )
        ]
        if req.get("designRoute"):
            require(req["designRoute"] in ("single", "dual", "strict"), "invalid route")
        state["designRoute"] = req.get("designRoute", state["designRoute"])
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
    if choice in ("stop", "deliver", "archive"):
        state.update(
            status={"stop": "stopped", "deliver": "completed", "archive": "archived"}[
                choice
            ],
            phase=choice,
        )
    elif g["id"] == "facts":
        if choice == "confirm":
            moving(state, "research")
            enqueue(state, "research")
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
    elif choice == "supplement":
        moving(state, "supplement")
        enqueue(
            state,
            "supplement",
            parents(
                state, baseline="baseline", replication="replication", metrics="metrics"
            ),
        )
    elif g["id"] == "review_budget":
        if "technicalReturn" in state:
            failed = state.pop("technicalReturn")
            moving(state, failed["phase"])
            repair_delivery(state, stage_by_id(state, failed["stage"]))
        else:
            kind, review = state.pop("returnTo")
            revise(state, kind, stage_by_id(state, review))
    elif choice == "revise":
        author = latest(state, "implementation")
        moving(state, "implementation")
        previous = {
            **author["parents"],
            "previous_candidate": author["id"],
            "assessment": latest(state, "assessment")["id"],
            "previous_code_review": latest(state, "code_review")["id"],
        }
        enqueue(state, "implementation", previous, follow=author["id"])
    immutable(receipt_path, encoded(d))


def prepare_task(root, p, state, row):
    role = row["role"]
    inputs = {}
    fix = ""
    # Only signed user decisions reach both independent authors, without prior authors' recommendations.
    if state.get("criteria"):
        inputs["criteria.json"] = encoded(state["criteria"])
    decisions = [record for record in state["decisions"] if record["gate"] != "facts"]
    if decisions:
        inputs["decisions.json"] = encoded(
            [
                {
                    k: v
                    for k, v in record.items()
                    if k not in ("subjects", "token", "requestSha")
                }
                for record in decisions
            ]
        )
    if role == "facts":
        initial = load(root / "origin/request.json").get("facts")
        if initial:
            inputs["user-notes.md"] = initial.encode()
        if row.get("replyToken"):
            token = row["replyToken"]
            decision = next(r for r in state["decisions"] if r["token"] == token)
            require(load(root / "decisions" / (token + ".json")) == decision,
                    "the user's clarification differs from its decision record")
            inputs["user-reply.md"] = decision["note"].encode()
    if row.get("pair"):
        if state["phase"] == "design":
            for source in ("baseline", "replication"):
                upstream = latest(state, source)
                raw = safe_file(
                    package(root, upstream) / "files", "results.json"
                ).read_bytes()
                require(
                    digest(raw)
                    == load(package(root, upstream) / "receipt.json")["files"][
                        "results.json"
                    ],
                    "baseline bytes changed",
                )
                inputs["neutral/" + source + "-results.json"] = raw
        identity = {
            k: digest(v)
            for k, v in {**p.initial_inputs(p.lock(), role), **inputs}.items()
            if k != "role.md"
        }
        row["packetSha"] = digest(encoded(identity))
    if state["template"] == "fcfs" and role == "plan":
        inputs["reuse/bench.py"] = (BUNDLE / "experiments/fcfs/bench.py").read_bytes()
        fix += " Use the supplied FCFS template as a starting point; verify it against the approved contract and smoke it again."
    if role in ("implementation", "code_review", "candidate_verification"):
        source = state["source"]
        if role == "implementation":
            repo = p.work / "candidate"
            checkout(repo, Path(source["repository"]), source["commit"])
        else:
            candidate = latest(state, "implementation")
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
        fix += (
            " The dedicated Git checkout and approved base are in inputs/checkout.json."
        )
    if role in ("research", "design", "plan"):
        fix += (
            " Source project, for authorized source inspection: "
            + state["workspace"]
            + "."
        )
    if role in (
        "research",
        "metrics",
        "gemini_draft",
        "opus_draft",
        "design",
        "design_review",
        "assessment",
        "supplement",
    ):
        fix += " These stages produce text and frozen attachments, independently of any subsequent measurement."
    if row.get("pair"):
        fix += " This is a new independent first draft. Only use the neutral materials explicitly provided."
    if role == "candidate_verification" and p.lock().get("execution_target_sha256"):
        fix += " Run the approved experiment on the SSH candidate using the provided remote helper, attach the immutable remote result and receipt."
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
    return inputs, fix


def advance(root, state, recover):
    if state["status"] == "blocked":
        require(recover, "use collect to retry a blocked dispatch")
        moving(state, state["phase"])
    if state["status"] != "running":
        return
    p = Pilot(root)
    active = [s for s in state["stages"] if s["status"] in ("ready", "running")]
    if not active:
        tail = state["stages"][-1]
        require(tail["status"] == "sealed", "no runnable stage")
        finish_phase(root, state, [tail])
        return
    # Commit one native launch receipt before another potentially slow launch.
    for row in sorted(active, key=lambda s: s["status"] != "ready"):
        if row["status"] == "ready":
            data, fix = prepare_task(root, p, state, row)
            launch = p.start(
                row["id"],
                row["role"],
                row["parents"],
                follow=row.get("follow"),
                repair=row.get("repair"),
                fix=fix,
                supplied=data,
            )
            row.update(status="running", dispatchId=launch["dispatchId"])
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
            if receipt.get("wait"):
                row["wait"] = receipt["wait"]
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
    if not any(s["status"] in ("ready", "running") for s in state["stages"]):
        finish_phase(root, state, [row for row in active if row["status"] == "sealed"])


def shown(state):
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
    return visible


def artifact(root, state, req):
    row = stage_by_id(state, req["stageId"])
    name = req["name"]
    allowed = next(r for r in shown(state)["stages"] if r["id"] == row["id"])[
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
                return shown(state)
            state = create(root, req)
        else:
            require(state, "run was not initialized")
            if action == "status":
                return shown(state)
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
                return shown(state)
        state["updatedAt"] = now()
        db.execute(
            "INSERT OR REPLACE INTO workflow(id,body) VALUES (1,?)",
            (json.dumps(state, ensure_ascii=False),),
        )
        return shown(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument(
        "action",
        choices=("create", "status", "advance", "collect", "decide", "artifact", "context", "context-material", "isolated-chat"),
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
