import base64
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).resolve().parents[2] / "resources/ai-infra"
sys.path.insert(0, str(BUNDLE))
import engine
import admission
import baseline_snapshot
import comparison
import development
import evidence
import experiment_ledger
import plan_head
import remote_experiment
import review_verdict
import stage_catalog
import strict_pair
from native_driver import NativeDriver, NotSent, model_route, save
from pilot import Pilot, has_capability
from materials import digest, tree_files

if os.name == "posix":
    import remote_worker

PRE_REV6_CAPABILITIES = [
    "amend_criteria", "baseline_analysis", "baseline_analysis_followup", "deadlock_triage",
    "design_arbiter", "design_smoke", "direct_g3_on_clean_pass", "direct_scout_metrics",
    "meta_review", "optional_text_evidence", "parallel_research", "single_workflow_copy",
]
REV6_CAPABILITIES = ["reference_guides", "review_proof_basis", "experiment_ledger", "arbiter_pick_graft"]
LEDGER_PREVIEW = {"stageId": "__run__", "name": "experiments.tsv"}
SMOKE_COMMAND = "python script.py --mode smoke"


class VariantComparison(unittest.TestCase):
    def test_vllm_pareto_uses_independent_complete_workloads_and_verified_criteria(self):
        def raw(value, *, protocol="closed", workload="decode", direction="higher_is_better", short=False):
            measurements = [dict(metric="TT|F* [link]<tag>\t\u2028_", cohort="one",
                                 unit="tokens/s", statistic="mean", value=value, direction=direction)]
            if not short:
                measurements.extend([
                    dict(metric="negative baseline", cohort="one", unit="ms", statistic="p99", value=-2 if value == 1 else -1),
                    dict(metric="zero baseline", cohort="one", unit="ns", statistic="mean", value=0 if value == 1 else 10),
                    dict(metric="overflow", cohort="one", unit="ns", statistic="mean", value=1e-300 if value == 1 else 1e300),
                ])
            return engine.encoded({"measurements": measurements, "workload": workload,
                                   **({"protocol": protocol} if protocol is not None else {})})

        criteria = "a" * 64
        info = {"baseline_ref": {"stage": "s007-baseline"}, "baseline_family_key": "a" * 64,
                "baseline_criteria_sha256": criteria}

        def variant(label, body, **kwargs):
            return {"label": label, "raw_bytes": body, "verdict": "passed", "criteria_sha256": criteria, **kwargs}

        variants = [
            variant("winner", raw(3)), variant("dominated", raw(2)), variant("changed protocol", raw(5, protocol="open")),
            variant("missing protocol", raw(6, protocol=None)), variant("direction drift", raw(5, direction="lower_is_better")),
            {**variant("amended", raw(4)), "criteria_sha256": "b" * 64},
            {**variant("unknown", raw(7), unknown_reasons=["local_unfingerprinted"]), "criteria_sha256": None},
            variant("short but complete", raw(0, short=True)), variant("baseline regression", raw(0.5)),
        ]
        report = comparison.compare_variants(info, raw(1), variants)
        frontier = report.split("## Pareto frontier\n")[1].split("\n\n")[0]
        self.assertEqual(frontier, "- winner")
        self.assertIn("baseline regression — TT", report)
        self.assertIn("changed protocol — workload\\_protocol\\_mismatch", report)
        self.assertIn("missing protocol — workload\\_protocol\\_incomplete", report)
        self.assertIn("direction drift — baseline\\_directed\\_metrics", report)
        self.assertIn("| amended | passed | amended |", report)
        self.assertIn("| unknown | passed | unknown | local\\_unfingerprinted |", report)
        self.assertIn("10 (Δ +10 / n/a%)", report)
        self.assertIn("-1 (Δ +1 / +50.00%)", report)
        self.assertIn("1e+300 (Δ +1e+300 / n/a%)", report)
        self.assertIn(r"TT\|F\* \[link\]\<tag\> \_", report)
        for malformed in (b"{", b"[]", b'{"measurements":[{"value":true}]}'):
            outcome = comparison.parse_vllm_variant_measurements(malformed)
            self.assertEqual((len(outcome), outcome[:4]), (5, ("non_standard", {}, {}, None)))

    def test_fcfs_workload_requires_six_interleaved_cells(self):
        data = {"source_sha256": {"queue.py": "a" * 64}, "semantics": {"case": "same"}, "mode": "full", "status": "complete",
                "cells": [{"n": n, "position": position, "pairs": [
                    {"a_ns": 100, "b_ns": i + n, "order": ("AB", "BA")[i % 2]} for i in range(15)]}
                    for n in (128, 4096) for position in ("head", "middle", "tail")]}
        status, cells = comparison.parse_fcfs_variant_cells(engine.encoded(data), expected_source_sha=data["source_sha256"])
        self.assertEqual((status, cells), ("ok", {
            (128, "head"): 135, (128, "middle"): 135, (128, "tail"): 135,
            (4096, "head"): 4103, (4096, "middle"): 4103, (4096, "tail"): 4103,
        }))
        self.assertEqual(comparison.parse_fcfs_variant_cells(engine.encoded(data), expected_semantics={"case": "other"}),
                         ("non_standard", {}))
        data["cells"][0]["pairs"][0]["order"] = "BA"
        self.assertEqual(comparison.parse_fcfs_variant_cells(engine.encoded(data)), ("non_standard", {}))

    def test_environment_comparability_requires_positive_evidence_on_both_sides(self):
        probes = {"cuda_visible_devices": {"status": "unset"}, "host_gpus": {"status": "ok", "gpus": []},
                  "packages": {"status": "ok", "items": {"torch": {"status": "not_installed"}}}}
        baseline = {"remote_execution": {"environment": {**probes, "source": {"kind": "checkout", "head": "a", "dirty": False}}}}
        candidate = {"remote_execution": {"environment": {**probes, "source": {"kind": "candidate", "candidate_base": "a",
                                                                                 "candidate_tree": "b"}}}}
        self.assertEqual(comparison.environment_comparability(baseline, candidate)[1:], ([], []))
        del candidate["remote_execution"]["environment"]["host_gpus"]
        self.assertEqual(comparison.environment_comparability(baseline, candidate)[1:], ([], ["unavailable:host_gpus"]))
        self.assertEqual(comparison.environment_comparability({}, {})[1:], ([], ["local_unfingerprinted"]))


def finding(**fields):
    row = dict(id="issue1", severity="blocker", trigger="long requests", consequence="missing latency", recheck="add test")
    row.update(fields)
    return row


def execution_proof(**fields):
    proof = dict(command=SMOKE_COMMAND, exit_code=2, observed="The required option is missing.", evidence_id="reviewer-smoke")
    proof.update(fields)
    return finding(basis="executed", proof=proof)


