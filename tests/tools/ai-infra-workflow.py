from pathlib import Path
from contextlib import closing
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).resolve().parents[2] / "resources/ai-infra"
sys.path.insert(0, str(BUNDLE))
import engine
import admission
import development
import plan_head
import remote_experiment
import stage_catalog
import strict_pair
from native_driver import NativeDriver, model_route, save
from pilot import Pilot, has_capability
from materials import digest, tree_files

VERIFY_SMOKE = (
    "import json, os, sys\nfrom pathlib import Path\n"
    "args=dict(zip(sys.argv[1::2],sys.argv[2::2]))\n"
    "assert (Path(os.environ['ORCA_SOURCE_ROOT'])/'item.py').read_text()=='base'\n"
    "assert args['--mode']=='smoke'\n"
    "with Path(args['--out']).open('x') as out:\n"
    "    json.dump(dict(mode='smoke', status='complete', "
    "identity={key:args['--'+key] for key in ('run','task','dispatch')}), out)\n"
)


class StageCatalogInvariants(unittest.TestCase):
    def test_evidence_contract_and_cli_work_with_only_the_standalone_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            job = Path(temporary)
            shutil.copyfile(BUNDLE / "tooling/evidence.py", job / "evidence.py")
            subprocess.run(
                [sys.executable, "-I", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
import evidence
assert evidence.required_ids("implementation") == ["candidate-patch"]
assert evidence.required_ids("candidate_verification") == ["verification-log"]
assert "pilot" not in sys.modules and "stage_catalog" not in sys.modules
""", str(job)],
                cwd=job, check=True, timeout=15,
            )
            out = job / "out"
            out.mkdir()
            (out / "candidate.patch").write_bytes(b"patch")
            result = subprocess.run(
                [sys.executable, "-I", "-B", "evidence.py", "create", "--work", "out",
                 "--item", "candidate-patch=candidate.patch"],
                cwd=job, check=True, capture_output=True, text=True, timeout=15,
            )
            self.assertIn("evidence:candidate-patch", result.stdout)
            self.assertEqual(json.loads((out / "evidence.json").read_bytes()), {
                "version": 1,
                "items": [{
                    "id": "candidate-patch", "path": "candidate.patch",
                    "sha256": "a4895eb44afc336fecbba6e520cd67e178dace0276655d102fceffa8e5f70570",
                }],
            })

    def test_tooling_imports_without_control_and_freeze_requires_a_validator(self):
        with tempfile.TemporaryDirectory() as temporary:
            subprocess.run(
                [sys.executable, "-I", "-B", "-c", """
from pathlib import Path
import sys
tooling = Path(sys.argv[1])
sys.path.insert(0, str(tooling))
import admission
import stage_catalog
control = tooling.parent / "control"
assert str(control) not in sys.path
assert not any(Path(module.__file__).resolve().is_relative_to(control)
               for module in tuple(sys.modules.values()) if getattr(module, "__file__", None))
try:
    admission.freeze(Path("store"), {"kind": "implementation"}, Path("out"), {})
except ValueError as error:
    assert str(error) == "missing stage validator for implementation"
else:
    raise AssertionError("development freeze accepted a missing validator")
""", str(BUNDLE / "tooling")],
                cwd=temporary, check=True, timeout=15,
            )

    def test_model_routes_match_the_bundle(self):
        routes = json.loads((BUNDLE / "model-routes.json").read_bytes())
        self.assertEqual(set(routes), {"gemini", "opus", "sol", "astra"})
        self.assertEqual(stage_catalog.MODELS, {
            name: (route["provider"], route["model"]) for name, route in routes.items()
        })


class Recorder:
    def __init__(self):
        self.dispatched = {}
        self.completed = {}

    def dispatch(self, stage, route, prompt, dependencies, follow):
        if stage not in self.dispatched:
            self.dispatched[stage] = {
                "taskId": "task_" + stage,
                "dispatchId": "dispatch_" + stage,
                "session": self.dispatched[follow]["session"]
                if follow
                else "session_" + stage,
                "follow": follow,
            }
        return self.dispatched[stage]

    def status(self, stage):
        return self.completed.get(stage, {"state": "pending"})

    def finish(self, p, row, decline=(), *, draft=None, questions=None,
               verification="passed", triage_action="revise", fields=None, attachment=None):
        stage = row["id"]
        event = self.dispatched[stage]
        task = event["taskId"]
        dispatch = event["dispatchId"]
        session = event["session"]
        assignment = json.loads(p.spec_file(stage).read_bytes())
        job = p.work / "jobs" / stage
        out = job / "out"
        kind = row["role"]
        hand = {k: assignment[k] for k in ("run", "stage", "goal_sha256", "parents")}
        hand.update(task=task, dispatch=dispatch)

        def write(name, data):
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes(
                data if isinstance(data, bytes) else (json.dumps(data) + "\n").encode()
            )

        def receipt(key):
            ref = assignment["parents"].get(key)
            return engine.load(p.store / "stages" / ref["stage"] / "receipt.json") if ref else {}

        files = {}
        if attachment is not None:
            write("proof/observation.txt", attachment)
            files["observation"] = "proof/observation.txt"
        if kind == "facts" and questions is not None:
            hand["questions"] = questions
        if kind == "research_codebase":
            hand.update(verified_paths=["item.py"], bottlenecks=["Cancellation blocks the queue."])
        if kind == "research_external":
            hand["candidate_directions"] = ["Compare scheduler queue policies."]
        if kind == "meta_review":
            hand.update(lessons=["Confirm the arrival rate before measuring."], summary="Freeze the load shape.")
        if kind in ("design", "plan"):
            script = "import sys\n"
            write("bench.py" if kind == "plan" else "verify.py", script.encode())
            if "author-smoke" in assignment["evidence_required"]:
                for ident in assignment["evidence_required"]:
                    write(
                        ident + ".json",
                        {"command": ("bench.py" if kind == "plan" else "verify.py") + " --mode smoke", "rc": 0},
                    )
                    files[ident] = ident + ".json"
        if kind in ("review", "design_review", "code_review"):
            key = {
                "review": "plan",
                "design_review": "design",
                "code_review": "candidate",
            }[kind]
            hand["subject_sha256"] = assignment["parents"][key]["sha256"]
            rejected = kind in decline
            hand.update(
                verdict="changes_requested" if rejected else "approved", findings=[]
            )
            if rejected:
                hand["findings"] = [
                    {
                        "id": "issue1",
                        "severity": "blocker",
                        "trigger": "long requests",
                        "consequence": "missing latency",
                        "recheck": "add test",
                    }
                ]
            previous = receipt("previous_" + kind).get("blocker_states", {})
            if previous.get("issue1") == "open" or (rejected and "issue1" in previous):
                hand["resolutions"] = [
                    {"id": "issue1",
                     "status": {"open": "still_open", "closed": "reopened"}[previous["issue1"]]
                     if rejected else "closed", "reason": "observed evidence"}
                ]
            if "reviewer-smoke" in assignment["evidence_required"]:
                write(
                    "smoke-log.json",
                    {"status": "not_run", "reason": "Smoke is blocked by a missing assertion."}
                    if rejected else {"status": "passed", "command": "python script.py --mode smoke", "rc": 0},
                )
                files["reviewer-smoke"] = "smoke-log.json"
        review_key = {"plan": "previous_review", "design": "previous_design_review",
                      "implementation": "previous_code_review"}.get(kind)
        if review_key and receipt(review_key).get("blocker_states", {}).get("issue1") == "open":
            hand["responses"] = [{"id": "issue1", "response": "added test"}]
        identity = {"run": assignment["run"], "task": task, "dispatch": dispatch}
        remote = assignment.get("execution_target_sha256")
        if kind in ("baseline", "replication") or (remote and kind == "candidate_verification"):
            write(
                "results.json",
                {
                    "identity": identity,
                    "mode": "full",
                    "status": "complete",
                },
            )
            write(
                "SHA256SUMS",
                (
                    digest((out / "results.json").read_bytes()) + "  results.json\n"
                ).encode(),
            )
            if kind != "candidate_verification":
                files.update({"raw-results": "results.json", "run-checksums": "SHA256SUMS"})
        if kind == "implementation":
            repo = p.work / "candidate"
            base = engine.load(job / "inputs/checkout.json")["base"]
            name = "item.py"
            (repo / name).write_text(stage)
            engine.git(repo, "add", name)
            engine.git(
                repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-m",
                "Candidate",
            )
            sha = engine.git(repo, "rev-parse", "HEAD").decode().strip()
            write(
                "candidate.patch",
                engine.git(
                    repo,
                    "diff",
                    "--binary",
                    "--full-index",
                    "--no-ext-diff",
                    "--no-textconv",
                    base,
                    sha,
                    "--",
                ),
            )
            hand.update(
                candidate_sha=sha,
                base_sha=base,
                candidate_tree=engine.git(repo, "rev-parse", "HEAD^{tree}")
                .decode()
                .strip(),
            )
            files["candidate-patch"] = "candidate.patch"
        if kind in ("candidate_verification", "code_review"):
            hand["candidate_sha"] = engine.load(job / "inputs/candidate/handoff.json")[
                "candidate_sha"
            ]
            if kind == "candidate_verification":
                hand["verdict"] = verification
                hand["criterion_results"] = [
                    {
                        "id": i,
                        "status": "met" if verification == "passed" else "missed",
                        "observation": "fixture record",
                        "evidence_id": "verification-log",
                    }
                    for i in assignment["criteria_ids"]
                ]
                write("verification.json", {"command": "python fixture.py", "rc": 0})
                files["verification-log"] = "verification.json"
        if kind == "deadlock_triage":
            hand.update(deadlock_kind=receipt("subject")["kind"], root_cause="design_flaw",
                        recommended_action=triage_action, summary="The cancellation case remains open.")
        if kind == "design_arbiter":
            hand.update(target_phase=assignment["blind_proposals"]["target_phase"], preferred="hybrid",
                        adopted_from_a=["Load shape"], adopted_from_b=["Failure check"],
                        key_divergences=["Request sizes"], rationale="Each proposal covers a distinct failure mode.")
        if kind == "baseline_analysis":
            hand.update(reproducibility="noisy", recommendation="replan_baseline",
                        summary="The longest cohort needs a fixed arrival rate.")
        hand.update(fields or {})
        if remote and admission.remote_kind(kind, assignment.get("design_smoke")) and hand.get("verdict") != "changes_requested":
            smoke = kind in admission.SMOKE_AUTHORS or kind in admission.SMOKE_REVIEWERS
            raw_name = "remote-smoke.json" if smoke else "results.json"
            proof_name = "remote-smoke-execution.json" if smoke else "remote-execution.json"
            if smoke:
                write(raw_name, {"identity": identity, "mode": "smoke", "status": "complete"})
            target = engine.load(job / "inputs/execution-target.json")
            proof = dict(identity=identity, target_sha256=remote, host="fixture", machine="fixture",
                         python=target["python"], python_version="fixture",
                         source_root=target["source_root"], facts_sha256="fixture",
                         bench_sha256=digest((out / admission.SMOKE_AUTHORS[kind]).read_bytes()) if kind in admission.SMOKE_AUTHORS
                         else assignment["execution_bench_sha256"],
                         raw_sha256=digest((out / raw_name).read_bytes()))
            if assignment.get("design_smoke"):
                proof["source_base"] = assignment["source_base"]
            write(proof_name, remote_experiment.receipt_bytes(proof))
        write("handoff.json", hand)
        if files or "evidence.json" in assignment["files"]:
            write(
                "evidence.json",
                {
                    "version": 1,
                    "items": [
                        {"id": k, "path": v, "sha256": digest((out / v).read_bytes())}
                        for k, v in files.items()
                    ],
                },
            )
        report = (draft or ("Proposal" if kind in ("gemini_draft", "opus_draft") else "Stage " + kind)) + "\n" + "\n".join(
            f'[{k}]({v} "evidence:{k}")' for k, v in files.items()
        )
        (out / "report.md").write_text(report if files or draft is None else draft)
        self.completed[stage] = {
            "run": assignment["run"],
            "stage": stage,
            "session": session,
            "task": task,
            "dispatch": dispatch,
            "native_status": "completed",
            "outcome": "succeeded",
            "mail_id": "msg_" + stage,
            "follow_up_of": self.dispatched[event["follow"]]["dispatchId"]
            if event["follow"]
            else None,
        }
        if (p.control / "strict-routing" / (stage + ".json")).is_file():
            self.completed[stage].update(remote_environment=kind, remote_run="remote-fixture", model=row["model"])


class FullWorkflow(unittest.TestCase):
    def test_running_chat_and_context_are_bound_to_the_native_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace, root = Path(folder) / "project", Path(folder) / "run"
            workspace.mkdir()
            engine.operate(root, "create", {"id": "inputs", "workspace": str(workspace),
                "workspaceId": "workspace", "goal": "Review the baseline.",
                "facts": "This is unconfirmed.", "runId": "r", "terminal": "t"})
            session = "f43af156-a72b-4991-a309-2e38ae3abfaa"
            def native(command, *args):
                if command == "worker-start":
                    return {"taskId": "t", "dispatchId": "d", "effects": [
                        {"kind": "terminal", "role": "agent", "id": "structworker_unrelated",
                         "sessionId": session}]}
                if command == "worker-show":
                    return {"dispatch": {"id": "d", "taskId": "t", "runId": "r",
                        "processIncarnation": "structured:" + session}}
                self.fail(command)
            pilot = Pilot(root)
            with patch.object(Pilot, "transport", return_value=NativeDriver(pilot.control, native)):
                run = engine.operate(root, "advance", {})
                first = run["stages"][0]
                self.assertEqual(first["session"], "orca_session_id:" + session)
                self.assertEqual(first["status"], "running")
                req = {"stageId": first["id"]}
                ctx = engine.operate(root, "context", req)
                self.assertIn("inputs/role.md", ctx["prompt"])
                self.assertIn("user-notes.md", ctx["materials"])
                self.assertIn("AGENTS.md", ctx["materials"])
                self.assertNotIn("workflow.md", ctx["materials"])
                self.assertEqual(engine.operate(root, "context-material", {**req, "name": "AGENTS.md"})["text"],
                                 (BUNDLE / "AGENTS.md").read_text())
                assignment = engine.operate(root, "context-material", {**req, "name": "assignment.json"})
                self.assertEqual(json.loads(assignment["text"])["stage"], first["id"])
                req["name"] = "user-notes.md"
                self.assertEqual(engine.operate(root, "context-material", req)["text"],
                                 "This is unconfirmed.")
                with self.assertRaisesRegex(ValueError, "not assigned"):
                    engine.operate(root, "context-material", {**req, "name": "../assignment.json"})
                self.assertEqual(engine.operate(root, "status", {}), run)
                # A pre-upgrade running row only has a dispatch. Its normal poll must find the same chat.
                with closing(sqlite3.connect(root/"workflow.sqlite")) as db, db:
                    state = json.loads(db.execute("select body from workflow").fetchone()[0])
                    state["stages"][0].pop("session")
                    db.execute("update workflow set body=?", (json.dumps(state),))
                self.assertEqual(engine.operate(root, "collect", {})["stages"][0]["session"],
                                 "orca_session_id:" + session)
                path = pilot.work / "jobs" / first["id"] / "inputs/user-notes.md"
                path.write_text("Replacement")
                with self.assertRaisesRegex(ValueError, "changed since dispatch"):
                    engine.operate(root, "context-material", req)

    def test_only_the_user_confirmed_fact_revision_reaches_research(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder) / "project"
            workspace.mkdir()
            root = Path(folder) / "run"
            seed = "Unconfirmed: reserve the eight cards in rack Z."
            question = "Is rack Z available to this run?"
            reply = "Remove rack Z. We have CPU access; GPU availability is unknown."
            draft = "GPU availability is unknown.\nCPU access is confirmed.\n"
            engine.operate(root, "create", {
                "id": "facts-fixture",
                "workspaceId": "workspace",
                "workspace": str(workspace),
                "goal": "Find a vLLM research direction",
                "facts": seed,
                "runId": "run_facts",
                "terminal": "terminal_fixture",
            })
            pilot = Pilot(root)
            native = Recorder()
            with patch.object(Pilot, "transport", return_value=native):
                first = engine.operate(root, "advance", {})["stages"][-1]
                self.assertEqual(first["role"], "facts")
                native.finish(pilot, first, draft=seed, questions=question)
                gate = engine.operate(root, "advance", {})["gate"]
                self.assertEqual(
                    (gate["id"], gate["draft"], gate["questions"]),
                    ("facts", seed, question),
                )
                self.assertEqual(engine.operate(root, "collect", {})["gate"], gate)
                clarify = {
                    "gate": "facts",
                    "token": gate["token"],
                    "decision": "clarify",
                    "note": reply,
                }
                with self.assertRaises(ValueError):
                    engine.operate(root, "decide", {**clarify, "note": " "})
                engine.operate(root, "decide", clarify)
                engine.operate(root, "decide", clarify)
                second = engine.operate(root, "advance", {})["stages"][-1]
                self.assertEqual(second["role"], "facts")
                original, revision = native.dispatched.values()
                self.assertEqual(revision["session"], original["session"])
                self.assertNotEqual(revision["taskId"], original["taskId"])
                self.assertNotEqual(revision["dispatchId"], original["dispatchId"])
                self.assertEqual(revision["follow"], first["id"])
                inputs = pilot.work / "jobs" / second["id"] / "inputs"
                material = b"\n".join(
                    f.read_bytes() for f in inputs.rglob("*") if f.is_file()
                )
                self.assertIn(reply.encode(), material)
                native.finish(pilot, second, draft=draft)
                gate = engine.operate(root, "advance", {})["gate"]
                self.assertEqual(gate["draft"], draft)
                with self.assertRaises(ValueError):
                    engine.operate(root, "decide", {**clarify, "decision": "confirm"})
                self.assertEqual(engine.operate(root, "status", {})["gate"], gate)
                confirm = {"gate": "facts", "token": gate["token"], "decision": "confirm"}
                engine.operate(root, "decide", confirm)
                engine.operate(root, "decide", confirm)
                run = engine.operate(root, "advance", {})
            self.assertEqual(
                [row["role"] for row in run["stages"]], ["facts", "facts", "research_codebase", "research_external"]
            )
            recipient = pilot.work / "jobs" / run["stages"][-2]["id"] / "inputs"
            self.assertEqual((recipient / "facts/BRIEF.md").read_bytes(), draft.encode())
            shared = b"\n".join(
                path.read_bytes() for path in recipient.rglob("*") if path.is_file()
            )
            for private_text in (seed, question, reply):
                self.assertNotIn(private_text.encode(), shared)

    def test_fcfs_plan_binds_its_physical_protocol(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "run"
            workspace = Path(folder) / "project"
            workspace.mkdir()
            engine.operate(
                root,
                "create",
                {
                    "id": "fcfs",
                    "workspaceId": "workspace",
                    "workspace": str(workspace),
                    "goal": "FCFS baseline",
                    "template": "fcfs",
                    "runId": "run_fcfs",
                    "terminal": "term_fixture",
                },
            )
            pilot = Pilot(root)
            native = Recorder()
            with patch.object(Pilot, "transport", return_value=native):
                stage = engine.operate(root, "advance", {})["stages"][-1]
                native.finish(pilot, stage, draft="CPU only.\n")
                gate = engine.operate(root, "advance", {})["gate"]
                engine.operate(
                    root, "decide",
                    {"gate": "facts", "token": gate["token"], "decision": "confirm"},
                )
                for _ in ("research", "metrics"):
                    state = engine.operate(root, "advance", {})
                    self.assertEqual(state["stages"][-1]["role"], _)
                    if _ == "metrics":
                        self.assertEqual(state["stages"][-1]["model"], "gpt-6.2-sol")
                    native.finish(pilot, state["stages"][-1])
                    state = engine.operate(root, "advance", {})
                engine.operate(
                    root,
                    "decide",
                    {
                        "gate": "G1",
                        "token": state["gate"]["token"],
                        "decision": "approve",
                        "criteria": "CPU only",
                    },
                )
                state = engine.operate(root, "advance", {})
            job = pilot.work / "jobs" / state["stages"][-1]["id"]
            assignment = engine.load(job / "assignment.json")
            self.assertEqual(assignment["template"], "fcfs")
            self.assertEqual(
                assignment["result_contract"],
                {"protocol": "inputs/facts/FCFS-CONTRACT.md"},
            )
            self.assertEqual(
                (job / assignment["result_contract"]["protocol"]).read_bytes(),
                (BUNDLE / "experiments/fcfs/contract.md").read_bytes(),
            )
            self.assertEqual((job / "inputs/facts/BRIEF.md").read_bytes(), b"CPU only.\n")

    def test_invalid_submissions_return_to_original_session_after_human_decision(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder) / "project"
            workspace.mkdir()
            root = Path(folder) / "run"
            engine.operate(
                root,
                "create",
                {
                    "id": "repair-fixture",
                    "workspaceId": "workspace",
                    "workspace": str(workspace),
                    "goal": "repair fixture",
                    "runId": "run_fixture",
                    "terminal": "terminal_fixture",
                },
            )
            native = Recorder()
            pilot = Pilot(root)
            outside = Path(folder) / "other"
            outside.mkdir()
            jobs = pilot.work / "jobs"
            try:
                jobs.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable on this filesystem")
            with patch.object(Pilot, "transport", return_value=native):
                blocked = engine.operate(root, "advance", {})
                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(list(outside.iterdir()), [])
                jobs.unlink()
                run = engine.operate(root, "collect", {})
                for attempt in range(2):
                    stage = run["stages"][-1]
                    self.assertEqual(stage["status"], "running")
                    native.finish(pilot, stage)
                    (jobs / stage["id"] / "out/handoff.json").write_text("{}")
                    run = engine.operate(root, "advance", {})
                    if attempt == 0:
                        run = engine.operate(root, "advance", {})
                self.assertEqual(run["gate"]["id"], "review_budget")
                self.assertEqual(len(native.dispatched), 2)
                engine.operate(
                    root,
                    "decide",
                    {
                        "gate": "review_budget",
                        "token": run["gate"]["token"],
                        "decision": "revise",
                    },
                )
                run = engine.operate(root, "advance", {})
                stage = run["stages"][-1]
                self.assertEqual(stage["status"], "running")
                self.assertEqual(
                    len({r["session"] for r in native.dispatched.values()}), 1
                )
                native.finish(pilot, stage)
                run = engine.operate(root, "advance", {})
                self.assertEqual(run["gate"]["id"], "facts")
                run = engine.operate(
                    root, "decide",
                    {"gate": "facts", "token": run["gate"]["token"], "decision": "stop"},
                )
                self.assertEqual(run["status"], "stopped")
                self.assertFalse(any(stage["role"] == "research" for stage in run["stages"]))

    def test_independent_revisions_and_candidate(self):
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder)
            workspace = fixture / "project"
            workspace.mkdir()
            engine.git(workspace, "init", "-q")
            (workspace / "item.py").write_text("base")
            engine.git(workspace, "add", "item.py")
            engine.git(
                workspace,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "Base",
            )
            root = fixture / "run"
            req = {
                "id": "infra-check",
                "workspaceId": "folder-x",
                "workspace": str(workspace),
                "goal": "Exercise all gates",
                "template": "vllm",
                "designRoute": "strict",
                "runId": "run_fixture",
                "terminal": "terminal_fixture",
            }
            s = engine.operate(root, "create", req)
            native = Recorder()
            declines = ["review", "design_review", "code_review"]
            saw = set()
            hidden = set()
            with patch.object(Pilot, "transport", return_value=native):
                for turn in range(100):
                    if s["status"] == "awaiting_decision":
                        g = s["gate"]
                        saw.add(g["id"])
                        decision = {
                            "facts": "confirm",
                            "isolation": "dual",
                            "G1": "approve",
                            "G2": "develop",
                            "G3": "deliver",
                        }[g["id"]]
                        s = engine.operate(
                            root,
                            "decide",
                            {
                                "gate": g["id"],
                                "token": g["token"],
                                "decision": decision,
                                "criteria": "CPU only, no regression",
                            },
                        )
                        continue
                    if s["status"] == "completed":
                        break
                    self.assertEqual(s["status"], "running", s.get("error"))
                    unfinished = [
                        r
                        for r in s["stages"]
                        if r["status"] == "running" and r["id"] not in native.completed
                    ]
                    for row in unfinished:
                        if row["role"] == "opus_draft" and any(
                            r["role"] == "gemini_draft" and r["status"] != "sealed"
                            for r in s["stages"]
                        ):
                            continue
                        if row["role"] in ("plan", "review", "baseline", "replication"):
                            assignment = engine.load(Pilot(root).spec_file(row["id"]))
                            self.assertEqual(assignment["template"], "vllm")
                            self.assertEqual(
                                assignment["result_contract"],
                                {
                                    "array": "measurements",
                                    "identity_fields": [
                                        "metric",
                                        "cohort",
                                        "unit",
                                        "statistic",
                                    ],
                                    "numeric_field": "value",
                                },
                            )
                        decline = [row["role"]] if row["role"] in declines else []
                        if decline:
                            declines.remove(row["role"])
                        native.finish(Pilot(root), row, decline)
                        if row["role"] == "gemini_draft":
                            break
                    s = engine.operate(root, "advance", {})
                    for author, peer in zip(s["stages"], s["stages"][1:]):
                        if (author["role"], author["status"], peer["role"]) != (
                            "gemini_draft",
                            "sealed",
                            "opus_draft",
                        ) or peer["status"] == "sealed":
                            continue
                        hidden.add(author["id"])
                        self.assertEqual(author["artifacts"], [])
                        self.assertNotIn("session", author)
                        self.assertNotIn("dispatchId", author)
                        self.assertEqual(author["chatVisibility"], "awaiting_pair")
                        for action in ("context", "context-material", "isolated-chat"):
                            with self.assertRaisesRegex(ValueError, "withheld|jointly released"):
                                engine.operate(root, action, {"stageId": author["id"], "name": "role.md"})
                        with self.assertRaises(ValueError):
                            engine.operate(
                                root,
                                "artifact",
                                {"stageId": author["id"], "name": "report.md"},
                            )
                self.assertEqual(s["status"], "completed", s.get("error"))
                self.assertEqual(saw, {"facts", "G1", "G2", "G3", "isolation"})
                self.assertEqual(declines, [])
                self.assertEqual(len(hidden), 2)
                self.assertEqual((workspace / "item.py").read_text(), "base")
                self.assertEqual(
                    sum(r["role"] == "implementation" for r in s["stages"]), 2
                )
                verified = [r for r in s["stages"] if r["role"] == "candidate_verification"][-1]
                self.assertIn("delivery-summary.md", verified["artifacts"])
                self.assertEqual(len(s["stages"]), 27)


class CandidateWorkflow(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.root, self.workspace = folder / "run", folder / "project"
        self.workspace.mkdir()
        engine.git(self.workspace, "init", "-q")
        (self.workspace / "item.py").write_text("base")
        engine.git(self.workspace, "add", "item.py")
        engine.git(self.workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                   "commit", "-qm", "Base")
        self.native = Recorder()
        transport = patch.object(Pilot, "transport", return_value=self.native)
        transport.start()
        self.addCleanup(transport.stop)

    def initialize(self, *, legacy=False, **extra):
        self.run = engine.operate(self.root, "create", {
            "id": "infra-check", "workspaceId": "folder-x", "workspace": str(self.workspace),
            "goal": "Exercise candidate checks", "runId": "run_fixture", "terminal": "terminal_fixture",
            **extra,
        })
        self.pilot = Pilot(self.root)
        if legacy:
            path = self.pilot.control / "input-lock.json"
            lock = engine.load(path)
            del lock["capabilities"]
            path.write_bytes(engine.encoded(lock))
            initialized = self.pilot.control / "initialized.json"
            initialized.write_bytes(engine.encoded({
                **engine.load(initialized), "input_lock_sha256": digest(path.read_bytes()),
            }))

    def advance(self):
        self.run = engine.operate(self.root, "advance", {})
        self.assertNotEqual(self.run["status"], "blocked", self.run.get("error"))

    def decide(self, choice, **extra):
        gate = self.run["gate"]
        self.run = engine.operate(self.root, "decide", {
            "gate": gate["id"], "token": gate["token"], "decision": choice, **extra,
        })

    def stage(self, role):
        return next(row for row in reversed(self.run["stages"]) if row["role"] == role)

    def start(self, role):
        for _ in range(4):
            row = self.stage(role)
            if row["status"] == "running":
                return row
            self.assertEqual(row["status"], "ready")
            self.advance()
        self.fail(f"{role} was not dispatched")

    def seal(self, role, rejected=False, **extra):
        row = self.start(role)
        self.native.finish(self.pilot, row, (role,) if rejected else (), **extra)
        self.advance()
        return row

    def assignment(self, row):
        return engine.load(self.pilot.spec_file(row["id"]))

    def job(self, row):
        return self.pilot.work / "jobs" / row["id"]

    def state(self):
        with closing(sqlite3.connect(self.root / "workflow.sqlite")) as db:
            return json.loads(db.execute("select body from workflow").fetchone()[0])

    def assert_parent(self, row, alias, parent):
        self.assertEqual(self.assignment(row)["parents"][alias]["stage"], parent["id"])

    def distill(self, status, phase):
        self.assertEqual((self.run["status"], self.run["phase"]), (status, phase))
        self.assertTrue(self.run["canDistillLessons"])
        self.run = engine.operate(self.root, "meta-review", {})
        self.assertFalse(self.run["canDistillLessons"])
        with self.assertRaisesRegex(ValueError, "not eligible"):
            engine.operate(self.root, "meta-review", {})
        worker = self.start("meta_review")
        self.assertEqual((worker["provider"], worker["model"]), ("antigravity", "gemini-4-neon"))
        self.seal("meta_review")
        self.assertEqual((self.run["status"], self.run["phase"]), (status, phase))
        self.assertFalse(self.run["canDistillLessons"])
        return worker

    def approve_topic(self, research=None, *, codebase_report=None, **decision):
        self.seal("facts")
        self.decide("confirm")
        if self.run["stages"][-1]["role"] == "research_external":
            self.seal("research_codebase", draft=codebase_report)
            self.seal("research_external")
        if self.run["stages"][-1]["role"] == "research":
            self.seal("research", draft=research)
            research = None
        self.seal("metrics", draft=research)
        self.decide("approve", criteria="Preserve cancellation semantics", **decision)

    def test_status_reports_design_route_after_g1_switch(self):
        self.initialize(designRoute="single")
        self.assertEqual(engine.operate(self.root, "status", {})["designRoute"], "single")
        self.approve_topic(designRoute="strict")
        self.assertEqual(self.run["phase"], "isolation")
        self.assertEqual(engine.operate(self.root, "status", {})["designRoute"], "strict")

    def measure(self, **analysis_fields):
        self.seal("baseline")
        self.seal("replication")
        if has_capability(self.pilot.lock(), "baseline_analysis"):
            self.seal("baseline_analysis", fields=analysis_fields)

    def develop(self):
        self.seal("plan")
        self.seal("review")
        self.measure()
        self.decide("develop")

    def test_single_workflow_copy_and_optional_manifest_preserve_admission(self):
        self.initialize()
        lock = self.pilot.lock()
        self.assertEqual(lock["capabilities"], [
            "amend_criteria", "baseline_analysis", "baseline_analysis_followup", "deadlock_triage",
            "design_arbiter", "design_smoke", "direct_g3_on_clean_pass", "direct_scout_metrics",
            "meta_review", "optional_text_evidence", "parallel_research", "single_workflow_copy",
        ])
        self.assertFalse((BUNDLE / "roles/coordinator.md").exists())
        facts = self.start("facts")
        job = self.job(facts)
        rules = (job / "AGENTS.md").read_bytes()
        self.assertEqual(digest(rules), lock["workflow_sha256"])
        self.assertFalse((job / "inputs/workflow.md").exists())
        self.native.finish(self.pilot, facts)
        self.assertNotIn("evidence.json", self.assignment(facts)["files"])
        self.assertFalse((job / "out/evidence.json").exists())
        (job / "AGENTS.md").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "worker workflow rules changed"):
            self.pilot.settle(facts["id"])
        (job / "AGENTS.md").write_bytes(rules)

        spec = self.assignment(facts)
        done = {**self.native.status(facts["id"]), "completed": True, "message_id": "fixture"}
        self.native.finish(self.pilot, facts, draft='[Dangling](proof/absent.txt "evidence:absent")')
        with self.assertRaisesRegex(ValueError, "undelivered file"):
            admission.freeze(self.pilot.store, spec, job / "out", done, stage_validator=development.validate)
        self.native.finish(self.pilot, facts, attachment=b"observation")
        (job / "out/proof/observation.txt").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "wrong frozen bytes"):
            admission.freeze(self.pilot.store, spec, job / "out", done, stage_validator=development.validate)
        self.native.finish(self.pilot, facts, attachment=b"observation")
        self.advance()
        self.assertIn("evidence.json", self.stage("facts")["artifacts"])

        self.decide("clarify", note="Use the current queue.")
        initial = self.seal("facts")
        record = engine.load(self.pilot.store / "stages" / initial["id"] / "receipt.json")
        self.assertEqual(record["evidence"], {})
        self.assertNotIn("evidence.json", record["files"])
        self.decide("confirm")
        self.seal("research_codebase")
        self.seal("research_external")
        self.seal("metrics")
        self.decide("approve", criteria="Preserve cancellation semantics")
        plan = self.start("plan")
        self.native.finish(self.pilot, plan)
        (self.job(plan) / "out/evidence.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing regular artifact: evidence.json"):
            self.pilot.settle(plan["id"])

    def test_legacy_caps_preserve_frozen_mounts_routes_and_g3_choices(self):
        self.initialize(legacy=True)
        lock = self.pilot.lock()
        self.assertNotIn("capabilities", lock)
        for enabled in ("parallel_research", "baseline_analysis", "design_smoke", "amend_criteria",
                        "deadlock_triage", "meta_review", "design_arbiter"):
            self.assertTrue(has_capability(lock, enabled))
        for disabled in ("direct_scout_metrics", "optional_text_evidence", "direct_g3_on_clean_pass",
                         "baseline_analysis_followup", "single_workflow_copy"):
            self.assertFalse(has_capability(lock, disabled))
        facts = self.start("facts")
        job = self.job(facts)
        legacy_mount = job / "inputs/workflow.md"
        rules = legacy_mount.read_bytes()
        self.assertEqual(digest(rules), lock["workflow_sha256"])
        self.assertIn("evidence.json", self.assignment(facts)["files"])
        self.native.finish(self.pilot, facts)
        legacy_mount.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "frozen material changed"):
            self.pilot.settle(facts["id"])
        legacy_mount.write_bytes(rules)
        self.approve_topic()
        metrics = self.stage("metrics")
        self.assertEqual(metrics["model"], "gpt-6.2-sol")
        self.assert_parent(metrics, "research", self.stage("research"))
        self.seal("plan")
        self.seal("review")
        self.measure()
        self.decide("supplement", note="Recheck comparability.")
        self.seal("supplement")
        self.decide("develop")
        self.seal("design")
        self.seal("design_review")
        self.seal("implementation")
        self.seal("code_review")
        self.seal("candidate_verification")
        assessment = self.seal("assessment")
        self.assertIn("amend_criteria", self.run["gate"]["choices"])
        self.decide("amend_criteria", note="Clarify the threshold", criteria="Preserve exact queue order")
        self.assert_parent(self.start("design"), "assessment", assessment)

    def test_direct_metrics_binds_two_independently_sealed_scouts(self):
        (self.root / "origin/facts").mkdir(parents=True)
        frozen_brief = "CPU only"
        (self.root / "origin/facts/BRIEF.md").write_text(frozen_brief)
        self.initialize(facts=frozen_brief)
        self.assertEqual(self.run["phase"], "research")
        self.assertEqual([row["role"] for row in self.run["stages"]],
                         ["research_codebase", "research_external"])
        codebase, external = self.start("research_codebase"), self.start("research_external")
        for row, model in ((codebase, "gpt-6.2-sol"), (external, "gemini-4-neon")):
            self.assertEqual(row["model"], model)
            self.assertEqual(tree_files(self.job(row) / "inputs")["facts/BRIEF.md"], frozen_brief.encode())
            self.assertEqual(self.assignment(row)["parents"], {})
        self.assertNotEqual(codebase["session"], external["session"])
        hint = "Source project for authorized inspection: " + str(self.workspace)
        self.assertIn(hint, (self.pilot.control / "specs" / (codebase["id"] + ".txt")).read_text())
        self.assertNotIn(hint, (self.pilot.control / "specs" / (external["id"] + ".txt")).read_text())
        for row, fields, error in (
            (codebase, {"verified_paths": ["src/../item.py"]}, "verified_paths"),
            (codebase, {"verified_paths": ["/item.py"]}, "verified_paths"),
            (codebase, {"verified_paths": ["item.py"] * 101}, "verified_paths"),
            (codebase, {"bottlenecks": [" "]}, "bottlenecks"),
            (external, {"candidate_directions": []}, "candidate_directions"),
        ):
            self.native.finish(self.pilot, row, fields=fields)
            with self.assertRaisesRegex(ValueError, error):
                development.validate(self.assignment(row), self.job(row) / "out",
                                     self.native.status(row["id"]), self.pilot.store)
            self.native.completed.pop(row["id"])
        self.seal("research_external", draft="External evidence")
        self.assertEqual(self.stage("research_codebase")["status"], "running")
        self.assertFalse(any(row["role"] == "research" for row in self.run["stages"]))
        self.seal("research_codebase", draft="Grounded evidence")
        synthesis = self.start("metrics")
        self.assertEqual(synthesis["model"], "gpt-6.2-astra")
        self.assertFalse(any(row["role"] == "research" for row in self.run["stages"]))
        self.assert_parent(synthesis, "codebase", codebase)
        self.assert_parent(synthesis, "external", external)
        spec = self.assignment(synthesis)
        with self.assertRaisesRegex(ValueError, "wrong dependency: codebase"):
            admission.preflight(self.pilot.store, {**spec, "parents": {
                **spec["parents"], "codebase": spec["parents"]["external"],
            }})
        inputs = tree_files(self.job(synthesis) / "inputs")
        self.assertEqual(inputs["codebase/report.md"], b"Grounded evidence")
        self.assertEqual(inputs["external/report.md"], b"External evidence")
        self.seal("metrics")
        self.decide("approve", criteria="Preserve request order")
        plan = self.start("plan")
        for alias, parent in (("codebase", codebase), ("external", external), ("metrics", synthesis)):
            self.assert_parent(plan, alias, parent)
        self.assertNotIn("research", self.assignment(plan)["parents"])

    def test_watchdog_observes_the_same_dispatch_until_it_progresses(self):
        self.initialize()
        row = self.start("facts")
        stage_id = row["id"]
        dispatched = next(item for item in self.state()["stages"] if item["id"] == stage_id)["dispatchedAt"]
        self.assertTrue(dispatched.endswith("+00:00"))
        with patch.dict(os.environ, {"ORCA_AI_INFRA_RECEIPT_STALL_SECONDS": "60",
                                     "ORCA_AI_INFRA_STAGE_STALL_SECONDS": "90"}), \
                patch.object(engine, "now", return_value="2026-11-27T01:40:00+00:00"):
            old = 1795741200000  # 2026-11-27 01:00 UTC
            pending = {"state": "pending", "lastActivityAt": old}
            for wait, expected in (
                ({"kind": "waiting_worker_receipt", "endedAt": old},
                 {"kind": "waiting_worker_receipt", "endedAt": old, "stalled": True}),
                ({"kind": "provider_usage_limit", "endedAt": old, "retryAt": old + 3600000},
                 {"kind": "provider_usage_limit", "endedAt": old, "retryAt": old + 3600000}),
                (None, {"kind": "stalled", "endedAt": old, "stalled": True}),
            ):
                self.native.completed[stage_id] = {**pending, **({"wait": wait} if wait else {})}
                self.advance()
                actual = self.stage("facts")
                self.assertEqual(actual.get("wait"), expected)
                self.assertEqual((actual["status"], actual["dispatchId"]), ("running", row["dispatchId"]))
            self.native.completed[stage_id] = {
                **pending, "wait": {"kind": "waiting_worker_receipt", "endedAt": old}
            }
            with patch.dict(os.environ, {"ORCA_AI_INFRA_RECEIPT_STALL_SECONDS": "7200"}):
                self.advance()
                self.assertEqual(self.stage("facts")["wait"]["kind"], "stalled")
            self.native.completed[stage_id] = {**pending, "lastActivityAt": old + 2400000}
            self.advance()
            self.assertNotIn("wait", self.stage("facts"))
        self.seal("facts")
        self.assertEqual(self.run["gate"]["id"], "facts")

    def test_research_scouts_cannot_share_a_session(self):
        self.initialize()
        self.seal("facts")
        self.decide("confirm")
        codebase, external = self.start("research_codebase"), self.start("research_external")
        self.native.dispatched[external["id"]]["session"] = codebase["session"]
        self.native.finish(self.pilot, codebase)
        self.native.finish(self.pilot, external)
        run = engine.operate(self.root, "advance", {})
        self.assertEqual(run["status"], "blocked")
        self.assertEqual(run["error"], "research scouts share a session")
        self.assertFalse(any(row["role"] == "research" for row in run["stages"]))

    def test_g2_amendment_records_both_versions_and_reopens_the_gate(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        review = self.start("review")
        self.native.finish(self.pilot, review, fields={"proposed_amendment": []})
        self.advance()
        self.assertEqual(self.stage("review")["status"], "ready")
        self.assertIn("proposed_amendment", engine.load(
            self.pilot.control / "rejected" / review["id"] / "decision.json"
        )["reason"])
        self.seal("review")
        self.seal("baseline")
        self.seal("replication")
        analysis = self.start("baseline_analysis")
        for invalid in (" ", "x" * 4001):
            self.native.finish(self.pilot, analysis, fields={"proposed_amendment": invalid})
            with self.assertRaisesRegex(ValueError, "proposed_amendment"):
                development.validate(self.assignment(analysis), self.job(analysis) / "out",
                                     self.native.status(analysis["id"]), self.pilot.store)
        self.seal("baseline_analysis", fields={"proposed_amendment": "Test a fixed arrival rate."})
        gate = self.run["gate"]
        self.assertEqual(gate["currentCriteria"], "Preserve cancellation semantics")
        self.assertEqual(gate["proposedAmendment"], "Test a fixed arrival rate.")
        with self.assertRaisesRegex(ValueError, "reason"):
            self.decide("amend_criteria", criteria="Preserve ordering")
        with self.assertRaisesRegex(ValueError, "full updated criteria"):
            self.decide("amend_criteria", note="The load shape was missing", criteria=" ")
        criteria = "  Preserve ordering  \n\n Fix the arrival rate "
        self.decide("amend_criteria", note="The load shape was missing", criteria=criteria)
        amended = self.run["gate"]
        self.assertEqual(amended["id"], "G2")
        self.assertNotEqual(amended["token"], gate["token"])
        self.assertEqual(amended["currentCriteria"], "Preserve ordering\nFix the arrival rate")
        self.assertNotIn("proposedAmendment", amended)
        self.assertIn("develop", amended["choices"])
        self.assertIn("replan_baseline", amended["choices"])
        decision = engine.load(self.root / "decisions" / (gate["token"] + ".json"))
        self.assertEqual(decision["previousCriteria"], [
            {"id": "G1-01", "statement": "Preserve cancellation semantics"}
        ])
        self.assertEqual(decision["criteria"], criteria)

    def test_facts_only_recall_after_distilling_a_stopped_run(self):
        self.initialize()
        self.seal("facts", draft="Unconfirmed old draft")
        self.decide("stop")
        worker = self.distill("stopped", "stop")
        first_inputs = tree_files(self.job(worker) / "inputs")
        self.assertNotIn("facts/BRIEF.md", first_inputs)
        self.assertIn(b'"decision": "stop"', first_inputs["decisions.json"])
        ledger = self.root.parent / "workspace-lessons" / (digest(b"folder-x")[:16] + ".json")
        self.assertEqual(engine.load(ledger), [{
            "runId": "run_fixture",
            "lessons": ["Confirm the arrival rate before measuring."],
            "summary": "Freeze the load shape.",
        }])
        if os.name != "nt":
            self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
        self.root = self.root.parent / "next"
        self.native.dispatched.clear()
        self.native.completed.clear()
        self.initialize(id="next-run", runId="run_next", designRoute="dual")
        facts = self.start("facts")
        inputs = tree_files(self.job(facts) / "inputs")
        lesson = b"Confirm the arrival rate before measuring."
        self.assertIn(lesson, inputs["prior-lessons.md"])
        self.approve_topic()
        for role in ("research_codebase", "research_external", "metrics",
                     "gemini_draft", "opus_draft"):
            row = self.stage(role)
            if row["status"] == "ready":
                row = self.start(role)
            projected = tree_files(self.job(row) / "inputs")
            self.assertNotIn("prior-lessons.md", projected)
            self.assertFalse(any(lesson in material for material in projected.values()))

    def test_meta_review_settles_when_a_stopped_run_has_an_unfinished_scout(self):
        self.initialize()
        self.seal("facts")
        self.decide("confirm")
        external = self.start("research_external")
        for _ in range(2):
            self.seal("research_codebase", fields={"verified_paths": ["/wrong.py"]})
        self.assertEqual(self.run["gate"]["choices"], ["revise", "stop"])
        self.decide("stop")
        self.distill("stopped", "stop")
        self.assertEqual(self.stage("research_external")["dispatchId"], external["dispatchId"])
        self.assertEqual(self.stage("research_external")["status"], "running")

    def test_stopping_failed_meta_review_preserves_completed_delivery(self):
        self.initialize()
        self.approve_topic()
        self.develop()
        for role in ("design", "design_review", "implementation", "code_review",
                     "candidate_verification"):
            self.seal(role)
        self.decide("deliver")
        self.run = engine.operate(self.root, "meta-review", {})
        for _ in range(2):
            self.seal("meta_review", fields={"lessons": []})
        self.assertEqual(self.run["gate"]["id"], "review_budget")
        self.decide("stop")
        self.assertEqual((self.run["status"], self.run["phase"]), ("completed", "deliver"))
        state = self.state()
        self.assertNotIn("terminalState", state)
        self.assertNotIn("technicalReturn", state)

    def test_remote_verification_waits_for_approval_of_the_same_candidate(self):
        self.initialize(executionTarget={"destination": "fixture", "port": None, "python": "python3",
                                        "workdir": "/fixture", "source_root": "/source"})

        def fetch_result(projection, target, identity, mode):
            spec = engine.load(projection / "assignment.json")
            out = self.pilot.work / "jobs" / spec["stage"] / "out"
            raw_name, proof_name = (("remote-smoke.json", "remote-smoke-execution.json") if mode == "smoke"
                                    else ("results.json", "remote-execution.json"))
            proof = engine.load(out / proof_name)
            self.assertEqual(proof["identity"], identity)
            return (out / raw_name).read_bytes(), proof

        with patch.object(remote_experiment, "fetch_result", side_effect=fetch_result):
            self.approve_topic()
            self.develop()
            self.seal("design")
            self.seal("design_review")
            rejected = self.seal("implementation")
            self.assertEqual(self.run["phase"], "candidate_checks")
            self.assertEqual(self.run["stages"][-1]["role"], "code_review")
            self.seal("code_review", rejected=True)
            revision = self.start("implementation")
            self.assert_parent(revision, "previous_candidate", rejected)
            self.assertNotIn("previous_verification", self.assignment(revision)["parents"])
            self.assertFalse(any(row["role"] == "candidate_verification" for row in self.run["stages"]))
            self.seal("implementation")
            approved_review = self.seal("code_review")
            self.assertEqual(self.run["phase"], "candidate_checks")
            verified = self.seal("candidate_verification")
            self.assert_parent(approved_review, "candidate", revision)
            self.assert_parent(verified, "candidate", revision)
            self.assertEqual(sum("candidate_verification" in key for key in self.native.dispatched), 1)
            gate = self.run["gate"]
            self.assertEqual(gate["id"], "G3")
            self.assertEqual(gate["choices"], ["deliver", "revise", "revise_design", "archive"])
            self.assertEqual(gate["analysisStageId"], verified["id"])
            self.assertFalse(any(row["role"] == "assessment" for row in self.run["stages"]))
            handoff = engine.load(self.job(verified) / "out/handoff.json")
            candidate = handoff["candidate_sha"]
            request = {"stageId": verified["id"], "name": "delivery-summary.md"}
            delivery = engine.operate(self.root, "artifact", request)["text"]
            self.assertIn(candidate, delivery)
            self.assertIn("G1-01", delivery)
            self.assertIn("met", delivery)
            self.assertIn("fixture record", delivery)
            self.assertIn("verification-log", delivery)
            state = self.state()
            stage = engine.stage_by_id(state, verified["id"])
            engine.finish_phase(self.root, state, [stage])
            self.assertEqual(stage["artifacts"].count("delivery-summary.md"), 1)
            self.assertEqual(stage["deliverySummarySha"], digest(delivery.encode()))
            report = self.root / "comparisons" / (verified["id"] + "-delivery.md")
            report.write_text("tampered")
            with self.assertRaisesRegex(ValueError, "delivery summary changed"):
                engine.operate(self.root, "artifact", request)
            report.write_text(delivery)
            self.decide("archive")
            meta_review = self.distill("archived", "archive")
            self.assert_parent(meta_review, "research_codebase", self.stage("research_codebase"))
            self.assert_parent(meta_review, "research_external", self.stage("research_external"))
            self.assert_parent(meta_review, "baseline_analysis", self.stage("baseline_analysis"))
            self.assert_parent(meta_review, "candidate_verification", verified)

    def test_g3_feedback_and_redesign_restart_from_the_base(self):
        self.initialize()
        self.approve_topic()
        self.develop()
        design = self.seal("design")
        self.seal("design_review")
        author = self.seal("implementation")
        self.assertEqual([row["role"] for row in self.run["stages"][-2:]],
                         ["code_review", "candidate_verification"])
        review = self.start("code_review")
        self.start("candidate_verification")
        self.assertEqual(review["model"], "gpt-6.2-astra")
        self.assertEqual(author["model"], "gpt-6.2-sol")
        self.seal("code_review")
        verified = self.seal("candidate_verification", verification="failed")
        assessment = self.seal("assessment")
        self.assertEqual(assessment["model"], "gpt-6.2-astra")
        self.assertEqual(self.run["gate"]["choices"], ["revise", "revise_design", "archive"])
        with self.assertRaisesRegex(ValueError, "specify the requested changes"):
            self.decide("revise_design", note="   ")
        self.decide("revise", note="Address the failing cancellation check")
        repo = self.pilot.work / "candidate"
        head = engine.git(repo, "rev-parse", "HEAD")
        (repo / "item.py").write_text("unsubmitted edit")
        (repo / "notes.txt").write_text("developer notes")
        revision = self.start("implementation")
        self.assertEqual(engine.git(repo, "rev-parse", "HEAD"), head)
        self.assertEqual((repo / "item.py").read_text(), "unsubmitted edit")
        self.assertEqual((repo / "notes.txt").read_text(), "developer notes")
        self.assert_parent(revision, "assessment", assessment)
        self.assert_parent(revision, "previous_verification", verified)
        self.seal("implementation")
        self.seal("code_review", rejected=True)
        self.assertEqual(self.run["phase"], "candidate_checks")
        verified = self.seal("candidate_verification", verification="failed")
        self.assertEqual(self.run["phase"], "implementation")
        revision = self.start("implementation")
        self.assert_parent(revision, "previous_verification", verified)
        self.assertNotIn("assessment", self.assignment(revision)["parents"])
        self.seal("implementation")
        review = self.seal("code_review", fields={"proposed_amendment": "Cover each cancellation cohort."})
        verified = self.seal("candidate_verification")
        gate = self.run["gate"]
        self.assertEqual(gate["choices"], ["deliver", "revise", "revise_design", "archive"])
        self.assertEqual(gate["proposedAmendment"], "Cover each cancellation cohort.")
        self.decide("revise_design", note="Cover a gap in the cancellation design",
                    criteria="Preserve cancellation semantics\nCover each cancellation cohort")
        decision = engine.load(self.root / "decisions" / (gate["token"] + ".json"))
        self.assertEqual(decision["previousCriteria"], [{"id": "G1-01", "statement": "Preserve cancellation semantics"}])
        self.assertEqual(decision["criteria"], "Preserve cancellation semantics\nCover each cancellation cohort")
        revised_design = self.start("design")
        self.assertEqual(self.assignment(revised_design)["criteria_ids"], ["G1-01", "G1-02"])
        self.assertNotIn("assessment", self.assignment(revised_design)["parents"])
        for alias, parent in {"previous_design": design, "previous_candidate": revision,
                              "previous_code_review": review, "previous_verification": verified}.items():
            self.assert_parent(revised_design, alias, parent)
        self.assertEqual(revised_design["session"], design["session"])
        self.seal("design")
        self.seal("design_review", rejected=True)
        self.assertEqual(self.run["phase"], "design")
        self.seal("design")
        self.seal("design_review")
        candidate = engine.git(repo, "rev-parse", "HEAD").decode().strip()
        fresh = self.start("implementation")
        self.assertNotEqual(fresh["session"], author["session"])
        base = engine.git(self.workspace, "rev-parse", "HEAD")
        self.assertEqual(engine.git(repo, "rev-parse", "HEAD"), base)
        self.assertEqual(engine.git(repo, "status", "--porcelain"), b"")
        self.assertEqual(engine.git(repo, "rev-parse", "refs/orca/candidates/" + candidate).strip().decode(), candidate)
        clone = self.pilot.work / "old-candidate"
        engine.checkout(clone, repo, candidate)
        self.assertEqual((clone / "item.py").read_text(), revision["id"])
        self.seal("implementation")
        self.seal("code_review", fields={"findings": [{
            "id": "S1", "severity": "suggestion", "trigger": "Long queues",
            "consequence": "Diagnostics omit queue length", "recheck": "Inspect the log",
        }]})
        verified = self.seal("candidate_verification")
        assessment = self.seal("assessment")
        self.assert_parent(assessment, "verification", verified)
        self.assertNotIn("delivery-summary.md", self.stage("candidate_verification")["artifacts"])
        self.decide("deliver")
        self.assertEqual(self.run["status"], "completed")
        self.distill("completed", "deliver")

    def test_second_business_rejection_sends_triage_and_its_report_to_the_author(self):
        self.initialize()
        self.approve_topic()
        for author_kind, review_kind in (("plan", "review"), ("design", "design_review"),
                                         ("implementation", "code_review")):
            with self.subTest(author=author_kind):
                verifications = []
                reviews = []
                for attempt in range(2):
                    author = self.seal(author_kind)
                    reviews.append(self.seal(review_kind, rejected=True))
                    if author_kind == "implementation":
                        verifications.append(self.seal("candidate_verification"))
                self.assertEqual(self.run["phase"], "deadlock_triage")
                triage = self.start("deadlock_triage")
                self.assertEqual((triage["provider"], triage["model"]), ("antigravity", "gemini-4-neon"))
                self.assertNotIn(triage["session"], (author["session"], reviews[-1]["session"]))
                self.assert_parent(triage, "subject", author)
                self.assert_parent(triage, "review", reviews[-1])
                self.assert_parent(triage, "previous_review", reviews[0])
                redesign = author_kind == "implementation"
                action = "revise_design" if redesign else "revise"
                if redesign:
                    self.assert_parent(triage, "verification", verifications[-1])
                self.seal("deadlock_triage", triage_action=action,
                          fields={"proposed_amendment": "Define the cancellation cohort."})
                gate = self.run["gate"]
                self.assertEqual(gate["id"], "review_budget")
                self.assertEqual(gate["choices"], ["revise", "revise_design", "amend_criteria", "stop"]
                                 if redesign else ["revise", "amend_criteria", "stop"])
                self.assertEqual(gate["summary"], "The cancellation case remains open.")
                self.assertEqual((gate["recommendation"], gate["triageStageId"]), (action, triage["id"]))
                self.assertEqual(gate["proposedAmendment"], "Define the cancellation cohort.")
                if redesign:
                    with self.assertRaisesRegex(ValueError, "reason"):
                        self.decide("amend_criteria", criteria="Test cancellations")
                    self.decide("amend_criteria", note="Make cancellation coverage explicit",
                                criteria="Test cancellations\nVerify latency")
                else:
                    self.decide(action)
                revision = self.start(author_kind)
                self.assert_parent(revision, "triage", triage)
                if redesign:
                    self.assert_parent(revision, "previous_candidate", author)
                    self.assert_parent(revision, "previous_code_review", reviews[-1])
                    self.assert_parent(revision, "previous_verification", verifications[-1])
                    self.assertEqual(self.assignment(revision)["criteria_ids"], ["G1-01", "G1-02"])
                    candidate = self.seal("implementation")
                    review = self.seal("code_review", rejected=True)
                    verified = self.seal("candidate_verification")
                    next_triage = self.seal("deadlock_triage", triage_action=action)
                    self.decide(action)
                    next_design = self.start("design")
                    for alias, parent in (("triage", next_triage), ("previous_candidate", candidate),
                                          ("previous_code_review", review), ("previous_verification", verified)):
                        self.assert_parent(next_design, alias, parent)
                    self.seal("design")
                    self.seal("design_review", rejected=True)
                    self.assertNotIn("triage", self.assignment(self.start("design"))["parents"])
                    self.seal("design")
                    self.seal("design_review")
                else:
                    self.seal(author_kind)
                    self.seal(review_kind)
                if author_kind == "plan":
                    self.measure()
                    self.decide("develop")
        self.assertEqual(self.run["phase"], "implementation")

    def test_legacy_locked_roles_fall_back_to_review_budget(self):
        with patch.dict(engine.ROLES):
            del engine.ROLES["deadlock_triage"]
            self.initialize(legacy=True)
        self.approve_topic()
        for _ in range(2):
            self.seal("plan")
            review = self.seal("review", rejected=True)
        self.assertNotIn("deadlock-triage", self.pilot.lock()["roles"])
        self.assertEqual(self.run["gate"]["id"], "review_budget")
        self.assertNotIn("triageStageId", self.run["gate"])
        self.assertFalse(any(row["role"] == "deadlock_triage" for row in self.run["stages"]))
        with closing(sqlite3.connect(self.root / "workflow.sqlite")) as db, db:
            state = json.loads(db.execute("select body from workflow").fetchone()[0])
            state["returnTo"] = ["plan", review["id"]]
            db.execute("update workflow set body=?", (json.dumps(state),))
        self.decide("revise")
        self.assert_parent(self.start("plan"), "previous_review", review)

    def check_design_packet_and_arbiter(self, route):
        (self.workspace / "binary.dat").write_bytes(b"abc\x00def")
        (self.workspace / "oversize.py").write_bytes(b"x" * (64 * 1024 + 1))
        (self.workspace / "other file.py").write_bytes(b"from commit")
        engine.git(self.workspace, "add", ".")
        engine.git(self.workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                   "commit", "-qm", "Source references")
        sha = engine.git(self.workspace, "rev-parse", "HEAD").decode().strip()
        self.initialize()
        self.approve_topic(
            research="Check item.py:12, `binary.dat`, oversize.py#L42 and `missing.py`.",
            codebase_report="The local call site is in `other file.py#L10-L20`.",
        )
        self.seal("plan")
        self.seal("review")
        self.measure()
        (self.root / "strict-pair.json").write_text("{}")
        with patch.object(strict_pair, "preflight", return_value={"attested": True}):
            self.decide("develop", designRoute=route, commit=sha, repository=str(self.workspace))
        (self.workspace / "item.py").write_text("uncommitted edit")
        gemini = self.seal("gemini_draft", draft="Use a fixed request size.", attachment=b"A observation")
        self.assertFalse(any(row["role"] == "design_arbiter" for row in self.run["stages"]))
        opus = self.seal("opus_draft", draft="Use a realistic workload.", attachment=b"B observation")
        first, second = [tree_files(self.job(row) / "inputs/neutral") for row in (gemini, opus)]
        self.assertEqual(first, second)
        self.assertEqual(first["source-tree.txt"], b"binary.dat\nitem.py\nother file.py\noversize.py\n")
        self.assertEqual(json.loads(first["source-manifest.json"]), {
            "commit": sha, "files": ["item.py", "other file.py"], "omitted": ["binary.dat", "oversize.py"],
        })
        for name in ("item.py", "other file.py"):
            self.assertEqual(first["source/" + name], engine.git(self.workspace, "show", sha + ":" + name))
        state = self.state()
        a, b = [engine.stage_by_id(state, row["id"]) for row in (gemini, opus)]
        self.assertEqual(a["packetSha"], b["packetSha"])
        pair = engine.load(self.root / "pairs" / (a["pair"] + ".json"))
        self.assertEqual(pair["packetSha"], a["packetSha"])
        for draft in (gemini, opus):
            inputs = self.job(draft) / "inputs"
            self.assertFalse((inputs / "baseline_analysis").exists())
            self.assertNotIn(str(self.workspace), (inputs / "decisions.json").read_text())
        arbiter = self.start("design_arbiter")
        self.assertEqual((arbiter["model"], arbiter["provider"]), ("gpt-6.2-astra", "codex"))
        job = self.job(arbiter)
        assignment = self.assignment(arbiter)
        self.assertEqual(assignment["blind_proposals"]["target_phase"], "design")
        self.assertEqual(assignment["blind_proposals"]["pair"], a["pair"])
        mounted = tree_files(job / "inputs")
        for name, body in [*mounted.items(), ("assignment.json", (job / "assignment.json").read_bytes()),
                           ("prompt", self.pilot.spec_file(arbiter["id"]).with_suffix(".txt").read_bytes())]:
            for marker in (b"gemini_draft", b"opus_draft", a["session"].encode(), b["session"].encode()):
                self.assertNotIn(marker, name.encode() + body)
        order = [gemini, opus] if int(digest(a["pair"].encode())[0], 16) % 2 == 0 else [opus, gemini]
        for slot, row in zip(("proposal_a", "proposal_b"), order):
            self.assertEqual(pair["blindSlots"][slot], row["id"])
            for name in ("report.md", "proof/observation.txt"):
                original = self.pilot.store / "stages" / row["id"] / "files" / name
                self.assertEqual(mounted[f"{slot}/{name}"], original.read_bytes())
            self.assertNotIn(f"{slot}/handoff.json", mounted)
            self.assertNotIn(f"{slot}/evidence.json", mounted)
            self.assertEqual(assignment["blind_proposals"][slot + "_sha256"], digest(mounted[f"{slot}/report.md"]))
        for fields, error in (({"target_phase": "plan"}, "assigned target"),
                              ({"preferred": "tie"}, "preferred"),
                              ({"adopted_from_b": []}, "adopted_from_b"),
                              ({"key_divergences": [" "]}, "key_divergences"),
                              ({"rationale": "x" * 4001}, "rationale")):
            self.native.finish(self.pilot, arbiter, fields=fields)
            with self.assertRaisesRegex(ValueError, error):
                development.validate(assignment, job / "out", self.native.status(arbiter["id"]), self.pilot.store)
        self.seal("design_arbiter")
        state = self.state()
        wrong_arbiter = {**engine.stage_by_id(state, arbiter["id"]), "session": a["session"]}
        with self.assertRaisesRegex(ValueError, "session distinct"):
            engine.finish_phase(self.root, state, [wrong_arbiter])
        design = self.start("design")
        self.assert_parent(design, "arbiter", arbiter)
        self.assert_parent(design, "gemini_draft", gemini)
        self.assert_parent(design, "opus_draft", opus)
        inputs = self.job(design) / "inputs"
        self.assertEqual(engine.load(inputs / "arbiter-unblinding.json"), pair["blindSlots"])
        self.assertTrue((inputs / "arbiter/report.md").is_file())

    def test_dual_design_snapshot_and_anonymous_arbitration(self):
        self.check_design_packet_and_arbiter("dual")

    def test_strict_design_snapshot_and_anonymous_arbitration(self):
        self.check_design_packet_and_arbiter("strict")

    def test_replan_advances_approved_plan_and_reviews_the_returned_version(self):
        self.initialize(designRoute="dual")
        self.approve_topic()
        self.seal("gemini_draft")
        self.seal("opus_draft")
        arbiter = self.seal("design_arbiter")
        for alias in ("codebase", "external"):
            self.assert_parent(arbiter, alias, self.stage("research_" + alias))
        first = self.start("plan")
        self.assert_parent(first, "arbiter", arbiter)
        self.assertTrue((self.job(first) / "inputs/arbiter-unblinding.json").is_file())
        self.seal("plan")
        review = self.seal("review")
        baseline = self.seal("baseline")
        replication = self.seal("replication")
        self.assertEqual(self.run["phase"], "baseline_analysis")
        analysis = self.start("baseline_analysis")
        self.assertEqual(analysis["model"], "gpt-6.2-astra")
        job = self.job(analysis)
        self.assertEqual((job / "inputs/baseline-comparison.md").read_bytes(),
                         (self.root / "comparisons" / (replication["id"] + ".md")).read_bytes())
        for fields, error in (({"reproducibility": "likely"}, "reproducibility"),
                              ({"recommendation": "archive"}, "recommendation"),
                              ({"summary": " "}, "summary")):
            self.native.finish(self.pilot, analysis, fields=fields)
            with self.assertRaisesRegex(ValueError, error):
                development.validate(self.assignment(analysis), job / "out", self.native.status(analysis["id"]), self.pilot.store)
        self.native.finish(self.pilot, analysis)
        for measured in (baseline, replication):
            with self.assertRaisesRegex(ValueError, "independent session"):
                development.validate(self.assignment(analysis), job / "out",
                                     {**self.native.status(analysis["id"]), "session": measured["session"]}, self.pilot.store)
        self.seal("baseline_analysis")
        advice = {k: self.run["gate"][k] for k in ("summary", "recommendation", "analysisStageId")}
        self.assertEqual(advice, {"summary": "The longest cohort needs a fixed arrival rate.",
                                  "recommendation": "replan_baseline", "analysisStageId": analysis["id"]})
        self.assertEqual(self.run["gate"]["choices"], ["develop", "replan_baseline", "amend_criteria", "supplement", "stop"])
        self.decide("supplement", note="Compare the longest cohort")
        followup = self.start("baseline_analysis")
        self.assert_parent(followup, "previous_analysis", analysis)
        self.assertEqual(self.assignment(followup)["continue_from"], "previous_analysis")
        self.assertEqual(followup["session"], analysis["session"])
        self.assertEqual(followup["model"], analysis["model"])
        self.assertEqual((self.job(followup) / "inputs/user-reply.md").read_text(), "Compare the longest cohort")
        self.assertEqual((self.job(followup) / "inputs/previous_analysis/report.md").read_bytes(),
                         (self.job(analysis) / "out/report.md").read_bytes())
        self.seal("baseline_analysis", fields={"summary": "The longest cohort should be checked at fixed load.",
                                               "recommendation": "develop"})
        self.assertEqual({k: self.run["gate"][k] for k in advice},
                         {"summary": "The longest cohort should be checked at fixed load.",
                          "recommendation": "develop", "analysisStageId": followup["id"]})
        with self.assertRaisesRegex(ValueError, "specify the requested changes"):
            self.decide("replan_baseline", note="   ")
        self.decide("replan_baseline", note="Fix the arrival rate")
        revised = self.start("plan")
        for alias, parent in (("previous_plan", first), ("previous_review", review),
                              ("baseline", baseline), ("replication", replication),
                              ("baseline_analysis", followup)):
            self.assert_parent(revised, alias, parent)
        spec = self.assignment(revised)
        self.assertEqual(spec["continue_from"], "previous_plan")
        self.assertNotIn("supplement", spec["parents"])
        missing_replication = {**spec, "parents": {k: v for k, v in spec["parents"].items() if k != "replication"}}
        with self.assertRaisesRegex(ValueError, "approved plan revision requires baseline and replication"):
            admission.preflight(self.pilot.store, missing_replication)
        self.assertEqual(revised["session"], first["session"])
        self.seal("plan")
        store = self.pilot.store
        def head():
            return [ref["stage"] for ref in plan_head.chain(store, plan_head.load_anchor(store))]
        self.assertEqual(head(), [first["id"], revised["id"]])
        rejected = self.seal("review", rejected=True)
        self.assert_parent(rejected, "plan", revised)
        self.assertEqual(rejected["session"], review["session"])
        corrected = self.start("plan")
        self.assert_parent(corrected, "previous_review", rejected)
        self.assertTrue({"baseline", "replication", "baseline_analysis", "supplement"}.isdisjoint(self.assignment(corrected)["parents"]))
        self.seal("plan")
        approved = self.seal("review")
        self.measure()
        self.assertEqual(head(), [first["id"], revised["id"], corrected["id"]])
        for row in (approved, self.stage("baseline"), self.stage("replication"), self.stage("baseline_analysis")):
            self.assert_parent(row, "plan", corrected)
        self.assertNotEqual(self.run["gate"]["analysisStageId"], analysis["id"])
        self.decide("develop", designRoute="single")
        self.assert_parent(self.start("design"), "baseline_analysis", self.stage("baseline_analysis"))

    def test_legacy_locked_roles_keep_direct_synthesis_and_old_g2(self):
        with patch.dict(engine.ROLES):
            for kind in ("design_arbiter", "baseline_analysis", "research_codebase", "research_external", "meta_review"):
                del engine.ROLES[kind]
            self.initialize(legacy=True, designRoute="dual")
        self.approve_topic()
        gemini = self.seal("gemini_draft")
        opus = self.seal("opus_draft")
        plan = self.seal("plan")
        self.assert_parent(plan, "gemini_draft", gemini)
        self.assert_parent(plan, "opus_draft", opus)
        self.assertNotIn("arbiter", self.assignment(plan)["parents"])
        self.seal("review")
        self.measure()
        self.assertEqual(self.run["gate"]["choices"], ["develop", "supplement", "stop"])
        self.decide("supplement", note="Check the longest cohort")
        self.seal("supplement")
        self.assertNotIn("summary", self.run["gate"])
        self.decide("develop", designRoute="single")
        self.assertEqual(self.assignment(self.seal("design"))["evidence_required"], [])
        self.assertNotIn("smoke-log.json", self.assignment(self.seal("design_review"))["files"])
        self.assertNotIn("research_codebase", [row["role"] for row in self.run["stages"]])

    def test_local_design_smoke_requires_evidence_and_keeps_base_checkout_clean(self):
        self.initialize()
        self.approve_topic()
        self.develop()
        design = self.start("design")
        job = self.job(design)
        base = engine.load(job / "inputs/checkout.json")
        checkout = Path(base["path"])
        self.assertEqual(checkout, self.pilot.work / "checkouts" / design["id"])
        self.assertEqual(engine.git(checkout, "rev-parse", "HEAD").decode().strip(), base["base"])
        self.native.finish(self.pilot, design)
        (job / "out/evidence.json").write_text('{"version":1,"items":[]}')
        self.advance()
        failure = self.pilot.control / "rejected" / design["id"] / "decision.json"
        self.assertIn("missing required evidence IDs: author-smoke", engine.load(failure)["reason"])
        repaired = self.start("design")
        self.native.finish(self.pilot, repaired)
        job = self.job(repaired)
        (job / "out/verify.py").write_text(VERIFY_SMOKE)
        base = engine.load(job / "inputs/checkout.json")

        def smoke(row, script):
            native = self.native.status(row["id"])
            directory = self.job(row)
            binding = engine.load(directory / "inputs/checkout.json")
            subprocess.run([sys.executable, "-B", script, "--mode", "smoke", "--facts", "inputs/facts",
                            "--out", "out/actual-smoke.json", *[x for k in ("run", "task", "dispatch")
                                                               for x in ("--" + k, native[k])]],
                           cwd=directory, env={**os.environ, "ORCA_SOURCE_ROOT": binding["path"]}, check=True)

        smoke(repaired, "out/verify.py")
        self.advance()
        reviewer = self.start("design_review")
        self.assertNotEqual(engine.load(self.job(reviewer) / "inputs/checkout.json")["path"], base["path"])
        self.native.finish(self.pilot, reviewer)
        smoke(reviewer, "inputs/design/verify.py")
        review_checkout = Path(self.assignment(reviewer)["checkout"]["path"])
        (review_checkout / "item.py").write_text("modified by smoke")
        self.advance()
        failure = self.pilot.control / "rejected" / reviewer["id"] / "decision.json"
        self.assertIn("smoke changed tracked base source", engine.load(failure)["reason"])
        self.seal("design_review")
        self.assertEqual(self.run["phase"], "implementation")
        self.assertEqual((self.workspace / "item.py").read_text(), "base")

    def test_ssh_design_smoke_collects_frozen_script_and_allows_review_return(self):
        target = {"destination": "fixture", "port": None, "python": sys.executable,
                  "workdir": str(self.root / "remote"), "source_root": str(self.workspace)}
        self.initialize(executionTarget=target)
        fetch_result = remote_experiment.fetch_result
        remote_checks = []

        def fetch(projection, target, identity, mode):
            spec = engine.load(projection / "assignment.json")
            if spec["kind"] in ("design", "design_review"):
                remote_checks.append(spec["kind"])
                return fetch_result(projection, target, identity, mode)
            out = self.pilot.work / "jobs" / spec["stage"] / "out"
            raw, receipt = (("remote-smoke.json", "remote-smoke-execution.json") if mode == "smoke"
                            else ("results.json", "remote-execution.json"))
            return (out / raw).read_bytes(), engine.load(out / receipt)

        def deliver(role):
            row = self.start(role)
            job = self.job(row)
            self.native.finish(self.pilot, row)
            spec = self.assignment(row)
            self.assertFalse((job / "inputs/checkout.json").exists())
            self.assertTrue((job / "remote_experiment.py").is_file())
            if role == "design":
                (job / "out/verify.py").write_text(VERIFY_SMOKE)
            for name in ("remote-smoke.json", "remote-smoke-execution.json"):
                (job / "out" / name).unlink()
            native = self.native.status(row["id"])
            identity = {key: native[key] for key in ("run", "task", "dispatch")}
            if role == "design_review":
                script = job / "inputs/design/verify.py"
                script.write_text("# different script")
                with self.assertRaisesRegex(ValueError, "script differs"):
                    remote_experiment.deliver(job, "smoke", identity, "smoke", 0)
                script.write_text(VERIFY_SMOKE)
            result = remote_experiment.deliver(job, "smoke", identity, "smoke", 15)
            self.assertEqual(result["source_base"], spec["source_base"])
            self.assertEqual(result["bench_sha256"], digest(VERIFY_SMOKE.encode()))
            self.assertEqual(result["plan_sha256"], spec["parents"].get("design", {}).get("sha256"))
            self.advance()
            receipt = engine.load(self.pilot.store / "stages" / row["id"] / "receipt.json")
            self.assertEqual(receipt["remote_execution"], result)
            return row

        with patch.object(remote_experiment, "fetch_result", side_effect=fetch), patch.object(
            remote_experiment, "ssh_argv", side_effect=lambda target, argv: argv,
        ):
            self.approve_topic()
            self.develop()
            (self.workspace / "item.py").write_text("uncommitted edit on the SSH source")
            deliver("design")
            reviewer = self.seal("design_review", rejected=True)
            self.assertFalse((self.pilot.store / "remote-verifications" / (reviewer["id"] + ".json")).exists())
            self.assertEqual(self.run["phase"], "design")
            design = deliver("design")
            approved = deliver("design_review")
            self.assert_parent(approved, "design", design)
        self.assertEqual(remote_checks, ["design", "design", "design_review"])
        self.assertEqual((self.workspace / "item.py").read_text(), "uncommitted edit on the SSH source")
        self.assertEqual(self.run["phase"], "implementation")


class ProposalRoute(unittest.TestCase):
    def test_pending_native_activity_uses_the_latest_bound_timestamp(self):
        session = "00000000-1111-2222-aaaa-333333333333"
        dispatch = {
            "id": "d", "taskId": "t", "runId": "r", "processIncarnation": "structured:" + session,
            "dispatchedAt": "2026-11-27T01:00:00Z", "updatedAt": "2026-11-27T09:20:00+08:00",
        }
        turn = {"task": "t", "dispatch": "d", "session": session, "endedAt": "2026-11-27T01:30:00Z",
                "kind": "waiting_worker_receipt"}

        def invoke(_command, *_args):
            return {"dispatch": dispatch, "turnReceipt": turn}

        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder)
            save(control / "run-meta.json", {"run": "r", "terminal": "t", "workspaceId": "w"})
            driver = NativeDriver(control, invoke)
            save(driver.file("stage", "start"), {"taskId": "t", "dispatchId": "d"})
            pending = driver.status("stage")
            self.assertEqual(pending["lastActivityAt"], 1795743000000)
            self.assertEqual(pending["wait"]["endedAt"], 1795743000000)
            turn["session"] = "wrong"
            pending = driver.status("stage")
            self.assertEqual(pending["lastActivityAt"], 1795742400000)
            self.assertNotIn("wait", pending)

    def test_follow_preserves_the_legacy_review_model(self):
        state = {"stages": [{"id": "legacy", "role": "code_review", "provider": "codex",
                             "model": "gpt-6.2-sol", "status": "sealed"}]}
        row = engine.enqueue(state, "code_review", follow="legacy")
        self.assertEqual((row["provider"], row["model"]), ("codex", "gpt-6.2-sol"))
        session = "00000000-1111-2222-aaaa-333333333333"

        def invoke(command, *args):
            if command == "send":
                self.assertEqual(args[args.index("--to") + 1], "dispatch:d1")
                return {"dispatchId": "d2", "taskId": "t2"}
            if command == "worker-show":
                return {"dispatch": {"id": "d2", "taskId": "t2", "runId": "r", "completedAt": "now",
                                     "processIncarnation": "structured:" + session, "followUpOf": "d1"},
                        "worker": {"startOptions": {"launch": {
                            "effective": {"agent": "codex", "model": "gpt-6.2-sol"}}}}}
            if command == "task-list":
                return {"tasks": [{"id": "t2", "status": "completed"}]}
            if command == "inbox":
                return {"messages": [{"id": "m", "type": "worker_done", "payload": {
                    "taskId": "t2", "dispatchId": "d2", "outcome": "succeeded"}}]}
            self.fail(command)

        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder)
            save(control / "run-meta.json", {"run": "r", "terminal": "t", "workspaceId": "w"})
            driver = NativeDriver(control, invoke)
            save(driver.file("legacy", "done"), {"task": "t1", "dispatch": "d1",
                 "native_status": "completed", "session": "orca_session_id:" + session,
                 "provider": "codex", "model": "gpt-6.2-sol"})
            prompt = control / "prompt.txt"
            prompt.write_text("Review the candidate again.")
            driver.dispatch(row["id"], "astra", prompt, [], follow="legacy")
            completed = driver.status(row["id"])
            self.assertEqual((completed["model"], completed["follow_up_of"]), ("gpt-6.2-sol", "d1"))

    def test_claude_alias_checks_the_selected_name_and_retains_the_reported_model(self):
        self.assertEqual(model_route({}, "opus"), ("claude", "claude-opus-5-5"))
        with self.assertRaises(ValueError):
            model_route({"opusProvider": "antigravity", "opusModel": "opus"}, "opus")
        with tempfile.TemporaryDirectory() as temporary:
            control = Path(temporary)
            save(
                control / "run-meta.json",
                {
                    "run": "r",
                    "terminal": "t",
                    "workspaceId": "w",
                    "opusProvider": "claude",
                    "opusModel": "opus",
                },
            )
            launch = {
                "requested": {"agent": "claude", "model": "opus"},
                "effective": {"agent": "claude", "model": "custom/account-mapping"},
            }

            def invoke(command, *args):
                if command == "worker-start":
                    self.assertEqual(args[args.index("--model") + 1], "opus")
                    return {"dispatchId": "d", "taskId": "t", "model": "opus"}
                if command == "worker-show":
                    return {
                        "dispatch": {
                            "id": "d",
                            "taskId": "t",
                            "runId": "r",
                            "completedAt": "now",
                            "assigneePaneKey": "structured-agent-session-00000000-1111-2222-aaaa-333333333333",
                        },
                        "worker": {"startOptions": {"launch": launch}},
                    }
                if command == "inbox":
                    return {
                        "messages": [
                            {
                                "id": "m",
                                "type": "worker_done",
                                "payload": {
                                    "taskId": "t",
                                    "dispatchId": "d",
                                    "outcome": "succeeded",
                                },
                            }
                        ]
                    }
                if command == "task-list":
                    return {"tasks": [{"id": "t", "status": "completed"}]}
                raise AssertionError(command)

            driver = NativeDriver(control, invoke)
            prompt = control / "prompt.txt"
            prompt.write_text("Independent design")
            driver.dispatch("draft", "opus", prompt, [])
            launch["requested"]["model"] = "other"
            with self.assertRaisesRegex(ValueError, "opus alias"):
                driver.status("draft")
            launch["requested"]["model"] = "opus"
            completed = driver.status("draft")
            self.assertEqual(
                (completed["provider"], completed["model"], completed["resolvedModel"]),
                ("claude", "opus", "custom/account-mapping"),
            )


class CandidateTransport(unittest.TestCase):
    def test_candidate_is_reconstructed_by_tree_and_collect_is_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            engine.git(source, "init", "-q")
            for value in ("baseline", "candidate"):
                (source / "behavior.txt").write_text(value)
                engine.git(source, "add", "behavior.txt")
                engine.git(
                    source,
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-qm",
                    value,
                )
            base = engine.git(source, "rev-parse", "HEAD^").decode().strip()
            sha = engine.git(source, "rev-parse", "HEAD").decode().strip()
            tree = engine.git(source, "rev-parse", "HEAD^{tree}").decode().strip()
            diff = engine.git(source, "diff", "--binary", "--full-index", base, sha)
            engine.git(source, "checkout", "--detach", base)
            job = root / "job"
            for name in ("out", "inputs/facts", "inputs/design", "inputs/candidate"):
                (job / name).mkdir(parents=True)
            target = {
                "destination": "fixture",
                "port": None,
                "python": sys.executable,
                "workdir": str(root / "remote"),
                "source_root": str(source),
            }
            (job / "inputs/execution-target.json").write_text(json.dumps(target))
            (job / "inputs/facts/brief").write_bytes(b"test")
            (job / "inputs/candidate/candidate.patch").write_bytes(diff)
            script = job / "inputs/design/verify.py"
            script.write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                "args=dict(zip(sys.argv[1::2],sys.argv[2::2]))\n"
                "source=Path(os.environ['ORCA_SOURCE_ROOT'])\n"
                "assert (source/'behavior.txt').read_text()=='candidate'\n"
                "Path(args['--out']).write_text(json.dumps(dict(mode='full',status='complete',"
                "candidate=os.environ['ORCA_CANDIDATE_SHA'],"
                "identity={k:args['--'+k] for k in ('run','task','dispatch')})))\n"
            )
            identity = {"run": "run", "task": "task", "dispatch": "dispatch"}
            spec = {
                "run": "run",
                "kind": "candidate_verification",
                "stage": "verify",
                "execution_facts_sha256": {"brief": digest(b"test")},
                "execution_target_sha256": digest(
                    (job / "inputs/execution-target.json").read_bytes()
                ),
                "execution_bench_sha256": digest(script.read_bytes()),
                "candidate": {
                    "commit": sha,
                    "base": base,
                    "tree": tree,
                    "patch_sha256": digest(diff),
                },
                "parents": {
                    k: {"sha256": "a" * 64}
                    for k in ("plan", "approval", "design", "design_approval")
                },
            }
            (job / "assignment.json").write_text(json.dumps(spec))
            # Replace only the network hop. The controller, transmitted runner, detached process and Git are real.
            with patch.object(
                remote_experiment, "ssh_argv", side_effect=lambda target, argv: argv
            ):
                first = remote_experiment.deliver(job, "run", identity, "full", 15)
                again = remote_experiment.deliver(job, "run", identity, "full", 15)
                raw, receipt = remote_experiment.fetch_result(job, target, identity)
                self.assertEqual(first, again)
                self.assertEqual(receipt, again)
                self.assertEqual(json.loads(raw)["candidate"], sha)
                self.assertEqual((source / "behavior.txt").read_text(), "baseline")
                (job / "inputs/candidate/candidate.patch").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "patch"):
                    remote_experiment.deliver(job, "run", identity, "full", 0)
                self.assertEqual(
                    len(list((root / "remote/.orca-vllm-experiments").iterdir())), 1
                )


if __name__ == "__main__":
    unittest.main()
