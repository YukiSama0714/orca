from pathlib import Path
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).resolve().parents[2] / "resources/ai-infra"
sys.path.insert(0, str(BUNDLE))
import engine
import remote_experiment
from native_driver import NativeDriver, model_route, save
from pilot import Pilot
from materials import digest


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

    def finish(self, p, row, decline=(), *, draft=None, questions=None):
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
            (out / name).write_bytes(
                data if isinstance(data, bytes) else (json.dumps(data) + "\n").encode()
            )

        files = {}
        if kind == "facts" and questions is not None:
            hand["questions"] = questions
        if kind in ("design", "plan"):
            script = "import sys\n"
            write("bench.py" if kind == "plan" else "verify.py", script.encode())
            if kind == "plan":
                for ident in ("author-smoke", "command-check"):
                    write(
                        ident + ".json",
                        {"command": "-B bench.py --mode smoke", "rc": 0},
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
            if assignment["parents"].get("previous_" + kind):
                hand["resolutions"] = [
                    {"id": "issue1", "status": "closed", "reason": "observed evidence"}
                ]
            if kind == "review":
                write(
                    "smoke-log.json",
                    {"status": "passed", "command": "bench.py --mode smoke", "rc": 0},
                )
                files["reviewer-smoke"] = "smoke-log.json"
        if kind in ("plan", "design", "implementation") and any(
            k.startswith("previous_") and "review" in k for k in assignment["parents"]
        ):
            hand["responses"] = [{"id": "issue1", "response": "added test"}]
        if kind in ("baseline", "replication"):
            write(
                "results.json",
                {
                    "identity": {
                        "run": assignment["run"],
                        "task": task,
                        "dispatch": dispatch,
                    },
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
                hand["verdict"] = "passed"
                hand["criterion_results"] = [
                    {
                        "id": i,
                        "status": "met",
                        "observation": "fixture record",
                        "evidence_id": "verification-log",
                    }
                    for i in assignment["criteria_ids"]
                ]
                write("verification.json", {"command": "python fixture.py", "rc": 0})
                files["verification-log"] = "verification.json"
        write("handoff.json", hand)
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
        report = "Stage " + kind + "\n" + "\n".join(
            f'[{k}]({v} "evidence:{k}")' for k, v in files.items()
        )
        (out / "report.md").write_text(report if draft is None else draft)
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
                [row["role"] for row in run["stages"]], ["facts", "facts", "research"]
            )
            recipient = pilot.work / "jobs" / run["stages"][-1]["id"] / "inputs"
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
                r = next(r for r in s["stages"] if r["role"] == "assessment")
                self.assertIn(
                    "assessment",
                    engine.operate(
                        root, "artifact", {"stageId": r["id"], "name": "report.md"}
                    )["text"],
                )
                self.assertEqual(len(s["stages"]), 24)


class ProposalRoute(unittest.TestCase):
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
