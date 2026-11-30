"""Verify the strict adapter's file boundary, fail-closed probes and native dispatch lineage."""

import errno
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

BUNDLE = Path(__file__).resolve().parents[2] / "resources/ai-infra"
sys.path[:0] = [str(BUNDLE / "control"), str(BUNDLE / "tooling")]
import strict_endpoint as endpoint
import strict_pair as pair
from materials import digest, immutable, tree_files
from native_driver import save
from stage_context import Pilot, isolated_chat, stage_context


class StrictBoundary(unittest.TestCase):
    def test_transcript_requires_the_attested_dispatch_and_projects_only_public_blocks(self):
        session = "00000000-1111-4222-aaaa-333333333333"
        request = {"op": "transcript", "endpoint": {"runId": "run-ab"},
                   "owner": {"runtime": "runtime-a"}, "dispatch": "dispatch-ab", "task": "task-ab",
                   "session": "orca_session_id:" + session}
        dispatch = {"id": "dispatch-ab", "runId": "run-ab", "taskId": "task-ab",
                    "assigneePaneKey": "structured-agent-session-" + session + ":leaf",
                    "processIncarnation": "structured:" + session, "completedAt": "now"}
        page = {"dispatchId": "dispatch-ab", "source": "transcript", "warnings": ["older items omitted"],
                "transcript": {"limited": True, "nextCursor": "owr1_next",
                  "messages": [
                    {"role": "reasoning", "blocks": [{"type": "text", "text": "private"}]},
                    {"id": "user-1", "role": "user", "blocks": [{"type": "text", "text": "Can you revise?"}]},
                    {"id": "user-2", "role": "user", "blocks": [{"type": "text", "text": "Can you revise?"}]},
                    {"id": "answer", "role": "assistant", "blocks": [{"type": "text", "text": "Done."},
                        {"type": "tool-call", "name": "read", "input": "private payload"}]}]}}
        def invoke(ep, args):
            if args == ["orchestration", "worker-show", "--dispatch", "dispatch-ab", "--full"]:
                result = {"dispatch": dispatch}
            elif args == ["orchestration", "worker-read", "--dispatch", "dispatch-ab",
                          "--source", "transcript", "--limit", "20", "--full"]:
                result = page
            else:
                self.fail(args)
            return {"ok": True, "_meta": {"runtimeId": "runtime-a"}, "result": result}
        with patch.object(endpoint, "identity", return_value={"runtime": "runtime-a"}), \
             patch.object(endpoint, "cli", side_effect=invoke):
            self.assertEqual(endpoint.serve(request), {"messages": [
                {"id": "user-1", "role": "user", "text": "Can you revise?"},
                {"id": "user-2", "role": "user", "text": "Can you revise?"},
                {"id": "answer", "role": "assistant", "text": "Done.\n[tool: read]"}],
                "nextCursor": "owr1_next", "clipped": True})
            with self.assertRaisesRegex(ValueError, "identity changed"):
                endpoint.serve({**request, "owner": {"runtime": "runtime-b"}})
            with self.assertRaisesRegex(ValueError, "another chat"):
                endpoint.serve({**request, "session": "orca_session_id:00000000-1111-4222-aaaa-333333333334"})
            page["warnings"] = []
            page.update(clipping=["message_limit"], contentComplete=False)
            self.assertFalse(endpoint.serve(request)["clipped"])
            page["source"] = "terminal"
            with self.assertRaisesRegex(ValueError, "did not return"):
                endpoint.serve(request)

    def test_only_permission_denials_are_evidence(self):
        for code in (errno.EACCES, errno.EPERM):

            def forbidden():
                raise PermissionError(code, "test")

            self.assertEqual(endpoint.denied(forbidden), errno.errorcode[code])
        with self.assertRaises(ValueError):
            endpoint.denied(lambda: None)
        with self.assertRaisesRegex(ValueError, "inconclusive"):
            endpoint.denied(lambda: Path("/does-not-exist/strict-marker").stat())
        with self.assertRaisesRegex(ValueError, "inconclusive"):
            endpoint.denied(lambda: (_ for _ in ()).throw(TimeoutError("deadline")))
        with self.assertRaises(ValueError):
            pair.preflight({"version": 1})

    @unittest.skipIf(os.name != "posix", "POSIX SSH endpoint")
    def test_readable_peer_open_and_linked_delivery_are_rejected(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            peer = root / "peer"
            peer.write_bytes(b"private")
            with self.assertRaisesRegex(ValueError, "succeeded"):
                endpoint.denied(lambda: peer.stat())
            own = root / "own"
            own.mkdir()
            (own / "symbolic").symlink_to(peer)
            os.link(peer, own / "hard")
            (own / "indirect").symlink_to(root, target_is_directory=True)
            for name in ("symbolic", "hard", "indirect/peer", "../peer"):
                with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                    endpoint.read_private(own, name)
            self.assertEqual(
                endpoint.approved_outputs(
                    ["report.md"],
                    b'{"items":[{"path":"../peer"},{"path":"sibling"},{"path":"proof/log"}]}',
                ),
                {"report.md", "proof/log", "evidence.json"},
            )
            with self.assertRaisesRegex(ValueError, "digest"):
                endpoint.unpack({**endpoint.packed(b"own"), "sha256": "0" * 64})

    @unittest.skipIf(os.name != "posix", "POSIX SSH endpoint")
    def test_pair_replay_and_original_remote_author(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            control = root / "control"
            config = {"version": 1}
            owners = {}
            calls = []
            for uid, slot in enumerate(pair.SLOTS, 1001):
                work = root / slot
                work.mkdir(mode=0o700)
                config[slot] = dict(
                    destination=slot,
                    workdir=str(work),
                    profile=str(root / (slot + "-profile")),
                    launcher="/usr/local/bin/orca",
                    workspaceId="workspace-" + slot,
                    runId="run-" + slot,
                    terminal="terminal-" + slot,
                    canaryMessageId="message-" + slot,
                    canaryBodySha256=digest(slot.encode()),
                )
                owners[slot] = dict(
                    boot="one-host",
                    platform="test-fixture",
                    namespaces=["one"],
                    uid=uid,
                    runtime=slot,
                    pid=uid,
                    home=slot,
                    workdir=str(work),
                    profile=config[slot]["profile"],
                    socket="socket-" + slot,
                    socketInode=[0, uid],
                    marker=slot,
                    message=slot,
                    run=config[slot]["runId"],
                )
            required = ["report.md", "handoff.json"]
            workflow = b"Frozen workflow rules"
            save(control / "run-meta.json", {"opusProvider": "antigravity"})
            save(
                control / "input-lock.json",
                {
                    "helpers": {
                        k: digest(k.encode()) for k in ("record.py", "evidence.py")
                    }
                },
            )
            original = "s001-opus_draft"
            save(root / "origin/request.json", {"id": "logical-parent", "workspace": str(root)})

            def transport(ep, op, **args):
                slot = ep["destination"]
                if op == "owner":
                    return dict(owners[slot])
                if op == "deny":
                    return dict(
                        file="EACCES",
                        metadata="EACCES",
                        socket="EACCES",
                        inbox="EACCES",
                        ownStorePeerRun="run_not_found",
                    )
                if op == "transcript":
                    self.assertEqual((slot, args["dispatch"], args["task"], args["owner"]),
                                     ("opus", "dispatch-s002-opus_draft", "task-s002-opus_draft", owners["opus"]))
                    self.assertEqual(args["session"], "orca_session_id:00000000-0000-0000-0000-000000000001")
                    return {"messages": [], "nextCursor": None, "clipped": False}
                stage = args["stage"]
                job = Path(ep["workdir"], ".orca-strict", args["key"], stage)
                if op != "cli":
                    with patch.object(endpoint, "identity", return_value=owners[slot]):
                        return endpoint.serve(dict(endpoint=ep, op=op, **args))
                command, *argv = args["args"]
                task, dispatch = "task-" + stage, "dispatch-" + stage
                if command in ("worker-start", "send"):
                    calls.append((command, argv))
                    self.assertFalse((job / "references").exists())
                    self.assertFalse((job / "inputs/references").exists())
                    flag = "--spec-file" if command == "worker-start" else "--body-file"
                    self.assertEqual(
                        argv[argv.index(flag) + 1], str(job / "prompt.txt")
                    )
                    if command == "send":
                        self.assertEqual(
                            argv[argv.index("--to") + 1],
                            "dispatch:dispatch-" + original,
                        )
                    else:
                        self.assertEqual(argv[argv.index("--agent") + 1], "antigravity")
                    for filename in required:
                        (job / "out" / filename).write_text("author")
                    if slot == "opus":
                        (job / "out/evidence.json").write_text('{"items":[{"path":"proof/detail.txt"}]}')
                        (job / "out/proof").mkdir(exist_ok=True)
                        (job / "out/proof/detail.txt").write_text("observation")
                    (job / "out/unrequested.txt").write_text("ignore")
                    result = dict(taskId=task, dispatchId=dispatch)
                elif command == "worker-show":
                    result = dict(
                        dispatch=dict(
                            id=dispatch,
                            taskId=task,
                            runId=ep["runId"],
                            completedAt="T2",
                            assigneePaneKey="structured-agent-session-00000000-0000-0000-0000-000000000001",
                            followUpOf=None
                            if stage != "s002-opus_draft"
                            else "dispatch-" + original,
                        ),
                        worker={
                            "startOptions": {
                                "launch": {
                                    "effective": {
                                        "model": pair.model_route({"opusProvider": "antigravity"}, slot)[1],
                                        "agent": "antigravity",
                                    }
                                }
                            }
                        },
                    )
                elif command == "task-list":
                    result = {"tasks": [{"id": task, "status": "completed"}]}
                elif command == "inbox":
                    result = {
                        "messages": [
                            {
                                "id": "m-" + stage,
                                "type": "worker_done",
                                "payload": {
                                    "taskId": task,
                                    "dispatchId": dispatch,
                                    "outcome": "succeeded",
                                },
                            }
                        ]
                    }
                else:
                    self.fail(command)
                return dict(ok=True, result=result)

            cohort = "a" * 32

            def task(stage, proof, repair=None, slot="opus"):
                spec = dict(
                    kind=slot + "_draft",
                    stage=stage,
                    run="logical-parent",
                    parents={},
                    files=required,
                    workflow_sha256=digest(workflow),
                )
                if repair:
                    spec["technical_repair"] = {"stage": repair}
                job = Pilot(root).work / "jobs" / stage
                save(job / "assignment.json", spec)
                spec_path = job / "assignment.json"
                inputs = {"goal.md": b"same neutral objective"}
                if repair:
                    inputs["prior-delivery/report.md"] = b"author"
                for name, data in inputs.items():
                    immutable(job / "inputs" / name, data)
                for name in ("record.py", "evidence.py"):
                    immutable(job / name, name.encode())
                immutable(job / "AGENTS.md", workflow)
                immutable(job / "CLAUDE.md", b"@AGENTS.md\n")
                immutable(job / "unexpected.txt", b"do not send")
                immutable(job / "references/arbiter-graft-guide.md", b"private arbitration rubric")
                immutable(job / "prompt", ("Work inside " + str(job)).encode())
                save(
                    control / "mounts" / (stage + ".json"),
                    dict(
                        stage=stage,
                        spec_sha256=digest(spec_path.read_bytes()),
                        files={k: digest(v) for k, v in inputs.items()},
                    ),
                )
                row = dict(
                    id=stage,
                    role=spec["kind"],
                    model=pair.model_route({"opusProvider": "antigravity"}, slot)[1],
                    provider="antigravity",
                    pair=cohort,
                    isolationProof=proof,
                )
                if repair:
                    row["repair"] = repair
                first = pair.dispatch(root, config, row, spec_path, job / "prompt", job)
                self.assertEqual(
                    pair.dispatch(root, config, row, spec_path, job / "prompt", job),
                    first,
                )
                receipt = pair.collect(root, config, row, job)
                expected = set(required)
                if slot == "opus":
                    expected.update(("evidence.json", "proof/detail.txt"))
                self.assertEqual(set(tree_files(job / "out")), expected)
                self.assertEqual(receipt["run"], "logical-parent")
                self.assertEqual(receipt["remote_run"], "run-" + slot)
                self.assertEqual(receipt["provider"], "antigravity")
                self.assertFalse(any((root / "opus").rglob("unexpected.txt")))
                return receipt

            with patch.object(pair, "call", side_effect=transport):
                same_account = owners["opus"]["uid"]
                owners["opus"]["uid"] = owners["gemini"]["uid"]
                with self.assertRaisesRegex(ValueError, "share uid"):
                    pair.preflight(config)
                owners["opus"]["uid"] = same_account
                proof = pair.preflight(config)
                initial = task(original, proof)
                corrected = task("s002-opus_draft", proof, repair=original)
                self.assertEqual(initial["session"], corrected["session"])
                self.assertEqual(corrected["follow_up_of"], initial["dispatch"])
                self.assertNotEqual(corrected["task"], initial["task"])
                self.assertEqual([verb for verb, _ in calls], ["worker-start", "send"])
                gemini = task("s003-gemini_draft", proof, slot="gemini")
                directory = control / "strict" / cohort
                save(directory / "config.json", config)
                save(directory / "attestation.json", proof)
                rows = []
                for receipt, role in ((corrected, "opus_draft"), (gemini, "gemini_draft")):
                    stage = receipt["stage"]
                    mount = control / "mounts" / (stage + ".json")
                    save(control / "preflight" / (stage + ".json"), dict(stage=stage, mounts_sha256=digest(mount.read_bytes())))
                    seal = control / "store/stages" / stage / "receipt.json"
                    done = {k: v for k, v in receipt.items() if k != "remote_session"}
                    save(seal, dict(stage=stage, run=receipt["run"], kind=role, done=done))
                    rows.append(dict(id=stage, role=role, pair=cohort, status="sealed", session=done["session"],
                                     dispatchId=done["dispatch"], sha256=digest(seal.read_bytes()),
                                     strict=dict(configSha=digest((directory / "config.json").read_bytes()),
                                                 proofSha=digest((directory / "attestation.json").read_bytes()))))
                publication = root / "pairs" / (cohort + ".json")
                save(publication, dict(pair=cohort, authors=[{"stage": s["id"], **{k: s[k] for k in
                         ("sha256", "dispatchId", "session")}} for s in rows]))
                state = {"stages": rows, "publishedPairs": {cohort: digest(publication.read_bytes())}}
                context = stage_context(root, state, rows[0], {}, material=False)
                self.assertIn(str(root / "opus" / ".orca-strict"), context["prompt"])
                self.assertEqual(context["materials"], ["assignment.json", "AGENTS.md", "goal.md", "prior-delivery/report.md"])
                assignment = stage_context(root, state, rows[0], {"name": "assignment.json"}, material=True)
                self.assertEqual(json.loads(assignment["text"])["technical_repair"], {"stage": original})
                self.assertEqual(stage_context(root, state, rows[0], {"name": "AGENTS.md"}, material=True),
                                 {"text": workflow.decode()})
                self.assertEqual(stage_context(root, state, rows[0], {"name": "goal.md"}, material=True),
                                 {"text": "same neutral objective"})
                with self.assertRaisesRegex(ValueError, "not assigned"):
                    stage_context(root, state, rows[0], {"name": "../gemini"}, material=True)
                self.assertEqual(isolated_chat(root, state, rows[0], None)["messages"], [])
                peer_receipt = control / "store/stages" / rows[1]["id"] / "receipt.json"
                peer_receipt.unlink()
                peer_receipt.write_bytes(b"{}")
                with self.assertRaisesRegex(ValueError, "Sealed author receipt changed"):
                    isolated_chat(root, state, rows[0], None)
                owners["opus"]["pid"] += 1
                with self.assertRaisesRegex(ValueError, "isolation changed"):
                    task(original, proof)
                self.assertEqual(len(calls), 3)

    @unittest.skipIf(os.name != "posix", "POSIX SSH endpoint")
    def test_strict_pair_routes_antigravity_swarm_and_codex_opus_providers(self):
        for opus_provider, expected_agent, expected_model in (
            ("antigravity_swarm", "antigravity", "gemini-4-neon"),
            ("codex", "codex", "gpt-6.2-astra"),
        ):
            with self.subTest(opus_provider=opus_provider), TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                control = root / "control"
                workflow = b"Workflow rules.\n"
                save(root / "origin/request.json", {"id": "infra-s", "workspace": str(root)})
                save(control / "run-meta.json", {"opusProvider": opus_provider, "opusModel": expected_model})
                save(control / "input-lock.json", {"helpers": {
                    "record.py": digest(b"record.py"), "evidence.py": digest(b"evidence.py"),
                }})
                config = {"version": 1}
                owners = {}
                for uid, slot in enumerate(pair.SLOTS, 2001):
                    work = root / slot
                    work.mkdir(mode=0o700)
                    config[slot] = dict(
                        destination=slot,
                        workdir=str(work),
                        profile=str(root / (slot + "-profile")),
                        launcher="/usr/local/bin/orca",
                        workspaceId="workspace-" + slot,
                        runId="run-" + slot,
                        terminal="terminal-" + slot,
                        canaryMessageId="message-" + slot,
                        canaryBodySha256=digest(slot.encode()),
                    )
                    owners[slot] = dict(
                        boot="one-host",
                        platform="test-fixture",
                        namespaces=["one"],
                        uid=uid,
                        runtime=slot,
                        pid=uid,
                        home=slot,
                        workdir=str(work),
                        profile=config[slot]["profile"],
                        socket="socket-" + slot,
                        socketInode=[0, uid],
                        marker=slot,
                        message=slot,
                        run=config[slot]["runId"],
                    )
                calls = []

                def transport(ep, op, **payload):
                    slot = ep["destination"]
                    if op == "owner":
                        return dict(owners[slot])
                    if op == "deny":
                        return dict(file="EACCES", metadata="EACCES", socket="EACCES", inbox="EACCES",
                                    ownStorePeerRun="run_not_found")
                    if op == "stage":
                        return {"job": str(Path(ep["workdir"]) / ".orca-strict" / payload["key"] / payload["stage"])}
                    if op == "cli":
                        command, *args = payload["args"]
                        if command == "worker-start":
                            effort = args[args.index("--effort") + 1] if "--effort" in args else None
                            calls.append((slot, args[args.index("--agent") + 1], args[args.index("--model") + 1], effort))
                            return {
                                "ok": True,
                                "result": {
                                    "dispatchId": "d-" + slot,
                                    "taskId": "t-" + slot,
                                    "model": args[args.index("--model") + 1],
                                },
                            }
                    raise AssertionError(op)

                with patch.object(pair, "call", side_effect=transport):
                    proof = pair.preflight(config)
                    cohort = "b" * 32
                    for slot, agent, model in (
                        ("gemini", "antigravity", "gemini-4-neon"),
                        ("opus", expected_agent, expected_model),
                    ):
                        stage = f"s001-{slot}_draft"
                        spec = dict(kind=slot + "_draft", stage=stage, run="r-strict", parents={},
                                    files=["report.md", "handoff.json"], workflow_sha256=digest(workflow),
                                    **({"design_swarm": True} if slot == "opus" and opus_provider == "antigravity_swarm" else {}))
                        job = Pilot(root).work / "jobs" / stage
                        save(job / "assignment.json", spec)
                        inputs = {"goal.md": b"shared neutral input"}
                        for name, data in inputs.items():
                            immutable(job / "inputs" / name, data)
                        for name in ("record.py", "evidence.py"):
                            immutable(job / name, name.encode())
                        immutable(job / "AGENTS.md", workflow)
                        immutable(job / "CLAUDE.md", b"@AGENTS.md\n")
                        immutable(job / "prompt", (f"Work inside {job}\nPlacement: local Orca workspace.").encode())
                        save(control / "mounts" / (stage + ".json"), dict(
                            stage=stage, spec_sha256=digest((job / "assignment.json").read_bytes()),
                            files={k: digest(v) for k, v in inputs.items()},
                        ))
                        row = dict(id=stage, role=spec["kind"], model=model, provider=agent,
                                   pair=cohort, isolationProof=proof)
                        pair.dispatch(root, config, row, job / "assignment.json", job / "prompt", job)
                self.assertEqual(calls, [
                    ("gemini", "antigravity", "gemini-4-neon", None),
                    ("opus", expected_agent, expected_model, "xhigh" if opus_provider == "antigravity_swarm" else "medium"),
                ])


if __name__ == "__main__":
    unittest.main()
