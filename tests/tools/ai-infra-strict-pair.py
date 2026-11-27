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
from materials import digest, immutable
from native_driver import save


class StrictBoundary(unittest.TestCase):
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
                {"report.md", "proof/log"},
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
            required = ["report.md", "evidence.json", "handoff.json"]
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
                stage = args["stage"]
                job = Path(ep["workdir"], ".orca-strict", args["key"], stage)
                if op != "cli":
                    with patch.object(endpoint, "identity", return_value=owners[slot]):
                        return endpoint.serve(dict(endpoint=ep, op=op, **args))
                command, *argv = args["args"]
                task, dispatch = "task-" + stage, "dispatch-" + stage
                if command in ("worker-start", "send"):
                    calls.append((command, argv))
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
                        (job / "out" / filename).write_text(
                            "author" if filename != "evidence.json" else '{"items":[]}'
                        )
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
                            if stage == original
                            else "dispatch-" + original,
                        ),
                        worker={
                            "startOptions": {
                                "launch": {
                                    "effective": {
                                        "model": "claude-opus-5-5",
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

            def task(stage, proof, repair=None):
                spec = dict(
                    kind="opus_draft",
                    stage=stage,
                    run="logical-parent",
                    parents={},
                    files=required,
                )
                if repair:
                    spec["technical_repair"] = {"stage": repair}
                job = root / "mirror" / stage
                save(job / "assignment.json", spec)
                spec_path = job / "assignment.json"
                inputs = {"goal.md": b"same neutral objective"}
                if repair:
                    inputs["prior-delivery/report.md"] = b"author"
                for name, data in inputs.items():
                    immutable(job / "inputs" / name, data)
                for name in ("record.py", "evidence.py"):
                    immutable(job / name, name.encode())
                immutable(job / "unexpected.txt", b"do not send")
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
                    role="opus_draft",
                    model="claude-opus-5-5",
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
                self.assertEqual(
                    sorted(f.name for f in (job / "out").iterdir()), sorted(required)
                )
                self.assertEqual(receipt["run"], "logical-parent")
                self.assertEqual(receipt["remote_run"], "run-opus")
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
                owners["opus"]["pid"] += 1
                with self.assertRaisesRegex(ValueError, "isolation changed"):
                    task(original, proof)
                self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