def strict_config():
    return {
        "version": 1,
        **{
            slot: {
                "destination": slot,
                "profile": f"/home/{slot}/profile",
                "workdir": f"/home/{slot}/work",
                "launcher": "/usr/local/bin/orca",
                "workspaceId": "workspace",
                "runId": f"run-{slot}",
                "terminal": f"terminal-{slot}",
                "canaryMessageId": f"canary-{slot}",
                "canaryBodySha256": digest(slot.encode()),
            }
            for slot in ("gemini", "opus")
        },
    }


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
    def test_environment_comparison_distinguishes_observations_from_failed_probes(self):
        left = {"remote_execution": {"environment": {
            "cuda_visible_devices": {"status": "unset"},
            "host_gpus": {"status": "unavailable"},
            "packages": {"status": "ok", "items": {"torch": {"status": "not_installed"}}},
            "source": {"kind": "unavailable"},
        }}}
        right = {"remote_execution": {"environment": {
            "cuda_visible_devices": {"status": "set", "value": ""},
            "host_gpus": {"status": "ok", "gpus": [["GPU-1"]]},
            "packages": {"status": "ok", "items": {"torch": {"status": "installed", "version": "1|x\t`tag`\x00"}}},
            "source": {"kind": "candidate", "candidate_base": "b" * 40, "candidate_tree": "c" * 40},
        }}}
        lines, drift = comparison.environment_note(left, right, compare_candidate_base=True)
        self.assertEqual(drift, ["cuda_visible_devices", "packages.torch"])
        note = "\n".join(lines)
        self.assertIn('set("")', note)
        self.assertIn(r"1\|x \`tag\`", note)
        self.assertNotIn("\t", note)
        self.assertNotIn("\x00", note)
        left["remote_execution"]["environment"]["packages"] = {"status": "unavailable"}
        left["remote_execution"]["environment"]["cuda_visible_devices"] = {"status": "unavailable"}
        self.assertEqual(comparison.environment_note(left, right, compare_candidate_base=True)[1], [])

    def test_legacy_smoke_preserves_observed_commands_under_not_run(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            smoke = root / "smoke-log.json"
            smoke.write_bytes(engine.encoded({"status": "not_run", "reason": "unavailable",
                                              "commands": [{"command": SMOKE_COMMAND, "rc": 0}]}))
            item = {"path": smoke.name}
            evidence.check_smoke(root, item, "approved")
            evidence.check_smoke(root, item, "changes_requested")
            self.assertEqual(evidence.observed_smoke_commands(root, item), ())

    def test_review_findings_bind_proof_and_preserve_historic_ids(self):
        executed = execution_proof()
        missing_evidence = execution_proof()
        del missing_evidence["proof"]["evidence_id"]
        cases = (
            (finding(), "needs an executed or static_contradiction"),
            (finding(basis="unverified"), "unverified findings cannot be blockers"),
            (missing_evidence, "frozen evidence_id"),
            (execution_proof(evidence_id=""), "frozen evidence_id"),
            (execution_proof(evidence_id="unknown"), "frozen evidence_id"),
            (execution_proof(exit_code=True), "integer exit_code"),
            (finding(basis="static_contradiction", proof={"location": " "}), "nonblank location"),
            (finding(severity="suggestion", basis="unverified", proof={}), "without a verified basis"),
        )
        for row, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                review_verdict.blocker_states({"findings": [row], "verdict": "changes_requested"}, {},
                                              require_basis=True, evidence_ids={"reviewer-smoke"})
        for prior, status in (("open", "still_open"), ("closed", "reopened")):
            hand = {"findings": [executed], "verdict": "changes_requested", "resolutions": [
                {"id": "issue1", "status": status, "reason": "reproduced on the current version"},
            ]}
            kwargs = dict(require_basis=True, evidence_ids={"reviewer-smoke"},
                          evidence_commands={"reviewer-smoke": ((SMOKE_COMMAND, 2),)})
            self.assertEqual(review_verdict.blocker_states(hand, {"issue1": prior}, **kwargs), {"issue1": "open"})
            with self.assertRaisesRegex(ValueError, "needs an executed or static_contradiction"):
                review_verdict.blocker_states({**hand, "findings": [finding()]}, {"issue1": prior}, **kwargs)
        closed = {"findings": [], "verdict": "approved", "resolutions": [
            {"id": "issue1", "status": "closed", "reason": "fixed"},
        ]}
        self.assertEqual(review_verdict.blocker_states(closed, {"issue1": "open"}, require_basis=True), {"issue1": "closed"})
        with self.assertRaisesRegex(ValueError, "already identifies a blocker"):
            review_verdict.blocker_states({**closed, "findings": [finding(severity="suggestion")]},
                                          {"issue1": "open"}, require_basis=True)
        self.assertEqual(review_verdict.blocker_states({"findings": [finding(proof=False)],
                                                        "verdict": "changes_requested"}, {}), {"issue1": "open"})

    def test_comparison_summary_uses_only_matching_observations(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Path(folder)
            pilot = type("Fixture", (), {"store": store})()

            def seal(stage, readings):
                raw = engine.encoded({"measurements": [
                    dict(metric="latency", cohort=label, unit="ms", statistic="p99", value=value)
                    for label, value in readings.items()
                ]})
                job = store / "stages" / stage
                (job / "files").mkdir(parents=True, exist_ok=True)
                (job / "files/results.json").write_bytes(raw)
                receipt = engine.encoded({"files": {"results.json": digest(raw)}})
                (job / "receipt.json").write_bytes(receipt)
                return {"id": stage, "sha256": digest(receipt)}

            for left, right, expected in (
                ({}, {}, "no comparable observations"),
                ({"small": 10}, {"large": 12}, "no comparable observations"),
                ({"small": 0}, {"small": 12}, "1 matched observations; relative change unavailable (zero baseline)"),
                ({"small": 10, "warmup": 0, "large": 20}, {"small": 8, "warmup": 0},
                 "2 matched observations; max relative delta 20.00%; 1 zero-baseline observations excluded; 1 observations missing a peer"),
            ):
                with self.subTest(left=left, right=right):
                    self.assertEqual(comparison.summarize_comparison(pilot, seal("left", left), seal("right", right)), expected)

    def test_ledger_cells_normalize_redact_and_escape_in_that_order(self):
        stage = "s123-gemini_draft"
        state = {"stages": [{"id": stage, "role": "gemini_draft", "pair": "pair-one", "session": stage + "-session"}],
                 "publishedPairs": {"published-pair": "unused"}}
        base = dict(ts="  time\r\nnext ", kind="test\x7f", commit=" abc\x01 ", evidence=" report.md\t link ")
        for index, prefix in enumerate("=+-@"):
            token = "gate-" + ("a" * 30) + str(index)
            experiment_ledger.record_entry(state, dict(base, stage=token, verdict=f" \t{prefix}{stage}-session ",
                                     summary=f"\t{prefix} {stage} {stage[:4]}\x00{stage[4:]} pair-one published-pair\r\n row\x02"))
            self.assertEqual(state["ledger"][-1], dict(ts="time next", stage=token, kind="test", commit="abc",
                             verdict=f"'{prefix}[redacted]", summary=f"'{prefix} [redacted] [redacted] [redacted] [redacted] row",
                             evidence="report.md link"))
        original = experiment_ledger.read_ledger_bytes(state)
        self.assertEqual(original.splitlines()[0], b"ts\tstage\tkind\tcommit\tverdict\tsummary\tevidence")
        self.assertEqual(len(original.splitlines()), 5)
        state["ledger"][0]["summary"] = "tampered"
        with self.assertRaisesRegex(ValueError, "integrity mismatch"):
            experiment_ledger.read_ledger_bytes(state)
        with self.assertRaisesRegex(ValueError, "integrity mismatch"):
            experiment_ledger.prepare_entry(state, dict(base, stage="new", verdict="ok", summary="new"))
        with self.assertRaisesRegex(ValueError, "empty experiment ledger cannot carry a digest"):
            experiment_ledger.read_ledger_bytes({"ledger": [], "ledgerSha": "bad"})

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

    def test_opus_provider_routes_and_swarm_flag(self):
        self.assertEqual(stage_catalog.model_route({}, "opus"), ("claude", "claude-opus-5-5"))
        self.assertEqual(stage_catalog.model_route({"opusProvider": "claude", "opusModel": "opus"}, "opus"),
                         ("claude", "opus"))
        self.assertEqual(stage_catalog.model_route({"opusProvider": "antigravity"}, "opus"),
                         ("antigravity", "claude-opus-5-5"))
        self.assertEqual(stage_catalog.model_route({"opusProvider": "antigravity_swarm"}, "opus"),
                         ("antigravity", "gemini-4-neon"))
        self.assertEqual(stage_catalog.model_route({"opusProvider": "antigravity_gemini"}, "opus"),
                         ("antigravity", "gemini-4-neon"))
        self.assertEqual(stage_catalog.model_route({"opusProvider": "codex"}, "opus"),
                         ("codex", "gpt-6.2-astra"))
        self.assertTrue(stage_catalog.design_swarm_enabled({"opusProvider": "antigravity_swarm"}))
        self.assertEqual(stage_catalog.model_effort({"opusProvider": "antigravity_swarm"}, "opus"), "xhigh")
        self.assertIsNone(stage_catalog.model_effort({"opusProvider": "antigravity_swarm"}, "gemini"))
        for provider in ("claude", "antigravity", "antigravity_gemini", "codex"):
            self.assertFalse(stage_catalog.design_swarm_enabled({"opusProvider": provider}))
            self.assertIsNone(stage_catalog.model_effort({"opusProvider": provider}, "opus"))
        for bad in (
            {"opusProvider": "antigravity_swarm", "opusModel": "opus"},
            {"opusProvider": "codex", "opusModel": "claude-opus-5-5"},
            {"opusProvider": "unknown"},
        ):
            with self.assertRaises(ValueError):
                stage_catalog.model_route(bad, "opus")


class Recorder:
    def __init__(self):
        self.dispatched = {}
        self.completed = {}

    def dispatch(self, stage, route, prompt, dependencies, follow):
        if stage not in self.dispatched:
            self.dispatched[stage] = {
                "taskId": "task_" + stage,
                "dispatchId": "dispatch_" + stage,
                "route": route,
                "session": self.dispatched[follow]["session"]
                if follow
                else "session_" + stage,
                "follow": follow,
            }
        return self.dispatched[stage]

    def status(self, stage):
        return self.completed.get(stage, {"state": "pending"})

    def finish(self, p, row, decline=(), *, draft=None, questions=None, verification="passed",
               triage_action="revise", fields=None, attachment=None, smoke_log=None):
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
                blocker = finding()
                if assignment.get("review_proof_basis"):
                    blocker.update(basis="static_contradiction", proof={
                        "location": "report.md §2", "contradiction": "The required latency check is missing.",
                    })
                hand["findings"] = [blocker]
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
                    smoke_log if smoke_log is not None else (
                        {"status": "not_run", "reason": "Smoke is blocked by a missing assertion."}
                        if rejected else {"status": "passed", "command": SMOKE_COMMAND, "rc": 0}
                    ),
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
            if assignment.get("arbiter_pick_graft"):
                hand.update(base_proposal="proposal_a", rejected_points=[])
        if kind == "baseline_analysis":
            hand.update(reproducibility="noisy", recommendation="replan_baseline",
                        summary="The longest cohort needs a fixed arrival rate.")
        hand.update(fields or {})
        if remote and admission.remote_kind(kind, assignment.get("design_smoke")) and hand.get("verdict") not in (
            "changes_requested", "smoke_unavailable"
        ):
            smoke = kind in admission.SMOKE_AUTHORS or kind in admission.SMOKE_REVIEWERS
            raw_name = "remote-smoke.json" if smoke else "results.json"
            proof_name = "remote-smoke-execution.json" if smoke else "remote-execution.json"
            if smoke:
                write(raw_name, {"identity": identity, "mode": "smoke", "status": "complete"})
            target = engine.load(job / "inputs/execution-target.json")
            proof = dict(identity=identity, target_sha256=remote, host="fixture", machine="fixture",
                         python=target["python"], python_version="fixture",
                         source_root=target["source_root"], facts_sha256=assignment.get("execution_facts_sha256", {}),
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


class WorkflowEntry(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "run"
        workspace = self.root.parent / "project"
        workspace.mkdir()
        self.request = {
            "id": "entry", "workspace": str(workspace), "workspaceId": "workspace",
            "goal": "Review the baseline.", "runId": "entry_run", "terminal": "entry_terminal",
        }

    def test_skip_facts_starts_both_scouts_without_recalling_lessons(self):
        lessons = self.root.parent / "workspace-lessons" / (digest(b"workspace")[:16] + ".json")
        save(lessons, [{"runId": "prior_run", "lessons": ["A prior lesson."], "summary": "Prior run."}])
        brief = b" CPU only.\n"
        run = engine.operate(self.root, "create", {**self.request, "skipFacts": True, "facts": brief.decode()})
        self.assertEqual(run["phase"], "research")
        self.assertEqual([(row["role"], row["status"]) for row in run["stages"]],
                         [("research_codebase", "ready"), ("research_external", "ready")])
        pilot = Pilot(self.root)
        lock = pilot.lock()
        self.assertNotIn("factsConversation", lock["meta"])
        self.assertFalse((pilot.control / "roles/facts.md").exists())
        self.assertEqual(lock["facts"]["BRIEF.md"], digest(brief))
        self.assertEqual((self.root / "origin/facts/BRIEF.md").read_bytes(), brief)
        with patch.object(Pilot, "transport", return_value=Recorder()):
            for _ in run["stages"]:
                run = engine.operate(self.root, "advance", {})
        for row in run["stages"]:
            self.assertEqual(row["status"], "running")
            inputs = tree_files(pilot.work / "jobs" / row["id"] / "inputs")
            self.assertEqual(inputs["facts/BRIEF.md"], brief)
            self.assertNotIn("prior-lessons.md", inputs)

    def test_fcfs_skip_facts_freezes_its_protocol_before_research(self):
        run = engine.operate(self.root, "create", {
            **self.request, "template": "fcfs", "skipFacts": True, "facts": "Measure queue order.",
        })
        self.assertEqual(run["phase"], "research")
        self.assertEqual([(row["role"], row["status"]) for row in run["stages"]], [("research", "ready")])
        facts = tree_files(self.root / "origin/facts")
        manifest = json.loads(facts["provenance.json"])
        self.assertEqual(facts["BRIEF.md"], (
            f"Measure queue order.\nFCFS benchmark source commit {manifest['commit']}; GPU budget is zero."
        ).encode())
        self.assertEqual(facts["FCFS-CONTRACT.md"], (BUNDLE / "experiments/fcfs/contract.md").read_bytes())
        for name, file in manifest["files"].items():
            self.assertEqual(digest(facts["source/" + name]), file["sha256"])
        self.assertEqual(Pilot(self.root).lock()["facts"], {name: digest(raw) for name, raw in facts.items()})

    def assert_invalid_create_fields(self, root, request, phase):
        for key, values, expected in (
            ("skipFacts", (None, 0, 1, "false", "yes"), "skipFacts must be a boolean"),
            ("facts", (0, False, [], {}), "facts must be a string"),
        ):
            for value in values:
                with self.subTest(phase=phase, key=key, value=value), self.assertRaisesRegex(ValueError, expected):
                    engine.operate(root, "create", {**request, key: value})

    def test_create_replay_preserves_the_frozen_skip_facts_choice(self):
        for skip in (False, True):
            with self.subTest(skipFacts=skip):
                root = self.root.parent / f"run-{skip}"
                request = {**self.request, "id": f"entry-{skip}"}
                if skip:
                    request["skipFacts"] = True
                replay = {**request, "skipFacts": skip}
                changed = {**request, "skipFacts": not skip}
                self.assert_invalid_create_fields(root, request, "initial create")
                with patch.object(Pilot, "initialize", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                    engine.operate(root, "create", request)
                frozen = root / "origin/request.json"
                original_bytes = frozen.read_bytes()
                self.assertEqual(original_bytes, engine.encoded({
                    **request, "opusProvider": "claude", "template": "vllm", "designRoute": "single",
                }))
                self.assert_invalid_create_fields(root, replay, "interrupted initialization")
                with self.assertRaisesRegex(ValueError, "existing bytes differ"):
                    engine.operate(root, "create", changed)
                run = engine.operate(root, "create", replay)
                self.assertEqual(run["phase"], "research" if skip else "facts")
                self.assert_invalid_create_fields(root, replay, "completed initialization")
                self.assertEqual(engine.operate(root, "create", request), run)
                self.assertEqual(engine.operate(root, "create", replay), run)
                with self.assertRaisesRegex(ValueError, "Run already exists with a different request"):
                    engine.operate(root, "create", changed)
                self.assertEqual(frozen.read_bytes(), original_bytes)

    def test_skip_facts_blank_notes_use_the_placeholder(self):
        placeholder = b"No additional user-supplied facts."
        for index, (notes, expected) in enumerate((
            ({}, placeholder), ({"facts": None}, placeholder), ({"facts": ""}, placeholder),
            ({"facts": " \t\n"}, placeholder), ({"facts": "  CPU only. \n"}, b"  CPU only. \n"),
        )):
            with self.subTest(notes=notes):
                root = self.root.parent / f"notes-{index}"
                engine.operate(root, "create", {**self.request, "id": root.name, "skipFacts": True, **notes})
                self.assertEqual((root / "origin/facts/BRIEF.md").read_bytes(), expected)

    def test_legacy_whitespace_brief_resumes_byte_for_byte(self):
        brief = b" \t\n"
        request = {**self.request, "facts": brief.decode()}
        frozen = self.root / "origin/request.json"
        legacy_bytes = engine.encoded({
            **request, "opusProvider": "claude", "template": "vllm", "designRoute": "single",
        })
        frozen.parent.mkdir(parents=True)
        frozen.write_bytes(legacy_bytes)
        frozen_brief = frozen.parent / "facts/BRIEF.md"
        frozen_brief.parent.mkdir()
        frozen_brief.write_bytes(brief)
        run = engine.operate(self.root, "create", {**request, "skipFacts": False})
        self.assertEqual(run["phase"], "research")
        self.assertEqual(frozen.read_bytes(), legacy_bytes)
        self.assertEqual(frozen_brief.read_bytes(), brief)
        self.assertEqual(Pilot(self.root).lock()["facts"]["BRIEF.md"], digest(brief))

    def test_strict_input_validates_exact_config_bytes_without_ssh(self):
        config = strict_config()
        invalid_json = {"status": "invalid", "reasonCode": "invalid_json"}
        invalid_schema = {"status": "invalid", "reasonCode": "invalid_schema"}
        isolated_runner = (
            "import runpy, sys\n"
            "def forbid_subprocess(event, args):\n"
            "    if event == 'subprocess.Popen':\n"
            "        raise AssertionError('validation tried to start a subprocess')\n"
            "sys.addaudithook(forbid_subprocess)\n"
            "runpy.run_path(sys.argv.pop(1), run_name='__main__')\n"
        )
        for raw, expected in (
            (b"\xef\xbb\xbf" + engine.encoded(config), {"status": "ready"}),
            (engine.encoded({**config, "version": 1.0}), invalid_schema),
            (b'{"private": ', invalid_json),
            (b'{"private": "\xff"}', invalid_json),
            (b'{"version": 1}', invalid_schema),
        ):
            with self.subTest(raw=raw):
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", isolated_runner, str(BUNDLE / "strict_input.py"), "validate"],
                    input=json.dumps({"rawBase64": base64.b64encode(raw).decode()}),
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(json.loads(result.stdout), expected)
                self.assertEqual(result.stderr, "")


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

    def initialize(self, *, legacy=False, pre_rev6=False, **extra):
        self.run = engine.operate(self.root, "create", {
            "id": "infra-check", "workspaceId": "folder-x", "workspace": str(self.workspace),
            "goal": "Exercise candidate checks", "runId": "run_fixture", "terminal": "terminal_fixture",
            **extra,
        })
        self.pilot = Pilot(self.root)
        if legacy or pre_rev6:
            path = self.pilot.control / "input-lock.json"
            lock = engine.load(path)
            del lock["references"]
            if legacy:
                del lock["capabilities"]
            else:
                lock["capabilities"] = PRE_REV6_CAPABILITIES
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

    def write_state(self, state):
        with closing(sqlite3.connect(self.root / "workflow.sqlite")) as db, db:
            db.execute("update workflow set body=? where id=1", (json.dumps(state, ensure_ascii=False),))

    def ledger(self):
        return self.state()["ledger"]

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

    def approve_topic(self, research=None, *, codebase_report=None, criteria="Preserve cancellation semantics", **decision):
        self.seal("facts")
        self.decide("confirm")
        if self.run["stages"][-1]["role"] == "research_external":
            self.seal("research_codebase", draft=codebase_report)
            self.seal("research_external")
        if self.run["stages"][-1]["role"] == "research":
            self.seal("research", draft=research)
            research = None
        self.seal("metrics", draft=research)
        self.decide("approve", criteria=criteria, **decision)

    def test_status_reads_committed_state_during_a_live_rollback_writer(self):
        self.initialize()
        dbpath = self.root / "workflow.sqlite"
        journal = self.root / "workflow.sqlite-journal"
        with closing(sqlite3.connect(dbpath)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE workflow SET body='{}' WHERE id=1")
            self.assertTrue(journal.is_file())
            self.assertEqual(engine.operate(self.root, "status", {"allowUninitialized": True}), self.run)
            self.assertTrue(journal.is_file())

    @unittest.skipUnless(os.name == "posix" and os.getuid() != 0, "requires POSIX directory permissions")
    def test_hot_rollback_recovery_rejects_readonly_run_without_touching_bytes(self):
        self.initialize()
        dbpath = self.root / "workflow.sqlite"
        journal = self.root / "workflow.sqlite-journal"
        subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE TABLE payload (body BLOB)")
db.executemany("INSERT INTO payload VALUES (zeroblob(4096))", [()] * 100)
db.commit()
db.execute("PRAGMA cache_size=1")
db.execute("PRAGMA cache_spill=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE workflow SET body='{}' WHERE id=1")
db.execute("UPDATE payload SET body=randomblob(4096)")
os._exit(0)
""", str(dbpath)], check=True, timeout=10)
        self.assertEqual(journal.read_bytes()[:8], bytes.fromhex("d9d505f920a163d7"))
        before = (dbpath.read_bytes(), journal.read_bytes())
        self.assertEqual(engine.operate(self.root, "status", {"allowUninitialized": True}), {"needsRollback": True})
        self.assertEqual((dbpath.read_bytes(), journal.read_bytes()), before)
        self.root.chmod(0o500)
        try:
            with self.assertRaisesRegex(ValueError, "requires a writable directory"):
                engine.operate(self.root, "recover-status", {})
            self.assertEqual((dbpath.read_bytes(), journal.read_bytes()), before)
            with patch.object(sqlite3, "SQLITE_READONLY_ROLLBACK", None, create=True):
                with self.assertRaises(sqlite3.OperationalError):
                    engine.operate(self.root, "status", {"allowUninitialized": True})
        finally:
            self.root.chmod(0o700)
        self.assertEqual(engine.operate(self.root, "recover-status", {}), self.run)
        self.assertFalse(journal.exists())

    def test_status_recognizes_zero_row_and_rejects_linked_database_or_journal(self):
        self.root.mkdir()
        status = {"allowUninitialized": True}
        self.assertEqual(engine.operate(self.root, "status", status), {"uninitialized": True})
        dbpath = self.root / "workflow.sqlite"
        dbpath.touch()
        self.assertEqual(engine.operate(self.root, "status", status), {"uninitialized": True})
        with closing(sqlite3.connect(dbpath)) as db:
            db.execute("PRAGMA page_size=4096")
            db.execute(engine.WORKFLOW_TABLE)
        self.assertEqual(dbpath.stat().st_size, 8192)
        self.assertEqual(engine.operate(self.root, "status", status), {"uninitialized": True})
        self.assertEqual(engine.operate(self.root, "recover-status", {}), {"uninitialized": True})
        if os.name != "posix":
            return
        create = {"id": "infra-check", "workspace": str(self.workspace), "workspaceId": "folder-x",
                  "terminal": "terminal_fixture", "runId": "run_fixture", "goal": "Existing Run"}
        outside = self.root.parent / "external.sqlite"
        dbpath.replace(outside)
        dbpath.symlink_to(outside)
        actions = (("status", status), ("create", create), ("recover-status", {}))
        for action, request in actions:
            with self.assertRaisesRegex(ValueError, "symlink artifact: workflow.sqlite"):
                engine.operate(self.root, action, request)
        dbpath.unlink()
        outside.replace(dbpath)
        (self.root / "workflow.sqlite-journal").symlink_to(outside)
        for action, request in actions:
            with self.assertRaisesRegex(ValueError, "symlink artifact: workflow.sqlite-journal"):
                engine.operate(self.root, action, request)

    def test_status_reports_design_route_after_g1_switch(self):
        self.initialize(designRoute="single")
        self.assertEqual(engine.operate(self.root, "status", {})["designRoute"], "single")
        self.approve_topic(designRoute="strict")
        self.assertEqual(self.run["phase"], "isolation")
        self.assertEqual(engine.operate(self.root, "status", {})["designRoute"], "strict")

    def test_pause_preserves_active_stages_and_collects_the_original_receipt_on_resume(self):
        self.initialize()
        self.seal("facts")
        self.decide("confirm")
        scout = self.start("research_codebase")
        queued = self.stage("research_external")
        self.assertEqual(queued["status"], "ready")
        before = {**self.state(), "error": "Previous transient error"}
        self.write_state(before)

        paused = engine.operate(self.root, "pause", {})
        self.assertEqual(paused["status"], "paused")
        self.assertFalse(paused["canDistillLessons"])
        persisted = {**before, "status": "paused", "updatedAt": paused["updatedAt"]}
        self.assertEqual(self.state(), persisted)
        self.native.finish(self.pilot, scout)
        completion = self.native.status(scout["id"]).copy()
        receipt = self.pilot.store / "stages" / scout["id"] / "receipt.json"
        with patch.object(engine, "now", return_value="unexpected update"):
            for action in ("status", "pause", "advance", "collect"):
                self.assertEqual(engine.operate(self.root, action, {}), paused)
        self.assertEqual(self.state(), persisted)
        self.assertNotIn(queued["id"], self.native.dispatched)
        self.assertFalse(receipt.exists())
        self.assertEqual(self.native.status(scout["id"]), completion)

        resumed = engine.operate(self.root, "resume", {})
        self.assertEqual(resumed["status"], "running")
        expected = {**persisted, "status": "running", "updatedAt": resumed["updatedAt"]}
        del expected["error"]
        self.assertEqual(self.state(), expected)
        with patch.object(engine, "now", return_value="unexpected update"):
            self.assertEqual(engine.operate(self.root, "resume", {}), resumed)
        self.assertEqual(self.state(), expected)

        self.advance()
        self.assertEqual(self.stage("research_external")["status"], "running")
        self.run = engine.operate(self.root, "collect", {})
        self.assertEqual(self.stage("research_codebase")["status"], "sealed")
        self.assertEqual(self.stage("research_codebase")["dispatchId"], scout["dispatchId"])
        sealed = next(row for row in self.state()["stages"] if row["id"] == scout["id"])
        self.assertEqual(sealed["sha256"], digest(receipt.read_bytes()))
        done = engine.load(receipt)["done"]
        self.assertEqual((done["dispatch"], done["session"], done["message_id"]),
                         (scout["dispatchId"], scout["session"], completion["mail_id"]))

    def test_pause_and_resume_preserve_the_terminal_state_during_meta_review(self):
        self.initialize()
        self.seal("facts")
        self.decide("stop")
        self.run = engine.operate(self.root, "meta-review", {})
        worker = self.start("meta_review")
        original = self.state()
        paused = engine.operate(self.root, "pause", {})
        self.assertEqual(self.state(), {**original, "status": "paused", "updatedAt": paused["updatedAt"]})
        self.assertEqual(original["terminalState"], {"status": "stopped", "phase": "stop"})
        self.native.finish(self.pilot, worker)
        self.assertEqual(engine.operate(self.root, "collect", {}), paused)
        resumed = engine.operate(self.root, "resume", {})
        self.assertEqual(self.state(), {**original, "updatedAt": resumed["updatedAt"]})
        self.advance()
        self.assertEqual((self.run["status"], self.run["phase"]), ("stopped", "stop"))
        self.assertEqual(self.stage("meta_review")["status"], "sealed")
        self.assertNotIn("terminalState", self.state())

    def test_pause_and_resume_reject_ineligible_runs_without_writing_state(self):
        self.initialize()
        before = self.state()
        for status in ("awaiting_decision", "blocked", "stopped", "completed", "archived"):
            state = {**before, "status": status}
            self.write_state(state)
            for action, message in (
                ("pause", "only a running workflow can be paused"),
                ("resume", "only a paused workflow can be resumed"),
            ):
                with self.subTest(status=status, action=action):
                    with self.assertRaisesRegex(ValueError, message):
                        engine.operate(self.root, action, {})
                    self.assertEqual(self.state(), state)

    def test_non_posix_strict_decisions_open_isolation_without_preflight(self):
        self.initialize()
        frozen = self.root / "strict-pair.json"
        config = engine.encoded(strict_config())
        frozen.write_bytes(config)
        with (
            patch.object(engine, "os", SimpleNamespace(name="nt", environ=os.environ)),
            patch.object(strict_pair, "preflight") as preflight,
            patch.object(strict_pair, "call", side_effect=AssertionError("unexpected SSH call")) as ssh,
        ):
            self.approve_topic(designRoute="strict")
            for kind in ("plan", "design"):
                self.assertEqual(self.run["phase"], "isolation")
                self.assertEqual(self.run["status"], "awaiting_decision")
                self.assertEqual(self.run["gate"]["choices"], ["retry", "dual", "single", "stop"])
                self.assertEqual(self.run["error"], "strict coordination needs private POSIX run directories")
                self.assertEqual(self.state()["pendingDesign"], kind)
                self.assertEqual(frozen.read_bytes(), config)
                self.assertFalse((self.root / "control/strict").exists())
                if kind == "plan":
                    self.decide("single")
                    self.seal("plan")
                    self.seal("review")
                    self.measure()
                    self.decide("develop", designRoute="strict")
            preflight.assert_not_called()
            ssh.assert_not_called()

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

    def frozen_source(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.measure()
        self.assertTrue(self.run["canForkBaseline"])

    def fork_target(self, name, **extra):
        return self.root.parent / name, {
            "sourceRoot": str(self.root), "id": name, "runId": "native_" + name,
            "workspace": str(self.workspace), "workspaceId": "variant-folder", "terminal": "variant-terminal",
            **extra,
        }

    def enter_fork(self, root, run):
        self.root, self.run, self.pilot = root, run, Pilot(root)
        self.native.dispatched.clear()
        self.native.completed.clear()

    def finish_variant(self):
        for kind in ("design", "design_review", "implementation", "code_review", "candidate_verification"):
            self.seal(kind)
        self.assertEqual(self.run["phase"], "G3")

    def test_local_fork_cli_comparison_preserves_source_and_rejects_changed_candidate(self):
        self.frozen_source()
        source = self.root
        original = tree_files(source)
        dest, req = self.fork_target("variant", goal="A second candidate")

        def cli(root, action, request):
            result = subprocess.run([sys.executable, str(BUNDLE / "engine.py"), "--root", str(root), action],
                                    input=json.dumps(request), text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        run = cli(dest, "fork", req)
        self.assertEqual(run["gate"]["choices"], ["develop", "amend_criteria", "stop"])
        self.assertEqual(run["forkedFrom"], {"sourceRun": "run_fixture", "rootRunId": "infra-check", "parentRunId": "infra-check"})
        self.assertEqual(run["baselineFamilyKey"], self.run["baselineFamilyKey"])
        self.assertTrue(all(r["imported"] and not (r.keys() & {"session", "dispatchId"}) for r in run["stages"]))
        self.assertNotIn("baseline_fork", json.loads(original["control/input-lock.json"])["capabilities"])
        sample = run["stages"][0]
        for action in ("context", "isolated-chat"):
            with self.assertRaisesRegex(ValueError, "belongs to the source Run"):
                engine.operate(dest, action, {"stageId": sample["id"]})
        self.enter_fork(dest, run)
        self.decide("develop")
        self.finish_variant()
        self.decide("revise_design", note="Compare a separate implementation", criteria="Measure the tail")
        self.finish_variant()
        request = {"stageId": "__run__", "name": "variant-comparison.md"}
        one = cli(dest, "artifact", request)
        self.assertEqual(set(one), {"text"})
        self.assertIn("no\\_results\\_file", one["text"])
        self.assertIn("| passed | base | local\\_unfingerprinted |", one["text"])
        self.assertIn("| passed | amended | local\\_unfingerprinted |", one["text"])
        family = cli(dest, "compare-family", {"roots": [str(source), str(dest), str(source)]})
        self.assertEqual(set(family), {"text", "variantCount", "baselineFamilyKey"})
        self.assertEqual((family["baselineFamilyKey"], family["variantCount"]), (run["baselineFamilyKey"], 3))
        self.assertLess(family["text"].index("| variant / "), family["text"].index("| infra-check |"))
        self.assertEqual(tree_files(source), original)
        candidate = engine.latest(self.state(), "candidate_verification")
        (self.pilot.control / "preflight" / (candidate["id"] + ".json")).unlink()
        self.assertIn("| passed | unknown | local\\_unfingerprinted |", cli(dest, "artifact", request)["text"])
        out = engine.package(dest, candidate) / "files"
        original_handoff = (out / "handoff.json").read_bytes()
        (out / "handoff.json").write_bytes(original_handoff + b" ")
        with self.assertRaisesRegex(ValueError, "frozen artifact changed"):
            engine.operate(dest, "artifact", request)

    def test_ssh_fork_keeps_exact_target_and_checks_the_remote_candidate(self):
        self.initialize_remote()
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture_with_environment):
            self.approve_topic()
            self.seal("plan")
            self.seal("review")
            self.measure()
            dest, req = self.fork_target("ssh-variant")
            target = (self.pilot.store / "anchor/execution-target.json").read_bytes()
            self.enter_fork(dest, engine.operate(dest, "fork", req))
            self.assertEqual((self.pilot.store / "anchor/execution-target.json").read_bytes(), target)
            self.decide("develop")
            self.finish_variant()
        self.assertIn("source_base_provenance", self.run["gate"]["summary"])
        request = {"stageId": "__run__", "name": "variant-comparison.md"}
        self.assertIn("unavailable:packages", engine.operate(dest, "artifact", request)["text"])
        result = engine.package(dest, engine.latest(self.state(), "candidate_verification")) / "files/results.json"
        result.write_bytes(result.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "results.json"):
            engine.operate(dest, "artifact", request)

    def test_fcfs_fork_reconciles_and_pins_provenance_before_develop(self):
        commit = engine.git(self.workspace, "rev-parse", "HEAD").decode().strip()
        facts_for = engine.facts_for

        def facts(*args, **kwargs):
            frozen = facts_for(*args, **kwargs)
            provenance = json.loads(frozen["provenance.json"])
            frozen["provenance.json"] = engine.encoded({**provenance, "commit": commit})
            return frozen

        with patch.object(engine, "facts_for", side_effect=facts):
            self.initialize(template="fcfs")
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.measure_fcfs()
        dest, req = self.fork_target("fcfs-variant")
        self.enter_fork(dest, engine.operate(dest, "fork", req))
        provenance = dest / "origin/facts/provenance.json"
        raw = provenance.read_bytes()
        provenance.write_bytes(raw + b" ")
        with self.assertRaisesRegex(ValueError, "FCFS provenance changed"):
            self.decide("develop")
        provenance.write_bytes(raw)
        self.decide("develop")
        self.finish_variant()

    def test_legacy_facts_and_dual_or_strict_design_work_after_source_workspace_deletion(self):
        with patch.dict(engine.ROLES):
            for role in ("research_codebase", "research_external", "baseline_analysis", "design_arbiter"):
                del engine.ROLES[role]
            self.initialize(legacy=True)
        path = self.pilot.control / "input-lock.json"
        lock = engine.load(path)
        del lock["meta"]["template"]
        path.write_bytes(engine.encoded(lock))
        (self.pilot.control / "run-meta.json").write_bytes(engine.encoded(lock["meta"]))
        initialized = self.pilot.control / "initialized.json"
        initialized.write_bytes(engine.encoded({**engine.load(initialized), "input_lock_sha256": digest(path.read_bytes())}))
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.measure()
        source = self.root
        workspace = source.parent / "new-workspace"
        engine.git(source.parent, "clone", "-q", str(self.workspace), str(workspace))
        shutil.rmtree(self.workspace)
        self.workspace = workspace
        for route in ("dual", "strict") if os.name == "posix" else ("dual",):
            with self.subTest(route=route):
                self.root = source
                dest, req = self.fork_target(route, designRoute=route)
                self.enter_fork(dest, engine.operate(dest, "fork", req))
                (dest / "strict-pair.json").write_text("{}")
                with patch.object(strict_pair, "preflight", return_value={"attested": True}):
                    self.decide("develop")
                for role in ("gemini_draft", "opus_draft", "design_arbiter"):
                    self.seal(role)
                self.finish_variant()

    def test_real_native_dispatch_filters_imports_and_keeps_native_dependencies(self):
        self.frozen_source()
        dest, req = self.fork_target("native-variant")
        self.enter_fork(dest, engine.operate(dest, "fork", req))
        self.decide("develop")
        for role in ("design", "design_review", "implementation"):
            self.seal(role)
        state = self.state()
        row = next(row for row in state["stages"] if row["role"] == "candidate_verification")
        invoked = []

        def invoke(command, *args):
            invoked.append((command, args))
            return {"taskId": "native-task", "dispatchId": "native-dispatch", "runId": "native_native-variant"}

        driver = NativeDriver(self.pilot.control, invoke=invoke)
        pilot = Pilot(dest, native=driver)
        for option in ("follow", "repair"):
            with self.assertRaisesRegex(ValueError, "imported stage"):
                pilot.start(row["id"], row["role"], row["parents"], **{option: row["parents"]["baseline"]})
        for role in ("design", "design_review", "implementation"):
            dep = self.stage(role)["id"]
            save(driver.file(dep, "done"), self.native.completed[dep])
        inputs, fix, _ = engine.prepare_task(dest, pilot, state, row)
        with patch.object(pilot, "transport", return_value=driver):
            pilot.start(row["id"], row["role"], row["parents"], supplied=inputs, fix=fix)
        command, args = invoked[0]
        self.assertEqual(command, "worker-start")
        self.assertEqual(json.loads(args[args.index("--deps") + 1]),
                         ["task_s010-design", "task_s011-design_review", "task_s012-implementation"])
        self.assertEqual(self.assignment(row)["parents"]["baseline"]["stage"], "s007-baseline")

    def test_fork_historical_closure_never_exposes_old_analysis_or_plan_triage_as_direct_parents(self):
        self.initialize(designRoute="dual")
        self.approve_topic()
        gemini, opus, arbiter = [self.seal(role) for role in ("gemini_draft", "opus_draft", "design_arbiter")]
        for _ in range(2):
            self.seal("plan")
            self.seal("review", rejected=True)
        triage = self.seal("deadlock_triage")
        self.decide("revise")
        self.seal("plan")
        self.seal("review")
        self.measure()
        older_baseline, older_analysis = self.stage("baseline"), self.stage("baseline_analysis")
        old_replication = self.stage("replication")
        self.decide("replan_baseline", note="Freeze the new workload")
        state = self.state()
        state["stages"] = [row for row in state["stages"] if row["status"] == "sealed"]
        dest, req = self.fork_target("historical", goal="Change the design goal")
        running = self.state()
        self.write_state(state)
        with self.assertRaisesRegex(ValueError, "uncommitted baseline replan"):
            engine.operate(dest, "fork", req)
        self.write_state(running)
        self.seal("plan")
        self.seal("review")
        self.seal("baseline")
        self.seal("replication")
        run = engine.operate(dest, "fork", req)
        self.assertTrue({gemini["id"], opus["id"], arbiter["id"], triage["id"], older_analysis["id"], old_replication["id"]}
                        <= {row["id"] for row in run["stages"]})
        self.assertNotIn("analysisStageId", run["gate"])
        sibling, other = self.fork_target("stopped-historical")
        stopped = engine.operate(sibling, "fork", other)
        self.enter_fork(sibling, stopped)
        self.decide("stop")
        meta = self.distill("stopped", "stop")
        self.assertTrue({"deadlock_triage", "baseline_analysis"}.isdisjoint(self.assignment(meta)["parents"]))
        self.enter_fork(dest, run)
        self.decide("develop")
        design = self.start("design")
        self.assertEqual(int(design["id"].split("-")[0][1:]),
                         max(int(row["id"].split("-")[0][1:]) for row in run["stages"]) + 1)
        spec = self.assignment(design)
        self.assertNotIn("baseline_analysis", spec["parents"])
        state = self.state()
        for alias, inherited in (("gemini_draft", gemini), ("opus_draft", opus), ("arbiter", arbiter)):
            row = engine.stage_by_id(state, inherited["id"])
            bad = {**spec, "parents": {**spec["parents"], alias: {"stage": row["id"], "sha256": row["sha256"]}}}
            with self.assertRaisesRegex(ValueError, "unapproved direct imported parent"):
                admission.preflight(self.pilot.store, bad)
        for name in ("source-goal.md", "facts/BRIEF.md"):
            with self.assertRaisesRegex(ValueError, "shadow"):
                self.pilot.inputs(self.pilot.lock(), spec, {name: b"override"})
        baseline = self.pilot.store / "stages" / spec["parents"]["baseline"]["stage"] / "receipt.json"
        raw = baseline.read_bytes()
        baseline.write_bytes(raw + b" ")
        with self.assertRaisesRegex(ValueError, "parent receipt changed during projection"):
            self.pilot.inputs(self.pilot.lock(), spec, {})
        baseline.write_bytes(raw)
        self.finish_variant()
        state = self.state()
        candidate = engine.latest(state, "candidate_verification")
        receipt = engine.package(dest, candidate) / "receipt.json"
        raw = receipt.read_bytes()
        tampered = json.loads(raw)
        older = engine.stage_by_id(state, older_baseline["id"])
        tampered["parents"]["baseline"] = {"stage": older["id"], "sha256": older["sha256"]}
        body = admission.encode(tampered)
        receipt.write_bytes(body)
        candidate["sha256"] = digest(body)
        self.write_state(state)
        with self.assertRaisesRegex(ValueError, "does not bind the displayed baseline"):
            engine.operate(dest, "compare-family", {"roots": []})
        receipt.write_bytes(raw)
        candidate["sha256"] = digest(raw)
        self.write_state(state)
        self.decide("revise_design", note="Try another approach")
        for _ in range(2):
            self.seal("design")
            self.seal("design_review", rejected=True)
        native_triage = self.seal("deadlock_triage")
        self.decide("stop")
        meta = self.distill("stopped", "stop")
        self.assert_parent(meta, "deadlock_triage", native_triage)

    def test_fork_chains_amended_criteria_without_reopening_the_original_run(self):
        self.frozen_source()
        source = self.root
        middle, first = self.fork_target("middle", goal="Middle goal")
        self.enter_fork(middle, engine.operate(middle, "fork", first))
        manifest_name = "control/store/anchor/baseline-fork.json"
        manifest = engine.load(middle / manifest_name)
        self.decide("amend_criteria", note="Measure tails explicitly", criteria="Measure p99\nLimit allocation")
        criteria = self.state()["criteria"]
        shutil.rmtree(source)
        leaf, second = self.fork_target("leaf")
        run = engine.operate(leaf, "fork", second)
        self.assertEqual(engine.operate(middle, "fork", first)["baselineFamilyKey"], run["baselineFamilyKey"])
        leaf_manifest = engine.load(leaf / manifest_name)
        self.assertEqual(run["forkedFrom"], {"sourceRun": "run_fixture", "rootRunId": "infra-check", "parentRunId": "middle"})
        self.assertEqual(leaf_manifest["baseline_criteria_sha256"], manifest["baseline_criteria_sha256"])
        self.assertEqual(leaf_manifest["inherited_criteria_sha256"], digest(engine.encoded(criteria)))
        self.assertNotEqual(leaf_manifest["inherited_criteria_sha256"], manifest["inherited_criteria_sha256"])
        self.enter_fork(leaf, run)
        self.assertEqual(self.state()["decisions"], [])
        self.assertEqual([row["kind"] for row in self.ledger()], ["fork_origin"])
        self.decide("stop")
        self.distill("stopped", "stop")

    def test_fork_work_area_crash_and_both_create_fork_collision_orders(self):
        self.frozen_source()
        source = self.root

        def create_from(req, name):
            fields = {key: req[key] for key in ("id", "workspaceId", "workspace", "terminal")}
            return engine.operate(source.parent / name, "create", {**fields, "runId": name, "goal": "Independent"})

        _, collision = self.fork_target("create-wins")
        create_from(collision, "ordinary-first")
        with self.assertRaisesRegex(ValueError, "belongs to another Run"):
            engine.operate(source.parent / "fork-second", "fork", collision)
        for after in (False, True):
            with self.subTest(after=after):
                dest, req = self.fork_target("renamed" if after else "staged")
                work = self.workspace.resolve() / ".orca/ai-infra" / req["id"]
                rename = os.rename

                def interrupt(old, new):
                    if new == work:
                        with closing(sqlite3.connect(work.parent / ".work-locks.sqlite", timeout=0)) as competitor:
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                competitor.execute("BEGIN IMMEDIATE")
                    if new != work or after:
                        rename(old, new)
                    if new == work:
                        raise InterruptedError("work reservation interrupted")

                with patch("pilot.os.rename", side_effect=interrupt), self.assertRaises(InterruptedError):
                    engine.operate(dest, "fork", req)
                self.assertEqual(os.path.lexists(work), after)
                if after:
                    self.assertEqual(engine.load(work / ".run-owner.json"),
                                     {"root": str(dest.resolve()), "id": req["id"], "runId": req["runId"]})
                    with self.assertRaisesRegex(ValueError, "belongs to another Run"):
                        create_from(req, "foreign-create")
                    with self.assertRaisesRegex(ValueError, "belongs to another Run"):
                        engine.operate(source.parent / "foreign-fork", "fork", {**req, "runId": "foreign"})
                else:
                    (work.parent / ("." + work.name + ".init.interrupted")).mkdir()
                self.assertEqual(engine.operate(dest, "fork", req)["phase"], "G2")
        dest, legacy = self.fork_target("legacy-owner")
        (self.workspace / ".orca/ai-infra" / legacy["id"]).mkdir()
        with self.assertRaisesRegex(ValueError, "without matching fork ownership"):
            engine.operate(dest, "fork", legacy)
        self.assertEqual(create_from(legacy, "legacy-create")["id"], legacy["id"])
        nested = source / "nested-workspace"
        nested.mkdir()
        dest, req = self.fork_target("nested", workspace=str(nested))
        with self.assertRaisesRegex(ValueError, "overlaps"):
            engine.operate(dest, "fork", req)
        self.assertFalse(dest.exists())
        self.assertFalse((nested / ".orca").exists())

    def test_prepared_fork_retries_the_same_snapshot_after_the_source_replans(self):
        self.frozen_source()
        pin = engine.operate(self.root, "inspect-baseline", {})["snapshotSha256"]
        dest, req = self.fork_target("retry", expectedSnapshotSha256=pin, goal="Variant",
                                    designRoute="single", opusProvider="claude", opusModel="opus")
        key = self.run["baselineFamilyKey"]
        with patch.object(engine, "_publish_fork", side_effect=InterruptedError("after checkpoint")):
            with self.assertRaises(InterruptedError):
                engine.operate(dest, "fork", req)
        checkpoint = dest / "origin/fork-checkpoint.json"
        raw = checkpoint.read_bytes()
        self.assertNotIn("expectedSnapshotSha256", json.loads(raw)["request"])
        nested = self.pilot.work / "prepared"
        (nested / "origin").mkdir(parents=True)
        shutil.copy(checkpoint, nested / "origin")
        shutil.copy(dest / "origin/fork-request.json", nested / "origin")
        before = tree_files(nested)
        with self.assertRaisesRegex(ValueError, "overlaps the source work area"):
            engine.operate(nested, "fork", req)
        self.assertEqual(tree_files(nested), before)
        self.decide("replan_baseline", note="Advance the source only")
        with self.assertRaisesRegex(ValueError, "request differs"):
            engine.operate(dest, "fork", {**req, "goal": "Changed"})
        changed = json.loads(raw)
        changed["criteria"][0]["statement"] = "Changed"
        checkpoint.write_bytes(engine.encoded(changed))
        with self.assertRaisesRegex(ValueError, "criteria"):
            engine.operate(dest, "fork", req)
        checkpoint.write_bytes(raw)
        fact = self.root / "origin/facts/BRIEF.md"
        contents = fact.read_bytes()
        fact.write_bytes(contents + b" ")
        with self.assertRaisesRegex(ValueError, "fork snapshot bytes changed"):
            engine.operate(dest, "fork", req)
        fact.write_bytes(contents)
        run = engine.operate(dest, "fork", req)
        self.assertEqual(run["baselineFamilyKey"], key)
        self.assertEqual(run["decisions"], [])
        self.assertEqual(engine.operate(dest, "fork", req), run)

    def test_snapshot_pins_reject_a_changed_source_only_after_destination_classification(self):
        self.frozen_source()
        inspected = engine.operate(self.root, "inspect-baseline", {})
        self.assertEqual(inspected["id"], "infra-check")
        self.assertEqual(inspected["workspaceId"], "folder-x")
        self.assertEqual(inspected["template"], "vllm")
        self.assertEqual(inspected["baselineFamilyKey"], self.run["baselineFamilyKey"])
        self.assertEqual(inspected["executionTarget"], None)
        pin = inspected["snapshotSha256"]
        self.assertRegex(pin, "^[0-9a-f]{64}$")
        self.assertEqual(engine.operate(self.root, "compare-family",
                                       {"roots": [], "expectedWorkspaceId": "folder-x"})["variantCount"], 1)
        with self.assertRaisesRegex(ValueError, "different workspace"):
            engine.operate(self.root, "compare-family", {"roots": [], "expectedWorkspaceId": "foreign"})
        self.write_state({**self.state(), "workspaceId": "foreign"})
        with self.assertRaisesRegex(ValueError, "workspace differs from frozen metadata"):
            engine.operate(self.root, "inspect-baseline", {})
        self.write_state({**self.state(), "workspaceId": "folder-x"})

        occupied, req = self.fork_target("occupied", expectedSnapshotSha256="0" * 64)
        normal = {key: req[key] for key in ("id", "workspace", "workspaceId", "terminal", "runId")}
        engine.operate(occupied, "create", {**normal, "goal": "Existing Run"})
        before = tree_files(occupied)
        with self.assertRaisesRegex(ValueError, "fork destination already belongs to a Run"):
            engine.operate(occupied, "fork", req)
        self.assertEqual(tree_files(occupied), before)
        self.decide("amend_criteria", note="Measure the tail", criteria="Measure p99 consistently")
        amended, req = self.fork_target("amended", expectedSnapshotSha256=pin)
        self.assertEqual(engine.operate(amended, "fork", req), {
            "staleSnapshot": True,
            "error": "Source baseline or criteria changed since inspection. Refresh and start a new fork.",
        })
        self.assertFalse((amended / "origin").exists())
        pin = engine.operate(self.root, "inspect-baseline", {})["snapshotSha256"]
        self.decide("replan_baseline", note="Repeat at a fixed arrival rate")
        pending, req = self.fork_target("pending", expectedSnapshotSha256=pin)
        self.assertEqual(engine.operate(pending, "fork", req), {
            "staleSnapshot": True,
            "error": "Source baseline started a replan since inspection. Refresh and start a new fork after replanning completes.",
        })
        self.assertFalse((pending / "origin").exists())
        self.seal("plan")
        self.seal("review")
        self.measure()
        self.assertTrue(engine.operate(pending, "fork", req)["staleSnapshot"])

    def test_fresh_fork_preflights_source_work_and_charges_request_once(self):
        self.frozen_source()
        _, req = self.fork_target("nested")
        nested = self.pilot.work / "nested"
        with self.assertRaisesRegex(ValueError, "overlaps the source work area"):
            engine.operate(nested, "fork", req)
        self.assertFalse(nested.exists())
        request_path = self.root / "origin/request.json"
        raw = request_path.read_bytes()
        dest, req = self.fork_target("bounded")
        request_path.write_bytes(raw + b" " * (4 * 1024 * 1024))
        with self.assertRaisesRegex(ValueError, "file exceeds read budget: request.json"):
            engine.operate(dest, "fork", req)
        self.assertFalse(dest.exists())
        request_path.write_bytes(raw)
        budget = comparison.ReadBudget()
        baseline_snapshot.verify_source_baseline(self.root, budget=budget)
        consumed = comparison.MAX_TOTAL_INPUT_BYTES - budget.remaining_bytes
        with patch.object(comparison, "MAX_TOTAL_INPUT_BYTES", consumed), \
                patch.object(comparison, "MAX_VERIFIED_FILES", budget.files):
            pin = engine.operate(self.root, "inspect-baseline", {})["snapshotSha256"]
            self.assertEqual(engine.operate(dest, "fork", {**req, "expectedSnapshotSha256": pin})["phase"], "G2")

    def test_readonly_family_rejects_wrong_template_family_and_wal_primary(self):
        self.frozen_source()
        root = self.root
        sibling, request = self.fork_target("different-family")
        state = self.state()
        self.write_state({**state, "template": "fcfs"})
        with self.assertRaisesRegex(ValueError, "template differs"):
            engine.operate(sibling, "fork", request)
        self.write_state(state)
        engine.operate(sibling, "fork", request)
        foreign = self.root.parent / "foreign-source"
        req = engine.load(root / "origin/request.json")
        self.root = foreign
        self.initialize(id="foreign", runId="foreign-native", workspaceId=req["workspaceId"])
        self.native.dispatched.clear()
        self.native.completed.clear()
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.measure()
        with self.assertRaisesRegex(ValueError, "different baseline family"):
            engine.operate(sibling, "compare-family", {"roots": [str(foreign)]})
        with closing(sqlite3.connect(root / "workflow.sqlite")) as database:
            self.assertEqual(database.execute("PRAGMA journal_mode=wal").fetchone(), ("wal",))
        files = tree_files(root)
        self.assertNotIn("workflow.sqlite-wal", files)
        for action, request in (("status", {"allowUninitialized": True}), ("create", req),
                                ("recover-status", {}), ("compare-family", {"roots": []}),
                                ("artifact", {"stageId": "__run__", "name": "variant-comparison.md"})):
            with self.assertRaisesRegex(ValueError, "WAL-mode workflow database"):
                engine.operate(root, action, request)
        self.assertEqual(tree_files(root), files)

    def test_fork_rejects_ssh_baseline_without_a_remote_source_checkout(self):
        self.initialize(executionTarget={"destination": "fixture", "port": None, "python": "python3",
                                         "workdir": "/fixture", "source_root": None})
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture):
            self.approve_topic()
            self.seal("plan")
            self.seal("review")
            self.measure()
        self.assertFalse(self.run["canForkBaseline"])
        dest, request = self.fork_target("no-source")
        with self.assertRaisesRegex(ValueError, "remote source checkout"):
            engine.operate(dest, "fork", request)
        self.assertFalse((dest / "origin").exists())
        self.assertEqual(engine.operate(dest, "status", {"allowUninitialized": True}), {"uninitialized": True})

    def test_fork_read_budget_stops_at_plan_edges_and_frozen_facts(self):
        self.frozen_source()
        edge = self.pilot.store / "plan-head/origin/edge.json"
        original = edge.read_bytes()
        oversized = b"x" * (4 * 1024 * 1024 + 1)
        edge.write_bytes(oversized)
        with self.assertRaisesRegex(ValueError, "file exceeds read budget: edge.json"):
            engine.operate(self.root, "compare-family", {"roots": []})
        edge.write_bytes(original)
        brief = self.root / "origin/facts/BRIEF.md"
        brief.write_bytes(oversized)
        with self.assertRaisesRegex(ValueError, "file exceeds read budget: BRIEF.md"):
            engine.operate(self.root, "compare-family", {"roots": []})

    def test_readonly_sqlite_gates_utf8_bytes_before_transfer_and_holds_a_reader_lock(self):
        self.root.mkdir()
        path = self.root / "workflow.sqlite"
        connect = sqlite3.connect
        with closing(connect(path, timeout=0)) as writer:
            writer.execute(engine.WORKFLOW_TABLE)
            writer.execute("INSERT INTO workflow VALUES (1,?)", (json.dumps({"stages": [], "data": "字" * 50},
                                                                             ensure_ascii=False),))
            writer.commit()
            transferred = []

            def opens_reader(*args, **kwargs):
                db = connect(*args, **kwargs)

                def utf8(raw):
                    transferred.append(len(raw))
                    return raw.decode()

                db.text_factory = utf8
                return db

            budget = comparison.ReadBudget()
            budget.remaining_bytes = 100
            with patch.object(sqlite3, "connect", side_effect=opens_reader):
                with self.assertRaisesRegex(ValueError, "workflow record exceeds read budget"):
                    baseline_snapshot._read_sqlite_state_readonly(self.root, budget)
            self.assertEqual(transferred, [5])

            class ObservedConnection(sqlite3.Connection):
                def execute(inner, statement, parameters=()):
                    cursor = super().execute(statement, parameters)
                    if statement.startswith("SELECT"):
                        writer.execute("BEGIN IMMEDIATE")
                        writer.execute("UPDATE workflow SET body='{}'")
                        try:
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                writer.commit()
                        finally:
                            writer.rollback()
                    return cursor

            with patch.object(sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, factory=ObservedConnection, **kw)):
                result = baseline_snapshot._read_sqlite_state_readonly(self.root, comparison.ReadBudget())
            self.assertEqual(result["data"], "字" * 50)

    def test_fcfs_off_graph_repair_budget_is_applied_before_reconciliation(self):
        self.initialize(template="fcfs")
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.measure_fcfs()
        state = self.state()
        baseline, replication = (engine.latest(state, role) for role in ("baseline", "replication"))
        receipt = engine.package(self.root, baseline) / "receipt.json"
        record = engine.load(receipt)
        record["technical_repair"] = {"stage": "prior-measurement"}
        receipt.write_bytes(admission.encode(record))
        rejected = self.pilot.control / "rejected/prior-measurement"
        rejected.mkdir(parents=True)
        (rejected / "files").mkdir()
        (rejected / "decision.json").write_text("{}")
        (rejected / "files/results.json").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
        report = (self.root / "comparisons" / (replication["id"] + ".json")).read_bytes()
        with self.assertRaisesRegex(ValueError, "file exceeds read budget: results.json"):
            baseline_snapshot._verify_fcfs(self.root.resolve(), self.pilot.store, baseline["id"], replication["id"],
                                           report, comparison.ReadBudget())

    def test_interrupted_seal_authenticates_before_reusing_immutable_receipt(self):
        self.frozen_source()
        dest, req = self.fork_target("seal-variant")
        self.enter_fork(dest, engine.operate(dest, "fork", req))
        self.decide("develop")
        row = self.start("design")
        self.native.finish(self.pilot, row)
        with patch("pilot.log_once", side_effect=RuntimeError("interrupted before admission")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.pilot.settle(row["id"])
        marker = self.pilot.control / "admitted" / (row["id"] + ".json")
        receipt = engine.package(dest, row) / "receipt.json"
        raw = receipt.read_bytes()
        receipt.write_bytes(raw + b" ")
        with self.assertRaisesRegex(ValueError, "frozen with different bytes"):
            self.pilot.settle(row["id"])
        self.assertFalse(marker.exists())
        receipt.write_bytes(raw)
        self.assertEqual(self.pilot.settle(row["id"])["status"], "already_frozen")
        self.assertEqual(engine.load(marker)["sha256"], digest(raw))

    def test_reference_guides_follow_the_frozen_stage_contract(self):
        self.initialize()
        self.approve_topic()
        lock = self.pilot.lock()
        names = ("benchmark-checklist.md", "review-evidence-guide.md", "arbiter-graft-guide.md")
        for name in names:
            self.assertEqual(lock["references"][name], digest((BUNDLE / "references" / name).read_bytes()))
        benchmark, review, arbiter = ("references/" + name for name in names)
        guide = "references/inference-engine-guide.md"
        self.assertEqual(lock["references"][guide.removeprefix("references/")], digest((BUNDLE / guide).read_bytes()))
        mounts = {
            "metrics": {benchmark}, "plan": {benchmark}, "review": {benchmark, review},
            "baseline_analysis": {benchmark}, "design": {benchmark, guide}, "design_review": {benchmark, review, guide},
            "implementation": {guide}, "code_review": {review, guide}, "candidate_verification": {benchmark, guide},
            "deadlock_triage": {review},
            "design_arbiter": {arbiter},
        }
        for role in stage_catalog.ROLES:
            with self.subTest(role=role):
                mounted = self.pilot.initial_inputs(lock, role)
                self.assertEqual({name for name in mounted if "references/" in name}, mounts.get(role, set()))
        plan = self.start("plan")
        self.assertEqual(set(tree_files(self.job(plan) / "inputs/references")), {names[0]})

    @unittest.skipIf(os.name != "posix", "symlink fixture")
    def test_reference_reads_reject_symlinks_even_with_matching_bytes(self):
        self.initialize()
        self.approve_topic()
        lock = self.pilot.lock()
        refs = self.pilot.control / "references"
        name = "benchmark-checklist.md"
        guide = refs / name
        original = guide.read_bytes()
        guide.write_bytes(b"changed guide")
        with self.assertRaisesRegex(ValueError, "frozen reference guide changed"):
            self.pilot.initial_inputs(lock, "metrics")
        copied = refs.with_name("copied-guides")
        refs.rename(copied)
        (copied / name).write_bytes(original)
        refs.symlink_to(copied, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink artifact: control/references/"):
            self.pilot.initial_inputs(lock, "metrics")
        refs.unlink()
        copied.rename(refs)
        guide.unlink()
        guide.symlink_to(BUNDLE / "references" / name)
        with self.assertRaisesRegex(ValueError, "symlink artifact: control/references/"):
            self.pilot.initial_inputs(lock, "metrics")

    def test_interrupted_init_restores_only_bytes_bound_by_the_lock(self):
        self.initialize()
        copied = self.root.parent / "bundle"
        shutil.copytree(BUNDLE, copied, ignore=shutil.ignore_patterns("__pycache__"))
        pilot = Pilot(self.root, bundle=copied)
        args = (pilot.lock()["meta"], self.root / "origin/goal.md", self.root / "origin/facts", copied / "roles")
        lock_path = pilot.control / "input-lock.json"
        original = lock_path.read_bytes()
        initialized = pilot.control / "initialized.json"
        initialized.unlink()
        workflow = pilot.store / "anchor/workflow.md"
        workflow.unlink()
        (pilot.control / "evidence.py").unlink()
        guide = pilot.control / "references/benchmark-checklist.md"
        guide.unlink()
        bundle_guide = copied / "references/benchmark-checklist.md"
        frozen_guide = bundle_guide.read_bytes()
        bundle_guide.write_bytes(b"changed after an upgrade")
        with self.assertRaisesRegex(ValueError, "cannot resume interrupted initialization: frozen artifact does not match input-lock.json"):
            pilot.initialize(*args)
        self.assertFalse(initialized.exists())
        self.assertFalse(guide.exists())
        bundle_guide.write_bytes(frozen_guide)
        pilot.initialize(*args)
        self.assertEqual(guide.read_bytes(), frozen_guide)
        self.assertEqual(workflow.read_bytes(), (BUNDLE / "AGENTS.md").read_bytes())
        self.assertEqual((pilot.control / "evidence.py").read_bytes(), (BUNDLE / "tooling/evidence.py").read_bytes())
        self.assertEqual(lock_path.read_bytes(), original)

        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                old = json.loads(original)
                old.pop("references")
                old.pop("capabilities")
                if explicit:
                    old["capabilities"] = PRE_REV6_CAPABILITIES
                shutil.rmtree(pilot.control / "references", ignore_errors=True)
                lock_bytes = json.dumps(old, indent=4).encode()
                lock_path.write_bytes(lock_bytes)
                initialized.unlink()
                (pilot.control / "roles/metrics.md").unlink()
                (copied / "AGENTS.md").write_bytes(b"upgraded instructions")
                pilot.initialize(*args)
                self.assertEqual(lock_path.read_bytes(), lock_bytes)
                self.assertFalse((pilot.control / "references").exists())
                self.assertEqual((pilot.control / "roles/metrics.md").read_bytes(), (BUNDLE / "roles/metrics.md").read_bytes())
                self.assertEqual({name: has_capability(pilot.lock(), name) for name in REV6_CAPABILITIES},
                                 dict.fromkeys(REV6_CAPABILITIES, False))

    def test_prelock_upgrade_replaces_partial_roles_references_and_helpers(self):
        with patch.object(admission, "init", side_effect=OSError("interrupted before lock")):
            with self.assertRaises(OSError):
                self.initialize()
        control = self.root / "control"
        artifacts = (
            ("roles/implementation.md", "roles/implementation.md"),
            ("evidence.py", "tooling/evidence.py"),
            ("references/inference-engine-guide.md", "references/inference-engine-guide.md"),
        )
        for location, _ in artifacts:
            (control / location).write_bytes(b"partial from prior bundle")
        self.assertFalse((control / "input-lock.json").exists())
        self.initialize()
        for location, source in artifacts:
            self.assertEqual((control / location).read_bytes(), (BUNDLE / source).read_bytes())
        lock = self.pilot.lock()
        (control / "references/inference-engine-guide.md").write_bytes(b"tampered")
        self.approve_topic()
        with self.assertRaises(ValueError):
            self.pilot.initial_inputs(lock, "implementation")

    def test_pre_upgrade_explicit_lock_preserves_legacy_drafts_and_review(self):
        self.initialize(pre_rev6=True, designRoute="dual")
        self.approve_topic()
        self.seal("gemini_draft")
        self.seal("opus_draft")
        arbiter = self.seal("design_arbiter")
        self.assertNotIn("arbiter_pick_graft", self.assignment(arbiter))
        self.assertNotIn("rejected_points", engine.load(self.job(arbiter) / "out/handoff.json"))
        self.assertFalse((self.job(arbiter) / "inputs/references").exists())
        plan = self.seal("plan")
        self.assertFalse((self.job(plan) / "inputs/references").exists())
        review = self.seal("review", rejected=True)
        self.assertNotIn("review_proof_basis", self.assignment(review))
        review_receipt = engine.load(self.pilot.store / "stages" / review["id"] / "receipt.json")
        self.assertEqual(review_receipt["blocker_states"], {"issue1": "open"})
        self.assertFalse(self.run["hasExperimentLedger"])
        with self.assertRaisesRegex(ValueError, "experiment ledger is unavailable"):
            engine.operate(self.root, "artifact", LEDGER_PREVIEW)

    def test_executed_review_proof_requires_the_frozen_smoke_pair(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        first = self.seal("review", rejected=True, fields={"findings": [execution_proof()]},
                          smoke_log={"status": "failed", "command": SMOKE_COMMAND, "rc": 2})
        self.seal("plan")
        second = self.start("review")
        self.assertEqual(second["session"], first["session"])
        self.assertTrue(self.assignment(second)["review_proof_basis"])
        smoke = {"command": SMOKE_COMMAND, "rc": 2}
        for log in ({"commands": [{**smoke, "rc": 3}]}, {"commands": [{"command": "other --mode=smoke", "rc": 2}]},
                    {"status": "not_run", "reason": "blocked", "commands": [smoke]}):
            self.native.finish(self.pilot, second, ("review",), fields={"findings": [execution_proof()]}, smoke_log=log)
            done = {**self.native.status(second["id"]), "completed": True, "message_id": "fixture"}
            with self.subTest(log=log), self.assertRaisesRegex(ValueError, "does not match an observed command/rc"):
                admission.freeze(self.pilot.store, self.assignment(second), self.job(second) / "out", done)
        self.seal("review", rejected=True, fields={"findings": [execution_proof()]}, smoke_log={"commands": [smoke]})
        self.assertEqual(self.stage("review")["status"], "sealed")
        self.assertEqual(self.run["phase"], "deadlock_triage")

    def check_smoke_outage_repair(self, target):
        self.initialize(**({"executionTarget": target} if target else {}))
        self.approve_topic()
        self.seal("plan")
        first = self.seal("review", rejected=True)
        plan = self.seal("plan")

        def outage(row):
            self.native.finish(self.pilot, row, fields={"verdict": "smoke_unavailable", "operational_reason": "interpreter offline"},
                               smoke_log={"status": "not_run", "reason": "interpreter offline"})
            self.advance()
            rejected = engine.load(self.pilot.control / "rejected" / row["id"] / "decision.json")
            self.assertEqual(rejected["reason"], "operational smoke unavailable: interpreter offline")
            self.assertFalse((self.pilot.store / "stages" / row["id"]).exists())
            self.assertFalse((self.pilot.store / "remote-verifications" / (row["id"] + ".json")).exists())

        row = self.start("review")
        with patch.object(Pilot, "confirm_remote", side_effect=AssertionError("outage attempted SSH confirmation")):
            outage(row)
            retry = self.start("review")
            self.assertEqual(retry["session"], row["session"])
            spec = self.assignment(retry)
            self.assertTrue(spec["review_proof_basis"])
            self.assertEqual(spec["revision_predecessor"], "previous_review")
            self.assert_parent(retry, "plan", plan)
            self.assert_parent(retry, "previous_review", first)
            outage(retry)
        self.assertEqual((self.run["gate"]["id"], self.run["gate"]["choices"]), ("review_budget", ["revise", "stop"]))
        self.assertEqual(sum(row["role"] == "plan" for row in self.run["stages"]), 2)
        prior = engine.load(self.pilot.store / "stages" / first["id"] / "receipt.json")
        self.assertEqual(prior["blocker_states"], {"issue1": "open"})
        token = self.run["gate"]["token"]
        self.decide("stop")
        self.assertEqual((self.ledger()[-1]["stage"], self.ledger()[-1]["kind"]), (token, "gate:review_budget"))

    def test_local_smoke_outage_keeps_the_original_reviewer_and_subject(self):
        self.check_smoke_outage_repair(None)

    def test_ssh_smoke_outage_uses_technical_repair_without_remote_confirmation(self):
        def fetch(projection, target, identity, mode):
            spec = engine.load(projection / "assignment.json")
            out = self.pilot.work / "jobs" / spec["stage"] / "out"
            self.assertEqual(mode, "smoke")
            return (out / "remote-smoke.json").read_bytes(), engine.load(out / "remote-smoke-execution.json")

        with patch.object(remote_experiment, "fetch_result", side_effect=fetch):
            self.check_smoke_outage_repair({"destination": "fixture", "port": None, "python": "python3",
                                            "workdir": "/fixture", "source_root": "/source"})

    @unittest.skipIf(os.name != "posix", "symlink fixture")
    def test_smoke_outage_does_not_read_through_a_symlinked_output_directory(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        row = self.start("review")
        self.native.finish(self.pilot, row, fields={"verdict": "smoke_unavailable", "operational_reason": "offline"},
                           smoke_log={"status": "not_run", "reason": "offline"})
        out = self.job(row) / "out"
        copied = self.root.parent / "outside-output"
        out.rename(copied)
        out.symlink_to(copied, target_is_directory=True)
        self.advance()
        rejected = engine.load(self.pilot.control / "rejected" / row["id"] / "decision.json")
        self.assertIn("symlink artifact: out/handoff.json", rejected["reason"])
        self.assertEqual(rejected["files"], {})

    def test_ledger_failure_preserves_the_running_stage_and_retries_exactly_once(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        self.seal("baseline")
        self.seal("replication")
        row = self.start("baseline_analysis")
        self.native.finish(self.pilot, row)
        ledger_before = self.ledger()
        original_read = engine.sealed_file

        def fail_handoff(root, stage, receipt, name):
            if (stage["id"], name) == (row["id"], "handoff.json"):
                raise ValueError("injected post-seal read failure")
            return original_read(root, stage, receipt, name)

        def assert_retryable(state, error):
            self.assertEqual(state["status"], "blocked")
            self.assertIn(error, state["error"])
            self.assertEqual(next(r["status"] for r in state["stages"] if r["id"] == row["id"]), "running")
            self.assertEqual(self.ledger(), ledger_before)

        with patch.object(engine, "sealed_file", side_effect=fail_handoff):
            assert_retryable(engine.operate(self.root, "advance", {}), "injected post-seal read failure")
        self.assertTrue((self.pilot.store / "stages" / row["id"] / "receipt.json").is_file())
        state = self.state()
        saved_sha = state["ledgerSha"]
        state.update(status="running", ledgerSha="0" * 64)
        self.write_state(state)
        with self.assertRaisesRegex(ValueError, "experiment ledger integrity mismatch"):
            engine.operate(self.root, "artifact", LEDGER_PREVIEW)
        assert_retryable(engine.operate(self.root, "advance", {}), "experiment ledger integrity mismatch")
        state = self.state()
        self.assertEqual(state["ledgerSha"], "0" * 64)
        self.write_state({**state, "ledgerSha": saved_sha})
        self.run = engine.operate(self.root, "collect", {})
        self.assertEqual(self.run["gate"]["id"], "G2")
        self.assertTrue(self.run["hasExperimentLedger"])
        engine.operate(self.root, "collect", {})
        ledger = self.ledger()
        self.assertEqual(len(ledger), len(ledger_before) + 1)
        self.assertEqual({k: v for k, v in ledger[-1].items() if k != "ts"}, {
            "stage": row["id"], "kind": "baseline_analysis", "commit": "", "verdict": "noisy:replan_baseline",
            "summary": "The longest cohort needs a fixed arrival rate.", "evidence": f"{row['id']}/report.md",
        })

    def test_ledger_redacts_the_session_first_observed_on_code_review_collection(self):
        self.initialize()
        self.approve_topic()
        self.develop()
        self.seal("design")
        self.seal("design_review")
        author = self.seal("implementation")
        dispatch = self.native.dispatch

        def start_without_session(*args):
            launch = dispatch(*args)
            return {k: v for k, v in launch.items() if k != "session"}

        with patch.object(self.native, "dispatch", side_effect=start_without_session):
            review = self.start("code_review")
        self.assertNotIn("session", review)
        verified = self.start("candidate_verification")
        self.seal("candidate_verification")
        self.assertEqual(self.run["phase"], "candidate_checks")
        session = self.native.dispatched[review["id"]]["session"]
        proof = execution_proof(command="python fixture.py", evidence_id="observation")["proof"]
        self.seal("code_review", rejected=True, attachment=b"exit=2: missing option",
                  fields={"findings": [finding(id=session, basis="executed", proof=proof)]})
        ledger = self.ledger()
        self.assertEqual([(r["stage"], r["kind"]) for r in ledger[-3:]], [
            (author["id"], "candidate"), (verified["id"], "verification"), (review["id"], "code_review"),
        ])
        self.assertEqual(ledger[-1]["verdict"], "changes_requested (1 blockers)")
        self.assertEqual(ledger[-1]["summary"], "[redacted]")
        sealed = engine.load(self.pilot.store / "stages" / review["id"] / "files/handoff.json")
        self.assertEqual(sealed["findings"][0]["id"], session)
        self.assertNotIn(session, engine.operate(self.root, "artifact", LEDGER_PREVIEW)["text"])
        self.assertEqual(self.run["phase"], "implementation")

    def test_ledger_records_both_candidate_checks_from_one_advance_and_keeps_gate_tokens(self):
        self.initialize()
        self.approve_topic()
        self.develop()
        self.seal("design")
        self.seal("design_review")
        author = self.seal("implementation")
        reviewed, verified = (self.start(role) for role in ("code_review", "candidate_verification"))
        for row in (reviewed, verified):
            self.native.finish(self.pilot, row)
        self.advance()
        expected = [(author["id"], "candidate"), (reviewed["id"], "code_review"),
                    (verified["id"], "verification"), (verified["id"], "clean_delivery")]
        self.assertEqual([(r["stage"], r["kind"]) for r in self.ledger()[-4:]], expected)
        committed = self.ledger()[-4]["commit"]
        self.assertEqual([r["commit"] for r in self.ledger()[-4:]], [committed] * 4)
        self.assertEqual(self.ledger()[-1]["evidence"], f"{verified['id']}/delivery-summary.md")
        token = self.run["gate"]["token"]
        request = {"gate": "G3", "token": token, "decision": "deliver", "note": "Ship this result"}
        engine.operate(self.root, "decide", request)
        self.assertEqual(self.ledger()[-1], dict(ts=self.state()["decisions"][-1]["at"], stage=token, kind="gate:G3",
                         commit="", verdict="deliver", summary="Ship this result", evidence=f"decisions/{token}.json"))
        ledger = self.ledger()
        engine.operate(self.root, "decide", request)
        with self.assertRaisesRegex(ValueError, "different response"):
            engine.operate(self.root, "decide", {**request, "note": "changed"})
        self.assertEqual(self.ledger(), ledger)
        self.assertEqual([r["stage"] for r in ledger if r["kind"].startswith("gate:")],
                         [d["token"] for d in self.state()["decisions"] if d["gate"] in ("G1", "G2", "G3")])
        self.assertFalse((self.root / "ledger").exists())
        self.assertFalse((self.root / "experiments.tsv").exists())

    def test_ledger_preview_and_meta_review_mount_use_distinct_byte_caps(self):
        self.initialize()
        self.seal("facts")
        self.decide("stop")
        state = self.state()
        ledger = [dict(ts="2026-11-28", stage=f"s{n:05}-candidate_verification", kind="verification", commit="",
                       verdict="passed", summary="验" * 240, evidence=f"s{n:05}-candidate_verification/report.md")
                  for n in range(6000)]
        sha = digest(experiment_ledger.render_ledger(ledger))
        self.write_state({**state, "ledger": ledger, "ledgerSha": sha})
        db = self.root / "workflow.sqlite"
        before = db.read_bytes()
        preview = engine.operate(self.root, "artifact", LEDGER_PREVIEW)["text"].encode()
        self.assertEqual(db.read_bytes(), before)
        self.assertLessEqual(len(preview), 4 * 1024 * 1024)
        self.assertGreater(len(preview), 512 * 1024)
        self.assertIn(b"Earlier rows truncated for preview", preview.splitlines()[1])
        self.assertIn(b"s05999-candidate_verification", preview.splitlines()[-1])
        self.assertNotIn(b"s00000-candidate_verification", preview)
        self.run = engine.operate(self.root, "meta-review", {})
        meta = self.start("meta_review")
        mounted = (self.job(meta) / "inputs/experiments.tsv").read_bytes()
        self.assertLessEqual(len(mounted), 512 * 1024)
        self.assertIn(b"Earlier rows truncated for preview", mounted.splitlines()[1])
        self.assertEqual(mounted.splitlines()[-1], preview.splitlines()[-1])
        self.assertEqual(self.state()["ledgerSha"], sha)
        self.assertEqual(len(self.ledger()), 6000)
        self.assertFalse((self.job(self.stage("facts")) / "inputs/experiments.tsv").exists())

    def test_fcfs_ledger_summarizes_reconciled_six_cell_measurements(self):
        self.check_fcfs_ledger(remote=False)

    def test_ssh_fcfs_uses_the_same_environment_reporting_as_vllm(self):
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture_with_environment):
            self.check_fcfs_ledger(remote=True)

    def check_fcfs_ledger(self, remote):
        if remote:
            self.initialize_remote(template="fcfs")
        else:
            self.initialize(template="fcfs")
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        row = self.measure_fcfs()
        entry = self.ledger()[-1]
        self.assertEqual((entry["stage"], entry["kind"], entry["verdict"]), (row["id"], "baseline", "reconciled"))
        self.assertEqual(entry["commit"], engine.load(BUNDLE / "experiments/fcfs/provenance.json")["commit"][:12])
        if remote:
            self.assertIn("cuda_visible_devices", entry["summary"])
            report = engine.operate(self.root, "artifact", {"stageId": row["id"], "name": "baseline-comparison.md"})["text"]
            self.assertIn("cuda_visible_devices", report)
            spec = self.assignment(row)
            self.assertNotIn("profile_enabled", spec)
        else:
            self.assertEqual(entry["summary"], "90 measured pairs per run. 3 large-queue positions met the template's benefit screen. "
                             "Small-queue guards met: True. Maximum relative difference: 0.00%.")

    def measure_fcfs(self):
        for kind in ("baseline", "replication"):
            row = self.start(kind)
            self.native.finish(self.pilot, row)
            job = self.job(row)
            out = job / "out"
            provenance = (job / "inputs/facts/provenance.json").read_bytes()
            source = json.loads(provenance)
            raw = engine.load(out / "results.json")
            raw.update(source_verified_before_and_after=True, facts_provenance_sha256=digest(provenance),
                       source_sha256={name: f["sha256"] for name, f in source["files"].items()},
                       bench_sha256=digest((job / "inputs/plan/bench.py").read_bytes()),
                       environment={"pinned_commit": source["commit"], "gpu_budget": 0}, cells=[])
            cases = [("empty_list", None, "urv"), ("missing_batch", None, "urv"), ("missing_single", "ValueError", "urv"),
                     ("duplicate_input", None, "uv"), ("duplicate_residency_batch", None, "uv"),
                     ("duplicate_residency_single", None, "uvr")]
            raw["semantics"] = dict(all_checks_passed=True, generic_replacement_equivalent=False, cases=[
                dict(case=case, steps=[dict(exception=err, survivor_ids=list(survivors))], final_pop_identity_order_check_passed=True)
                for case, err, survivors in cases
            ])
            for n in (128, 4096):
                check = dict(length=n - 1, length_check_passed=True, survivor_identity_order_check_passed=True,
                             pop_identity_order_check_passed=True, target_absent_check_passed=True,
                             initial_unique_residency_check_passed=True)
                for position in ("head", "middle", "tail"):
                    raw["cells"].append(dict(n=n, position=position, warmup_verified=True, all_survivor_checks_passed=True,
                        warmup=[dict(A=check, B=check)] * 3, pair_checks=[dict(A=check, B=check)] * 15,
                        pairs=[dict(order=("AB", "BA")[i % 2], a_ns=25000 if n == 4096 else 1000, b_ns=5000 if n == 4096 else 1100)
                               for i in range(15)]))
            raw_bytes = engine.encoded(raw)
            (out / "results.json").write_bytes(raw_bytes)
            (out / "SHA256SUMS").write_text(digest(raw_bytes) + "  results.json\n")
            manifest = engine.load(out / "evidence.json")
            for item in manifest["items"]:
                item["sha256"] = digest((out / item["path"]).read_bytes())
            (out / "evidence.json").write_bytes(engine.encoded(manifest))
            self.advance()
        return row

    def test_single_workflow_copy_and_optional_manifest_preserve_admission(self):
        self.initialize()
        lock = self.pilot.lock()
        self.assertEqual(lock["capabilities"], sorted(PRE_REV6_CAPABILITIES + REV6_CAPABILITIES + ["inference_engine_guardrails"]))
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
        baseline = self.start("baseline")
        self.native.finish(self.pilot, baseline)
        out = self.job(baseline) / "out"
        attachment = out / "remote-profile.json"
        attachment.write_bytes(b"legacy generic attachment")
        manifest = engine.load(out / "evidence.json")
        manifest["items"].append({"id": "legacy-attachment", "path": attachment.name, "sha256": digest(attachment.read_bytes())})
        (out / "evidence.json").write_bytes(engine.encoded(manifest))
        with (out / "report.md").open("a") as report:
            report.write('\n[attachment](remote-profile.json "evidence:legacy-attachment")\n')
        self.advance()
        self.seal("replication")
        baseline, replication = (engine.latest(self.state(), role) for role in ("baseline", "replication"))
        expected = comparison.compare(self.pilot, baseline, replication)
        self.assertEqual((self.root / "comparisons" / (replication["id"] + ".md")).read_bytes(), expected)
        self.assertEqual((self.pilot.store / "stages" / baseline["id"] / "files" / attachment.name).read_bytes(), attachment.read_bytes())
        self.seal("baseline_analysis")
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

    def initialize_remote(self, **kwargs):
        self.initialize(executionTarget={"destination": "fixture", "port": None, "python": "python3",
                                         "workdir": "/fixture", "source_root": "/source"}, **kwargs)

    def fetch_fixture(self, projection, target, identity, mode):
        spec = engine.load(projection / "assignment.json")
        out = self.pilot.work / "jobs" / spec["stage"] / "out"
        raw_name, proof_name = (("remote-smoke.json", "remote-smoke-execution.json") if mode == "smoke"
                                else ("results.json", "remote-execution.json"))
        proof = engine.load(out / proof_name)
        self.assertEqual(proof["identity"], identity)
        return (out / raw_name).read_bytes(), proof

    def fetch_fixture_with_environment(self, projection, target, identity, mode):
        raw, proof = self.fetch_fixture(projection, target, identity, mode)
        if mode == "full":
            spec = engine.load(projection / "assignment.json")
            kind = spec["kind"]
            if kind == "candidate_verification":
                candidate = spec["candidate"]
                source = dict(kind="candidate", candidate_base=candidate["base"], candidate_tree=candidate["tree"])
            else:
                source = dict(kind="checkout", head="1" * 40, dirty=True)
            proof.update(raw_sha256=digest(raw), plan_sha256=spec["parents"]["plan"]["sha256"], environment=dict(
                cuda_visible_devices={"status": "set", "value": "0"} if kind == "replication" else {"status": "unset"},
                source=source,
            ))
            out = self.pilot.work / "jobs" / spec["stage"] / "out"
            (out / "remote-execution.json").write_bytes(remote_experiment.receipt_bytes(proof))
        return raw, proof

    def start_remote_baseline(self, budget=None, approved=None):
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture):
            criteria = (f"Authorize a bounded decode diagnostic for {budget['max_seconds']} seconds" if budget
                        else "Preserve cancellation semantics")
            self.approve_topic(criteria=criteria)
            self.seal("plan", fields={"profile_budget": budget} if budget is not None else None)
            self.seal("review", fields={"profile_budget_approved": approved} if approved is not None else None)
        return self.start("baseline")

    def test_unapproved_profile_stays_disabled_and_alias_cannot_publish(self):
        self.initialize_remote()
        baseline = self.start_remote_baseline({"enabled": True, "max_seconds": 30, "criterion_id": "G1-01"})
        spec = self.assignment(baseline)
        self.assertNotIn("profile_enabled", spec)
        self.native.finish(self.pilot, baseline)
        done = self.native.completed[baseline["id"]]
        identity = {key: done[key] for key in ("run", "task", "dispatch")}
        job = self.job(baseline)
        target = engine.load(job / "inputs/execution-target.json")
        with self.assertRaises(ValueError):
            remote_experiment.get_contract(job, target, identity, "profile")
        (job / "out/REMOTE-PROFILE.JSON").write_bytes(b"unauthorized")
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture):
            self.advance()
        rejection = engine.load(self.pilot.control / "rejected" / baseline["id"] / "decision.json")
        self.assertEqual(rejection["measurement_source"], {**identity, "session": done["session"]})
        self.assertNotIn("profile_source", rejection)

    def test_profile_approval_must_match_the_sealed_plan(self):
        self.initialize_remote()
        self.approve_topic()
        budget = {"enabled": True, "max_seconds": 30, "criterion_id": "G1-01"}
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture):
            self.seal("plan", fields={"profile_budget": budget})
            review = self.seal("review", fields={"profile_budget_approved": {**budget, "max_seconds": 31}})
        self.assertFalse(any(row["role"] == "baseline" for row in self.run["stages"]))
        self.assertTrue((self.pilot.control / "rejected" / review["id"] / "decision.json").is_file())

    def test_fcfs_plan_cannot_enable_diagnostic_profile(self):
        self.initialize_remote(template="fcfs")
        self.approve_topic()
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture):
            plan = self.seal("plan", fields={"profile_budget": {"enabled": True, "max_seconds": 30, "criterion_id": "G1-01"}})
        self.assertTrue((self.pilot.control / "rejected" / plan["id"] / "decision.json").is_file())
        self.assertFalse(any(row["role"] == "review" for row in self.run["stages"]))

    def test_profile_pair_retains_its_original_identity_across_repeated_repair(self):
        self.initialize_remote()
        budget = {"enabled": True, "max_seconds": 30, "criterion_id": "G1-01"}
        baseline = self.start_remote_baseline(budget, budget)
        spec = self.assignment(baseline)
        self.assertEqual(spec["profile_max_seconds"], 30)
        self.native.finish(self.pilot, baseline)
        done = self.native.completed[baseline["id"]]
        identity = {key: done[key] for key in ("run", "task", "dispatch")}
        job = self.job(baseline)
        target = engine.load(job / "inputs/execution-target.json")
        contract, _ = remote_experiment.get_contract(job, target, identity, "profile")
        raw = engine.encoded(dict(identity=identity, mode="profile", status="complete", profiled_component="decode",
                                 workload="bounded", profiler="fixture", timing_denominator="elapsed", observations={"decode": 1}))
        proof = dict(contract, exit_code=0, host="fixture", python="python3", raw_sha256=digest(raw))
        pair = {"remote-profile.json": raw, "remote-profile-execution.json": remote_experiment.receipt_bytes(proof)}
        full_names = ("results.json", "remote-execution.json", "SHA256SUMS", "evidence.json", "report.md")
        full = {name: (job / "out" / name).read_bytes() for name in full_names}
        for name, data in pair.items():
            (job / "out" / name).write_bytes(data)

        def exchange(_target, projected, action, **_kwargs):
            self.assertEqual((projected, action), (contract, "collect"))
            return {"state": "complete", "receipt": proof, "raw": base64.b64encode(raw).decode()}

        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture), patch.object(
            remote_experiment, "exchange", side_effect=exchange
        ):
            self.pilot.confirm_remote(self.pilot.lock(), spec, job, done)
            swapped = job / "out/remote-profile.json"
            swapped.write_bytes(b"swapped after checkpoint")
            with self.assertRaises(ValueError):
                admission.freeze(self.pilot.store, spec, job / "out", {
                    **done, "completed": True, "message_id": done["mail_id"],
                })
            swapped.write_bytes(raw)
            current = baseline
            for _ in range(2):
                with (self.job(current) / "out/report.md").open("a") as report:
                    report.write("\n[missing](missing.json)\n")
                self.advance()
                failure = engine.load(self.pilot.control / "rejected" / current["id"] / "decision.json")
                self.assertEqual(failure["profile_source"], {
                    **identity, "session": done["session"], "files": {name: digest(data) for name, data in pair.items()},
                })
                if self.run.get("gate"):
                    self.assertEqual(self.run["gate"]["choices"], ["revise", "stop"])
                    self.decide("revise")
                current = self.start("baseline")
                self.native.finish(self.pilot, current)
                current_job = self.job(current)
                for name, data in pair.items():
                    self.assertEqual((current_job / "inputs/prior-delivery" / name).read_bytes(), data)
                repair = self.assignment(current)
                with self.assertRaises(ValueError):
                    remote_experiment.get_contract(current_job, target, identity, "profile")
                self.assertEqual(repair["profile_source"], failure["profile_source"])
                for name, data in {**pair, **full}.items():
                    (current_job / "out" / name).write_bytes(data)
            self.advance()
        receipt = engine.sealed_receipt(self.root, engine.latest(self.state(), "baseline"))
        self.assertEqual(receipt["remote_profile"]["identity"], identity)
        self.assertEqual({name: receipt["files"][name] for name in pair}, {name: digest(data) for name, data in pair.items()})
        self.assertNotIn("profile_enabled", self.assignment(self.start("replication")))

    @unittest.skipUnless(os.name == "posix", "symlink fixture")
    def test_quiescent_invalid_profile_is_optional_and_bad_claim_keeps_full_checkpoint(self):
        self.initialize_remote()
        budget = {"enabled": True, "max_seconds": 30, "criterion_id": "G1-01"}
        baseline = self.start_remote_baseline(budget, budget)
        self.native.finish(self.pilot, baseline)
        job = self.job(baseline)
        done = self.native.completed[baseline["id"]]
        spec = self.assignment(baseline)
        # The bridge supplies a terminal profile reply after the formal checkpoint is written.
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture), patch.object(
            remote_experiment, "exchange", return_value={"state": "invalid", "reason": "profile checksum changed"}
        ):
            self.pilot.confirm_remote(self.pilot.lock(), spec, job, done)
            (job / "out/remote-profile.json").symlink_to(job / "out/results.json")
            self.advance()
        rejected = engine.load(self.pilot.control / "rejected" / baseline["id"] / "decision.json")
        self.assertEqual(rejected["measurement_source"]["task"], done["task"])
        self.assertNotIn("profile_source", rejected)
        repair = self.start("baseline")
        self.assertFalse((self.job(repair) / "inputs/prior-delivery/remote-profile.json").exists())

    def check_formal_settlement(self, completion, *, polluted=False):
        self.initialize_remote()
        baseline = self.start_remote_baseline()
        self.native.finish(self.pilot, baseline)
        job = self.job(baseline)
        done = self.native.completed[baseline["id"]]
        if completion == "dispatch":
            driver = NativeDriver(self.pilot.control, invoke=lambda *_a: {"dispatch": {
                "id": done["dispatch"], "taskId": done["task"], "runId": done["run"], "status": "failed",
            }})
            save(driver.file(baseline["id"], "start"), {
                "taskId": done["task"], "dispatchId": done["dispatch"], "session": done["session"],
            })
            self.native.completed[baseline["id"]] = driver.status(baseline["id"])
        elif completion == "worker":
            done.update(native_status="failed", outcome="failed")
        identity = {key: done[key] for key in ("run", "task", "dispatch")}
        contract, _ = remote_experiment.get_contract(job, engine.load(job / "inputs/execution-target.json"), identity, "full")
        result = (job / "out/results.json").read_bytes()
        proof = dict(contract, raw_sha256=digest(result), exit_code=0, host="fixture", python="python3")
        completed = {"state": "complete", "receipt": proof, "raw": base64.b64encode(result).decode()}

        def apply_reply(payload, code=0):
            script = f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({payload!r}); sys.exit({code})"
            with patch.object(remote_experiment, "ssh_argv", return_value=[sys.executable, "-B", "-c", script]):
                return engine.operate(self.root, "collect", {})

        rejected = self.pilot.control / "rejected" / baseline["id"] / "decision.json"
        if completion != "completed":
            for payload, code in [(b"SSH welcome banner", 0), (b'{"state":"complete"}', 0),
                                  (b'{"state":"failed"}', 0), (b"", 255), (b'{"state":"absent"}', 0),
                                  (json.dumps(completed).encode(), 0)]:
                self.assertEqual(apply_reply(payload, code)["status"], "blocked")
                self.assertFalse(rejected.exists())
            self.assertEqual(apply_reply(b'{"state":"pending"}')["status"], "running")
        reply = {"state": "failed", "reason": "supervisor abandoned"} if completion == "worker" else {
            "state": "invalid", "reason": "remote result changed after completion",
        }
        if polluted:
            marked = engine.encoded({**json.loads(result), "profiled": True})
            reply = {**completed, "raw": base64.b64encode(marked).decode(),
                     "receipt": {**proof, "raw_sha256": digest(marked)}}
        state = apply_reply(json.dumps(reply).encode())
        self.assertEqual((state["gate"]["id"], state["gate"]["choices"]), ("review_budget", ["stop"]))
        self.assertNotIn("measurement_source", engine.load(rejected))
        self.assertEqual(sum(row["role"] == "baseline" for row in state["stages"]), 1)

    def test_failed_dispatch_uses_only_valid_quiescent_terminal_remote_envelopes(self):
        self.check_formal_settlement("dispatch")

    def test_failed_worker_done_uses_only_valid_quiescent_terminal_remote_envelopes(self):
        self.check_formal_settlement("worker")

    def test_formal_pollution_cannot_be_repaired_with_a_clean_looking_local_copy(self):
        self.check_formal_settlement("completed", polluted=True)

    def test_quiescent_invalid_formal_result_stops_even_after_successful_worker(self):
        self.check_formal_settlement("completed")

    def test_guarded_local_pollution_is_rejected_at_all_publication_boundaries(self):
        self.initialize()
        self.approve_topic()
        self.seal("plan")
        self.seal("review")
        row = self.start("baseline")
        self.native.finish(self.pilot, row)
        out = self.job(row) / "out"
        path = out / "results.json"
        path.write_bytes(engine.encoded({**engine.load(path), "profiled": True}))
        raw_sha = digest(path.read_bytes())
        (out / "SHA256SUMS").write_text(raw_sha + "  results.json\n")
        manifest = engine.load(out / "evidence.json")
        for item in manifest["items"]:
            item["sha256"] = digest((out / item["path"]).read_bytes())
        (out / "evidence.json").write_bytes(engine.encoded(manifest))
        spec = self.assignment(row)
        done = self.native.completed[row["id"]]
        with self.assertRaisesRegex(ValueError, "profiled"):
            evidence.check_measurement(out, {item["id"]: item for item in manifest["items"]}, spec, done)
        with self.assertRaisesRegex(ValueError, "profiled"):
            admission.freeze(self.pilot.store, spec, out, {**done, "completed": True, "message_id": done["mail_id"]})
        with self.assertRaisesRegex(ValueError, "profiled"):
            self.pilot.settle(row["id"])
        rejected = self.pilot.control / "rejected" / row["id"] / "decision.json"
        self.assertNotIn("measurement_source", engine.load(rejected))

    def test_remote_verification_waits_for_approval_of_the_same_candidate(self):
        self.initialize_remote()
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture_with_environment):
            self.approve_topic()
            self.develop()
            self.seal("design")
            self.seal("design_review")
            rejected = self.seal("implementation")
            self.assertEqual(self.run["phase"], "candidate_checks")
            self.assertEqual(self.run["stages"][-1]["role"], "code_review")
            rejected_review = self.seal("code_review", rejected=True)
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
            self.assertIn("source_base_provenance", gate["summary"])
            self.assertIn("baseline_source_dirty", gate["summary"])
            self.assertFalse(any(row["role"] == "assessment" for row in self.run["stages"]))
            self.assertEqual([(entry["stage"], entry["kind"]) for entry in self.ledger()[-6:]], [
                (rejected["id"], "candidate"), (rejected_review["id"], "code_review"),
                (revision["id"], "candidate"), (approved_review["id"], "code_review"),
                (verified["id"], "verification"), (verified["id"], "clean_delivery"),
            ])
            handoff = engine.load(self.job(verified) / "out/handoff.json")
            candidate = handoff["candidate_sha"]
            request = {"stageId": verified["id"], "name": "delivery-summary.md"}
            delivery = engine.operate(self.root, "artifact", request)["text"]
            self.assertIn(candidate, delivery)
            self.assertIn("G1-01", delivery)
            self.assertIn("met", delivery)
            self.assertIn("fixture record", delivery)
            self.assertIn("verification-log", delivery)
            self.assertIn(self.assignment(verified)["candidate"]["tree"], delivery)
            state = self.state()
            stage = engine.stage_by_id(state, verified["id"])
            engine.finish_phase(self.root, state, [stage])
            self.assertEqual(stage["artifacts"].count("delivery-summary.md"), 1)
            self.assertEqual(stage["deliverySummarySha"], digest(delivery.encode()))
            self.assertEqual(sum(r["kind"] == "clean_delivery" for r in state["ledger"]), 1)
            replication = self.stage("replication")
            g2 = engine.operate(self.root, "artifact", {"stageId": replication["id"], "name": "baseline-comparison.md"})["text"]
            self.assertIn("cuda_visible_devices", g2)
            self.assertIn("cuda_visible_devices", next(entry["summary"] for entry in self.ledger() if entry["kind"] == "baseline"))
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
            self.assertEqual((self.job(meta_review) / "inputs/experiments.tsv").read_bytes(),
                             experiment_ledger.read_ledger_bytes(self.state()))

    def test_ssh_assessment_environment_uses_the_baseline_pinned_by_verification(self):
        self.initialize_remote()
        with patch.object(remote_experiment, "fetch_result", side_effect=self.fetch_fixture_with_environment):
            self.approve_topic()
            self.develop()
            self.seal("design")
            self.seal("design_review")
            self.seal("implementation")
            self.seal("code_review")
            verified = self.seal("candidate_verification", verification="failed")
        state = self.state()
        state["stages"].append({"id": "later-baseline", "role": "baseline", "status": "sealed", "sha256": "a" * 64})
        self.write_state(state)
        assessment = self.seal("assessment")
        note = (self.job(assessment) / "inputs/environment-check.md").read_text()
        candidate_tree = self.assignment(verified)["candidate"]["tree"]
        for field in ("source_base_provenance", "baseline_source_dirty"):
            self.assertIn(field, note)
            self.assertIn(field, self.ledger()[-1]["summary"])
            self.assertIn(field, self.run["gate"]["summary"])
        self.assertIn(candidate_tree, note)
        self.assertEqual(self.run["gate"]["choices"], ["revise", "revise_design", "archive"])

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
        self.assertEqual([(entry["stage"], entry["kind"]) for entry in self.ledger()[-3:]], [
            (review["id"], "code_review"), (verified["id"], "verification"), (assessment["id"], "assessment"),
        ])
        candidate = engine.load(self.job(author) / "out/handoff.json")["candidate_sha"][:12]
        self.assertEqual(self.ledger()[-1]["commit"], candidate)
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
            self.assertFalse((inputs / "references").exists())
            self.assertFalse((inputs / "experiments.tsv").exists())
            self.assertNotIn(str(self.workspace), (inputs / "decisions.json").read_text())
        arbiter = self.start("design_arbiter")
        self.assertEqual((arbiter["model"], arbiter["provider"]), ("gpt-6.2-astra", "codex"))
        job = self.job(arbiter)
        assignment = self.assignment(arbiter)
        self.assertEqual(assignment["blind_proposals"]["target_phase"], "design")
        self.assertEqual(assignment["blind_proposals"]["pair"], a["pair"])
        mounted = tree_files(job / "inputs")
        self.assertEqual({name for name in mounted if name.startswith("references/")}, {"references/arbiter-graft-guide.md"})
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
                              ({"rationale": "x" * 4001}, "rationale"),
                              ({"base_proposal": None}, "needs a base_proposal"),
                              ({"adopted_from_b": ["one", "two", "three"]}, "one or two non-base grafts"),
                              ({"preferred": "proposal_a"}, "cannot adopt non-base points"),
                              ({"preferred": "proposal_a", "adopted_from_b": [], "base_proposal": "proposal_b"},
                               "base_proposal must match"),
                              ({"rejected_points": None}, "rejected_points must list"),
                              ({"rejected_points": ["text"]}, "proposal slot"),
                              ({"rejected_points": [{"proposal": "proposal_b", "idea": "test", "reason": " "}]},
                               "nonblank reason")):
            self.native.finish(self.pilot, arbiter, fields=fields)
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, error):
                development.validate(assignment, job / "out", self.native.status(arbiter["id"]), self.pilot.store)
        for fields in (
            {"adopted_from_b": ["restart check", "fallback check"],
             "rejected_points": [{"proposal": "proposal_b", "idea": "second state index", "reason": "duplicate ownership"}]},
            {"preferred": "proposal_a", "adopted_from_b": [], "rejected_points": []},
        ):
            self.native.finish(self.pilot, arbiter, fields=fields)
            self.assertEqual(development.validate(assignment, job / "out", self.native.status(arbiter["id"]), self.pilot.store), {})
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
        self.assertTrue((inputs / "arbiter/handoff.json").is_file())
        self.assertEqual(set(tree_files(inputs / "references")), {
            "benchmark-checklist.md", "arbiter-graft-guide.md", "inference-engine-guide.md",
        })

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
        self.assertEqual(set(tree_files(self.job(first) / "inputs/references")),
                         {"benchmark-checklist.md", "arbiter-graft-guide.md"})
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
            reviewer = self.seal("design_review", rejected=True, fields={"findings": [execution_proof()]},
                                 smoke_log={"commands": [{"command": SMOKE_COMMAND, "rc": 2}]})
            self.assertFalse((self.pilot.store / "remote-verifications" / (reviewer["id"] + ".json")).exists())
            self.assertEqual(self.run["phase"], "design")
            design = deliver("design")
            approved = deliver("design_review")
            self.assert_parent(approved, "design", design)
        self.assertEqual(remote_checks, ["design", "design", "design_review"])
        self.assertEqual((self.workspace / "item.py").read_text(), "uncommitted edit on the SSH source")
        self.assertEqual(self.run["phase"], "implementation")

    def test_antigravity_swarm_design_lifecycle_and_fork(self):
        self.initialize(opusProvider="antigravity_swarm", opusModel="gemini-4-neon", designRoute="dual", skipFacts=True)
        lock = self.pilot.lock()
        self.assertIn(stage_catalog.SWARM_DESIGN_CAPABILITY, lock["capabilities"])
        self.assertIn(stage_catalog.SWARM_DESIGN_GUIDE, lock["references"])
        self.seal("research_codebase")
        self.seal("research_external")
        self.seal("metrics")
        self.decide("approve", criteria="Measure TTFT with p99 <= 50ms.")
        gemini_draft = self.start("gemini_draft")
        opus_draft = self.start("opus_draft")
        self.assertEqual(self.native.dispatched[gemini_draft["id"]]["route"], "gemini")
        self.assertEqual(self.native.dispatched[opus_draft["id"]]["route"], "opus")
        self.assertEqual((opus_draft["provider"], opus_draft["model"]), ("antigravity", "gemini-4-neon"))
        self.assertTrue(opus_draft.get("designSwarm"))
        self.assertNotIn("designSwarm", gemini_draft)
        self.assertTrue(self.assignment(opus_draft).get("design_swarm"))
        self.assertEqual(self.assignment(opus_draft).get("effort"), "xhigh")
        self.assertNotIn("design_swarm", self.assignment(gemini_draft))
        self.assertNotIn("effort", self.assignment(gemini_draft))
        # Blind-draft neutral inputs must remain symmetric across both authors.
        self.assertFalse((self.job(opus_draft) / "inputs/references" / stage_catalog.SWARM_DESIGN_GUIDE).exists())
        opus_prompt = (self.pilot.control / "specs" / (opus_draft["id"] + ".txt")).read_text()
        self.assertIn("/swarm", opus_prompt)
        self.assertIn("swarm kill", opus_prompt)
        self.native.finish(self.pilot, gemini_draft)
        self.native.finish(self.pilot, opus_draft)
        self.advance()
        self.seal("design_arbiter")
        plan = self.start("plan")
        self.assertEqual(self.native.dispatched[plan["id"]]["route"], "opus")
        self.assertTrue(plan.get("designSwarm"))
        self.assertTrue(self.assignment(plan).get("design_swarm"))
        self.assertEqual(self.assignment(plan).get("effort"), "xhigh")
        self.assertTrue((self.job(plan) / "inputs/references" / stage_catalog.SWARM_DESIGN_GUIDE).is_file())
        self.assertIn(stage_catalog.SWARM_DESIGN_GUIDE,
                      (self.pilot.control / "specs" / (plan["id"] + ".txt")).read_text())
        # Swarm design stages allow 1200s before flagging waiting_worker_receipt as stalled.
        with patch.object(engine, "now", return_value="2026-11-27T01:15:00+00:00"):
            old = 1795741200000  # 2026-11-27 01:00 UTC (900s before now)
            self.native.completed[plan["id"]] = {
                "state": "pending", "lastActivityAt": old,
                "wait": {"kind": "waiting_worker_receipt", "endedAt": old},
            }
            self.advance()
            self.assertNotIn("stalled", self.stage("plan")["wait"])
        with patch.object(engine, "now", return_value="2026-11-27T01:20:00+00:00"):
            self.advance()
            self.assertTrue(self.stage("plan")["wait"].get("stalled"))
        # Technical repair drops swarm mode and omits the swarm guide.
        self.native.finish(self.pilot, plan)
        (self.job(plan) / "out/bench.py").unlink()
        self.advance()
        repair = self.start("plan")
        self.assertNotEqual(repair["id"], plan["id"])
        self.assertNotIn("designSwarm", repair)
        self.assertNotIn("design_swarm", self.assignment(repair))
        self.assertEqual(self.assignment(repair).get("effort"), "xhigh")
        self.assertFalse((self.job(repair) / "inputs/references" / stage_catalog.SWARM_DESIGN_GUIDE).exists())

    def test_codex_and_non_swarm_runs_preserve_baseline_lock_and_routes(self):
        self.initialize(opusProvider="codex", opusModel="gpt-6.2-astra", skipFacts=True)
        lock = self.pilot.lock()
        self.assertNotIn(stage_catalog.SWARM_DESIGN_CAPABILITY, lock["capabilities"])
        self.assertNotIn(stage_catalog.SWARM_DESIGN_GUIDE, lock["references"])
        self.seal("research_codebase")
        self.seal("research_external")
        metrics = self.start("metrics")
        self.assertEqual(self.native.dispatched[metrics["id"]]["route"], "astra")
        self.seal("metrics")
        self.decide("approve", criteria="Measure latency.")
        plan = self.start("plan")
        self.assertEqual(self.native.dispatched[plan["id"]]["route"], "opus")
        self.assertEqual((plan["provider"], plan["model"]), ("codex", "gpt-6.2-astra"))
        self.assertNotIn("designSwarm", plan)
        self.assertNotIn("design_swarm", self.assignment(plan))
        self.assertNotIn("effort", self.assignment(plan))
        self.seal("plan")
        self.seal("review")
        self.seal("baseline")
        self.seal("replication")
        self.seal("baseline_analysis")
        # Forking a non-swarm baseline into Antigravity Swarm enables swarm for post-G2 design.
        fork_root = self.root.parent / "fork-swarm"
        forked = engine.operate(fork_root, "fork", {
            "id": "infra-fork-swarm", "workspaceId": "folder-x", "workspace": str(self.workspace),
            "runId": "run_fork_swarm", "terminal": "terminal_fork",
            "sourceRoot": str(self.root), "designRoute": "single",
            "opusProvider": "antigravity_swarm", "opusModel": "gemini-4-neon",
        })
        fork_pilot = Pilot(fork_root)
        fork_lock = fork_pilot.lock()
        self.assertIn(stage_catalog.FORK_CAPABILITY, fork_lock["capabilities"])
        self.assertIn(stage_catalog.SWARM_DESIGN_CAPABILITY, fork_lock["capabilities"])
        self.assertIn(stage_catalog.SWARM_DESIGN_GUIDE, fork_lock["references"])
        imported_plan = next(row for row in forked["stages"] if row["role"] == "plan")
        self.assertNotIn("designSwarm", imported_plan)
        gate = forked["gate"]
        forked = engine.operate(fork_root, "decide", {
            "gate": gate["id"], "token": gate["token"], "decision": "develop",
            "repository": str(self.workspace),
        })
        forked = engine.operate(fork_root, "advance", {})
        design = next(row for row in forked["stages"] if row["role"] == "design")
        self.assertEqual((design["provider"], design["model"]), ("antigravity", "gemini-4-neon"))
        self.assertTrue(design.get("designSwarm"))
        self.assertTrue(engine.load(fork_pilot.spec_file(design["id"])).get("design_swarm"))
        self.assertEqual(engine.load(fork_pilot.spec_file(design["id"])).get("effort"), "xhigh")
        self.assertTrue((fork_pilot.work / "jobs" / design["id"] / "inputs/references"
                         / stage_catalog.SWARM_DESIGN_GUIDE).is_file())

    def test_coordinator_override_preserves_lock_and_source_baseline(self):
        self.frozen_source()
        seen_from = []

        def invoke(command, *args):
            self.assertEqual(command, "worker-start")
            seen_from.append(args[args.index("--from") + 1])
            return {"dispatchId": "disp_ov", "taskId": "task_ov", "runId": "run_fixture"}

        driver = NativeDriver(self.pilot.control, invoke)
        prompt = self.pilot.control / "override.prompt.txt"
        prompt.write_text("Check override provenance")
        with patch.dict(
            os.environ,
            {
                "ORCA_AI_INFRA_COORDINATOR_RUN": "run_fixture",
                "ORCA_AI_INFRA_COORDINATOR_TERMINAL": "term_rebound",
            },
            clear=False,
        ):
            driver.dispatch("post_baseline_stage", "astra", prompt, [])
        self.assertEqual(seen_from, ["term_rebound"])
        self.assertEqual(engine.load(self.pilot.control / "run-meta.json")["terminal"], "terminal_fixture")
        self.assertTrue(self.pilot.lock())
        baseline_snapshot.verify_source_baseline(self.root)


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

    def test_antigravity_swarm_passes_xhigh_effort_and_rejects_mismatched_effective_effort(self):
        session = "00000000-1111-4222-aaaa-333333333333"
        with tempfile.TemporaryDirectory() as temporary:
            control = Path(temporary)
            save(
                control / "run-meta.json",
                {
                    "run": "r",
                    "terminal": "t",
                    "workspaceId": "w",
                    "opusProvider": "antigravity_swarm",
                    "opusModel": "gemini-4-neon",
                },
            )
            save(control / "specs" / "plan.json", {"stage": "plan", "kind": "plan", "effort": "xhigh"})
            save(control / "specs" / "plan_v2.json", {"stage": "plan_v2", "kind": "plan", "effort": "xhigh"})
            save(control / "specs" / "gemini.json", {"stage": "gemini", "kind": "gemini_draft"})
            save(control / "specs" / "legacy.json", {"stage": "legacy", "kind": "plan"})
            save(control / "specs" / "review.json", {"stage": "review", "kind": "review"})

            started = {}
            launch_by_dispatch = {}
            dispatch_meta = {}
            counter = 0

            def invoke(command, *args):
                nonlocal counter
                if command == "worker-start":
                    counter += 1
                    title = args[args.index("--task-title") + 1]
                    stage = title.split(" · ", 1)[1]
                    started[stage] = list(args)
                    dispatch_id, task_id = f"d{counter}", f"t{counter}"
                    dispatch_meta[dispatch_id] = (stage, task_id, None)
                    return {"dispatchId": dispatch_id, "taskId": task_id, "model": args[args.index("--model") + 1]}
                if command == "send":
                    counter += 1
                    title = args[args.index("--subject") + 1]
                    stage = title.split(" · ", 1)[1]
                    parent = args[args.index("--to") + 1].removeprefix("dispatch:")
                    dispatch_id, task_id = f"d{counter}", f"t{counter}"
                    dispatch_meta[dispatch_id] = (stage, task_id, parent)
                    return {"dispatchId": dispatch_id, "taskId": task_id}
                if command == "worker-show":
                    dispatch_id = args[args.index("--dispatch") + 1]
                    stage, task_id, parent = dispatch_meta[dispatch_id]
                    return {
                        "dispatch": {
                            "id": dispatch_id,
                            "taskId": task_id,
                            "runId": "r",
                            "completedAt": "now",
                            "processIncarnation": "structured:" + session,
                            "followUpOf": parent,
                        },
                        "worker": {"startOptions": {"launch": launch_by_dispatch[stage]}},
                    }
                if command == "task-list":
                    return {"tasks": [{"id": task_id, "status": "completed"} for _, task_id, _ in dispatch_meta.values()]}
                if command == "inbox":
                    return {
                        "messages": [
                            {
                                "id": f"m-{dispatch_id}",
                                "type": "worker_done",
                                "payload": {"taskId": task_id, "dispatchId": dispatch_id, "outcome": "succeeded"},
                            }
                            for dispatch_id, (_, task_id, _) in dispatch_meta.items()
                        ]
                    }
                raise AssertionError(command)

            driver = NativeDriver(control, invoke)
            prompt = control / "prompt.txt"
            prompt.write_text("Design plan")

            driver.dispatch("plan", "opus", prompt, [])
            self.assertEqual(started["plan"][started["plan"].index("--agent") + 1], "antigravity")
            self.assertEqual(started["plan"][started["plan"].index("--model") + 1], "gemini-4-neon")
            self.assertEqual(started["plan"][started["plan"].index("--effort") + 1], "xhigh")

            for bad_effective in (
                {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"},
                {"agent": "antigravity", "model": "gemini-4-neon", "effort": None},
                {"agent": "antigravity", "model": "gemini-4-neon"},
            ):
                launch_by_dispatch["plan"] = {"effective": bad_effective}
                with self.assertRaisesRegex(ValueError, "Unexpected native launch effort"):
                    driver.status("plan")

            launch_by_dispatch["plan"] = {
                "effective": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "xhigh"}
            }
            settled = driver.status("plan")
            self.assertEqual((settled["provider"], settled["model"], settled["effort"]), ("antigravity", "gemini-4-neon", "xhigh"))

            # Follow-up rejects a downgraded effort and preserves xhigh when a resumed chat omits effort.
            driver.dispatch("plan_v2", "opus", prompt, [], follow="plan")
            launch_by_dispatch["plan_v2"] = {
                "effective": {"agent": "antigravity", "model": "gemini-4-neon", "effort": "high"}
            }
            with self.assertRaisesRegex(ValueError, "Unexpected native launch effort"):
                driver.status("plan_v2")
            launch_by_dispatch["plan_v2"] = {"effective": {"agent": "antigravity", "model": "gemini-4-neon"}}
            self.assertEqual(driver.status("plan_v2")["effort"], "xhigh")

            # Gemini route, legacy spec without effort, and codex default medium all preserve prior behavior.
            driver.dispatch("gemini", "gemini", prompt, [])
            self.assertNotIn("--effort", started["gemini"])
            launch_by_dispatch["gemini"] = {"effective": {"agent": "antigravity", "model": "gemini-4-neon"}}
            self.assertNotIn("effort", driver.status("gemini"))

            driver.dispatch("legacy", "opus", prompt, [])
            self.assertNotIn("--effort", started["legacy"])
            launch_by_dispatch["legacy"] = {"effective": {"agent": "antigravity", "model": "gemini-4-neon"}}
            self.assertNotIn("effort", driver.status("legacy"))

            driver.dispatch("review", "astra", prompt, [])
            self.assertEqual(started["review"][started["review"].index("--effort") + 1], "medium")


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
                "profiled=True,"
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
                self.assertNotIn("guardrails", receipt)
                self.assertTrue(json.loads(raw)["profiled"])
                self.assertEqual(json.loads(raw)["candidate"], sha)
                self.assertEqual((source / "behavior.txt").read_text(), "baseline")
                (job / "inputs/candidate/candidate.patch").write_bytes(b"changed")
                with self.assertRaisesRegex(ValueError, "patch"):
                    remote_experiment.deliver(job, "run", identity, "full", 0)
                self.assertEqual(
                    len([path for path in (root / "remote/.orca-vllm-experiments").iterdir() if path.is_dir()]), 1
                )


@unittest.skipUnless(os.name == "posix", "POSIX SSH runner")
class RemoteProcessLeases(unittest.TestCase):
    def wait_for(self, predicate):
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if value := predicate():
                return value
            time.sleep(0.03)
        self.fail("remote process did not reach the expected state")

    def test_environment_capture_ignores_inherited_git_routing_and_preserves_cuda_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine.git(root, "init", "-q")
            tracked = root / "tracked"
            tracked.write_text("base")
            engine.git(root, "add", tracked.name)
            engine.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                       "commit", "-qm", "Base")
            head = engine.git(root, "rev-parse", "HEAD").decode().strip()
            tracked.write_text("changed")
            nested = root / "nested"
            nested.mkdir()
            env = dict(os.environ, GIT_DIR=str(root / ".git"), GIT_CEILING_DIRECTORIES=str(nested))
            env.pop("CUDA_VISIBLE_DEVICES", None)
            hidden = remote_worker.capture_environment(env, str(nested), None)
            self.assertEqual(hidden["source"], {"kind": "unavailable"})
            self.assertEqual(hidden["cuda_visible_devices"], {"status": "unset"})
            env["GIT_DIR"] = str(root / "missing-git-dir")
            for mask in ("", "0"):
                observation = remote_worker.capture_environment(dict(env, CUDA_VISIBLE_DEVICES=mask), str(root), None)
                self.assertEqual(observation["cuda_visible_devices"], {"status": "set", "value": mask})
                self.assertEqual(observation["source"], {"kind": "checkout", "head": head, "dirty": True})

    def test_watchdog_outlives_supervisor_and_full_launch_reconciles_its_workdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bench = b"""import json, os, sys, time
from pathlib import Path
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
mode = args['--mode']
if mode == 'profile':
    assert os.environ['ORCA_PROFILE_MODE'] == '1'
    attempt = json.loads(Path('.attempt.lock').read_bytes())
    assert attempt == json.loads(Path('../.runner.lock').read_bytes())
    assert attempt['pgid'] == os.getpgrp() == os.getpid() and attempt['start_token']
    assert attempt['attempt_token'] == os.environ['ORCA_ATTEMPT_ID']
    assert attempt['deadline'] > attempt['started_at']
    Path('exec.ready').write_text(str(os.getppid()))
    while True:
        time.sleep(1)
assert 'ORCA_PROFILE_MODE' not in os.environ
assert 'VLLM_TORCH_PROFILER_DIR' not in os.environ
identity = {k: args['--'+k] for k in ('run', 'task', 'dispatch')}
Path(args['--out']).write_text(json.dumps(dict(mode=mode, status='complete', identity=identity)))
"""
            common = dict(stage="baseline", kind="baseline", guardrails=True, identity={
                "run": "run", "task": "task", "dispatch": "dispatch",
            }, source_root=None, bench_sha256=digest(bench), facts_sha256={})
            profile = dict(common, mode="profile", profile_timeout_seconds=4)
            full = dict(common, mode="full")

            def exchange(contract, action="start"):
                files = {"bench.py": bench} if action == "start" else None
                return remote_experiment.exchange({"workdir": str(root), "python": sys.executable},
                                                   contract, action, files, raise_on_failed=False)

            workdir = root / ".orca-vllm-experiments"
            directory = workdir / remote_worker.identity_key(profile)
            full_dir = workdir / remote_worker.identity_key(full)
            with patch.dict(os.environ, {"ORCA_PROFILE_MODE": "1", "VLLM_TORCH_PROFILER_DIR": "test"}), patch.object(
                remote_experiment, "ssh_argv", side_effect=lambda _target, argv: argv
            ):
                self.assertEqual(exchange(profile)["state"], "pending")
                ready = directory / "exec.ready"
                try:
                    runner = int(self.wait_for(lambda: ready.read_text() if ready.exists() else None))
                    meta_bytes = (workdir / ".runner.lock").read_bytes()
                    meta = json.loads(meta_bytes)
                    self.assertTrue("--watchdog " + str(directory.resolve()) in remote_worker._ps("-axww", "-o", "command="))
                    self.assertEqual(exchange(full)["state"], "busy")
                    self.assertFalse(full_dir.exists())
                    (directory / "contract.json").write_bytes(b"invalid")
                    self.assertEqual(exchange(profile)["state"], "pending")
                    os.kill(runner, signal.SIGKILL)
                    def supervision_released():
                        try:
                            fd = remote_worker._acquire(directory / ".attempt.lock")
                        except BlockingIOError:
                            return False
                        os.close(fd)
                        return True

                    self.wait_for(supervision_released)
                    with self.assertRaises(BlockingIOError):
                        remote_worker._acquire(workdir / ".runner.lock")
                    failed = directory / "failed.json"
                    self.wait_for(failed.is_file)
                    self.assertEqual((workdir / ".runner.lock").read_bytes(), meta_bytes)
                    self.assertEqual((directory / ".attempt.lock").read_bytes(), b"")
                    self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "dead")
                    self.assertIn(exchange(full)["state"], ("pending", "complete"))
                    self.wait_for((full_dir / "receipt.json").is_file)
                    def collect_full():
                        reply = exchange(full, "collect")
                        return reply if reply["state"] != "pending" else None

                    reply = self.wait_for(collect_full)
                    self.assertEqual(reply["state"], "complete")
                    self.assertIn("environment", reply["receipt"])
                    self.assertEqual(exchange(profile, "collect")["state"], "invalid")
                    (full_dir / "results.json").write_bytes(b"changed")
                    self.assertEqual(exchange(full, "collect")["state"], "invalid")
                finally:
                    lease = workdir / ".runner.lock"
                    if lease.exists() and (raw := lease.read_bytes()):
                        attempt = json.loads(raw)
                        if remote_worker._pgid_owned_by_attempt(attempt) == "owned":
                            os.killpg(attempt["pgid"], signal.SIGKILL)

    def test_single_thread_zombie_does_not_hold_orphaned_workdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.buffer.read()"],
                                     stdin=subprocess.PIPE, start_new_session=True)
            try:
                token = remote_worker._pid_start_token(child.pid)
                child.stdin.close()
                self.wait_for(lambda: (sample and any(pid == child.pid and state.startswith("Z") and threads == 1
                                                       for pid, state, threads, _ in sample[0]))
                              if (sample := remote_worker._sample_pgid(child.pid)) else None)
                root = Path(tmp)
                fd = remote_worker._acquire(root / ".runner.lock")
                remote_worker._write_lease(fd, dict(pgid=child.pid, pid=child.pid,
                                                   start_token=token, attempt_token="fixture"))
                os.close(fd)
                fd = remote_worker._workdir_lease(root)
                try:
                    self.assertIsNone(remote_worker._lease_meta(fd))
                finally:
                    os.close(fd)
            finally:
                child.wait(timeout=5)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux procfs thread-group fixture")
    def test_linux_zombie_leader_with_executing_thread_owns_its_group(self):
        child = subprocess.Popen([sys.executable, "-B", "-c",
                                  "import ctypes, threading, time; threading.Thread(target=time.sleep, args=(25,)).start(); "
                                  "ctypes.CDLL(None).pthread_exit(None)"], start_new_session=True)
        try:
            def zombie_leader():
                group, state, threads, token = remote_worker._linux_stat(child.pid)
                return token if group == child.pid and state == "Z" and threads == 2 else None

            token = self.wait_for(zombie_leader)
            meta = dict(pgid=child.pid, pid=child.pid, start_token=token, attempt_token="fixture")
            self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "owned")
        finally:
            child.kill()
            child.wait(timeout=5)

    def test_unstable_zombie_membership_and_empty_snapshot_remain_unresolved(self):
        pid = 99999
        meta = dict(pgid=pid, pid=pid, start_token="first", attempt_token="fixture")
        zombie = (pid, "Z", 1, "first")
        with patch.object(remote_worker.os, "killpg"), patch.object(remote_worker, "_sample_pgid") as sample:
            sample.return_value = ([], 0)
            self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "unresolved")
            sample.side_effect = [([zombie], 0), ([(pid, "Z", 2, "first")], 0)]
            self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "owned")
            sample.side_effect = [([zombie], 0), ([(pid + 1, "R", 1, "replacement")], 1)]
            with patch.object(remote_worker, "_attempt_environment", return_value=True):
                self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "owned")
            sample.side_effect = [([zombie], 0)] + [([zombie], 1)] * 3
            self.assertEqual(remote_worker._pgid_owned_by_attempt(meta), "unresolved")


class NativeDriverResilience(unittest.TestCase):
    def test_repeated_not_sent_dependency_failure_and_coordinator_override(self):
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
            engine.operate(
                root,
                "create",
                {
                    "id": "resilience-fixture",
                    "workspaceId": "ws-1",
                    "workspace": str(workspace),
                    "goal": "Verify coordinator override and NotSent ordering",
                    "runId": "run_resilience",
                    "terminal": "term_original",
                },
            )
            pilot = Pilot(root)
            prompt = pilot.control / "stage.prompt.txt"
            prompt.write_text("Run stage")
            calls = []
            failures_remaining = 2

            def invoke(command, *args):
                nonlocal failures_remaining
                calls.append((command, list(args)))
                if command == "worker-start" and failures_remaining > 0:
                    failures_remaining -= 1
                    raise NotSent("consumer_fenced: coordinator closed")
                if command == "worker-start":
                    return {"dispatchId": "disp_ok", "taskId": "task_ok", "runId": "run_resilience"}
                raise AssertionError(command)

            driver = NativeDriver(pilot.control, invoke)
            save(driver.file("dep_stage", "done"), {"task": "task_dep", "dispatch": "disp_dep", "native_status": "completed"})

            # Repeated NotSent preserves not-sent.json and removes any stale error.json.
            driver.file("s1", "error").write_text('{"requestId":"stale","error":"old"}\n')
            for _ in range(2):
                with self.assertRaises(NotSent):
                    driver.dispatch("s1", "astra", prompt, ["dep_stage"])
                self.assertTrue(driver.file("s1", "not-sent").is_file())
                self.assertFalse(driver.file("s1", "error").exists())

            # Dependency lookup failure before invoke must NOT unlink not-sent.json.
            with self.assertRaises(FileNotFoundError):
                driver.dispatch("s1", "astra", prompt, ["missing_dep"])
            self.assertTrue(driver.file("s1", "not-sent").is_file())

            # Mismatched run or allow_coordinator_override=False ignores env override.
            with patch.dict(
                os.environ,
                {
                    "ORCA_AI_INFRA_COORDINATOR_RUN": "run_other",
                    "ORCA_AI_INFRA_COORDINATOR_TERMINAL": "term_rebound",
                },
                clear=False,
            ):
                self.assertEqual(driver.coordinator_terminal(), "term_original")
            with patch.dict(
                os.environ,
                {
                    "ORCA_AI_INFRA_COORDINATOR_RUN": "run_resilience",
                    "ORCA_AI_INFRA_COORDINATOR_TERMINAL": "term_rebound",
                },
                clear=False,
            ):
                strict_driver = NativeDriver(pilot.control, invoke, allow_coordinator_override=False)
                self.assertEqual(strict_driver.coordinator_terminal(), "term_original")
                start = driver.dispatch("s1", "astra", prompt, ["dep_stage"])

            self.assertEqual((start["dispatchId"], start["taskId"]), ("disp_ok", "task_ok"))
            self.assertFalse(driver.file("s1", "not-sent").exists())
            last_cmd, last_args = calls[-1]
            self.assertEqual(last_cmd, "worker-start")
            self.assertEqual(last_args[last_args.index("--from") + 1], "term_rebound")

            # Provenance stays immutable and verifiable after coordinator override.
            self.assertEqual(engine.load(pilot.control / "run-meta.json")["terminal"], "term_original")
            self.assertTrue(pilot.lock())

    def test_uncertain_failure_preserves_error_and_reconciles_completed_and_pending(self):
        session_uuid = "11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as folder:
            control = Path(folder)
            save(
                control / "run-meta.json",
                {
                    "run": "run_rec",
                    "terminal": "term_old",
                    "workspaceId": "ws-1",
                    "opusProvider": "claude",
                    "opusModel": "opus",
                },
            )
            prompt = control / "draft.txt"
            prompt.write_text("Write design")

            calls = []
            mode = {"phase": "fail"}

            def invoke(command, *args):
                calls.append((command, list(args)))
                if command == "worker-start":
                    if mode["phase"] == "fail":
                        raise RuntimeError("transport dropped after submit")
                    raise AssertionError("reconciliation must never re-invoke worker-start")
                if command == "request-show":
                    return mode["request_show"]
                if command == "task-list":
                    return {"tasks": mode.get("tasks", [])}
                if command == "worker-show":
                    return mode["worker_show"]
                if command == "worker-keep-open":
                    if mode.get("fail_keep_open"):
                        raise RuntimeError("best-effort keep-open failure")
                    return {"ok": True}
                if command == "inbox":
                    return {
                        "messages": [
                            {
                                "id": "m1",
                                "type": "worker_done",
                                "payload": {"taskId": "t_done", "dispatchId": "d_done", "outcome": "succeeded"},
                            }
                        ]
                    }
                raise AssertionError(command)

            driver = NativeDriver(control, invoke)

            # Uncertain failure writes error.json and leaves not-sent.json absent.
            with self.assertRaisesRegex(RuntimeError, "transport dropped after submit"):
                driver.dispatch("draft", "opus", prompt, [])
            self.assertFalse(driver.file("draft", "not-sent").exists())
            self.assertTrue(driver.file("draft", "error").is_file())

            # Absent request-show refuses auto-resend and includes preserved last error.
            mode["phase"] = "reconcile"
            mode["request_show"] = {"state": "absent"}
            with self.assertRaisesRegex(RuntimeError, r"\(absent\)\. Last error: transport dropped after submit"):
                driver.dispatch("draft", "opus", prompt, [])

            # Completed receipt with wrong runId, mismatched followUpOf, or missing dispatchId is refused.
            for bad_receipt in (
                None,
                {"messageId": "m_plain"},
                {"dispatchId": "d_bad", "taskId": "t_bad", "runId": "run_other"},
                {"dispatchId": "d_bad", "taskId": "t_bad", "runId": "run_rec", "followUpOf": "d_unexpected"},
            ):
                mode["request_show"] = {"state": "completed", "receipt": bad_receipt}
                with self.assertRaisesRegex(RuntimeError, r"\(completed\)\. Last error: transport dropped after submit"):
                    driver.dispatch("draft", "opus", prompt, [])

            # Valid completed receipt recovers session from effects & opus alias from launch.requested.model,
            # calls best-effort worker-keep-open even if it fails, and cleans up error.json without calling worker-start.
            mode["fail_keep_open"] = True
            mode["request_show"] = {
                "state": "completed",
                "receipt": {
                    "dispatchId": "d_done",
                    "taskId": "t_done",
                    "run": {"id": "run_rec"},
                    "launch": {"requested": {"agent": "claude", "model": "opus"}},
                    "effects": [{"kind": "terminal", "role": "agent", "sessionId": session_uuid}],
                },
            }
            with patch.dict(
                os.environ,
                {"ORCA_AI_INFRA_COORDINATOR_RUN": "run_rec", "ORCA_AI_INFRA_COORDINATOR_TERMINAL": "term_new"},
                clear=False,
            ):
                recovered = driver.dispatch("draft", "opus", prompt, [])
            self.assertEqual(recovered["dispatchId"], "d_done")
            self.assertEqual(recovered["taskId"], "t_done")
            self.assertEqual(recovered["model"], "opus")
            self.assertEqual(recovered["session"], "orca_session_id:" + session_uuid)
            self.assertFalse(driver.file("draft", "error").exists())
            self.assertIn(("worker-keep-open", ["--dispatch", "d_done"]), calls)
            self.assertEqual(sum(1 for cmd, _ in calls if cmd == "worker-start"), 1)

            # Recovered opus alias passes status() even when worker-show omits launch.requested.model.
            mode["tasks"] = [{"id": "t_done", "status": "completed"}]
            mode["worker_show"] = {
                "dispatch": {
                    "id": "d_done",
                    "taskId": "t_done",
                    "runId": "run_rec",
                    "completedAt": "now",
                    "processIncarnation": "structured:" + session_uuid,
                },
                "worker": {"startOptions": {"launch": {"effective": {"agent": "claude", "model": "claude-opus-5-5"}}}},
            }
            settled = driver.status("draft")
            self.assertEqual((settled["provider"], settled["model"]), ("claude", "opus"))

            # Pending state: receipt=None raises unsettled pending; accepted recovers via worker-show.
            calls.clear()
            mode["phase"] = "fail"
            mode["fail_keep_open"] = False
            with self.assertRaisesRegex(RuntimeError, "transport dropped after submit"):
                driver.dispatch("pending_stage", "astra", prompt, [])
            mode["phase"] = "reconcile"
            mode["request_show"] = {"state": "pending", "receipt": None}
            with self.assertRaisesRegex(RuntimeError, r"\(pending\)\. Last error: transport dropped after submit"):
                driver.dispatch("pending_stage", "astra", prompt, [])
            mode["request_show"] = {
                "state": "pending",
                "receipt": {"accepted": {"dispatchId": "d_pend", "taskId": "t_pend"}},
            }
            mode["worker_show"] = {
                "dispatch": {
                    "id": "d_pend",
                    "taskId": "t_pend",
                    "runId": "run_rec",
                    "processIncarnation": "structured:" + session_uuid,
                }
            }
            recovered_pending = driver.dispatch("pending_stage", "astra", prompt, [])
            self.assertEqual(
                (recovered_pending["dispatchId"], recovered_pending["taskId"], recovered_pending["session"]),
                ("d_pend", "t_pend", "orca_session_id:" + session_uuid),
            )
            self.assertFalse(driver.file("pending_stage", "error").exists())
            self.assertIn(("worker-keep-open", ["--dispatch", "d_pend"]), calls)
            self.assertEqual(sum(1 for cmd, _ in calls if cmd == "worker-start"), 1)

            # Follow-up recovery validates symmetric followUpOf and does NOT call worker-keep-open.
            calls.clear()
            mode["phase"] = "fail_send"
            orig_invoke = driver.invoke

            def send_invoke(command, *args):
                if command == "send":
                    calls.append((command, list(args)))
                    if mode["phase"] == "fail_send":
                        raise RuntimeError("send uncertain")
                    raise AssertionError("follow-up reconciliation must not re-invoke send")
                return orig_invoke(command, *args)

            driver.invoke = send_invoke
            with self.assertRaisesRegex(RuntimeError, "send uncertain"):
                driver.dispatch("draft_rev", "opus", prompt, [], follow="draft")
            mode["phase"] = "reconcile"
            mode["request_show"] = {
                "state": "completed",
                "receipt": {"dispatchId": "d_rev", "taskId": "t_rev", "runId": "run_rec"},
            }
            with self.assertRaisesRegex(RuntimeError, r"\(completed\)\. Last error: send uncertain"):
                driver.dispatch("draft_rev", "opus", prompt, [], follow="draft")
            mode["request_show"] = {
                "state": "completed",
                "receipt": {
                    "dispatchId": "d_rev",
                    "taskId": "t_rev",
                    "runId": "run_rec",
                    "followUpOf": "d_done",
                },
            }
            rev = driver.dispatch("draft_rev", "opus", prompt, [], follow="draft")
            self.assertEqual((rev["dispatchId"], rev["followUpOf"]), ("d_rev", "d_done"))
            self.assertFalse(any(cmd == "worker-keep-open" for cmd, _ in calls))


if __name__ == "__main__":
    unittest.main()
