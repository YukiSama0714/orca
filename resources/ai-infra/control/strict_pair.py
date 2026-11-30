"""Dispatch private draft authors only through their two attested POSIX Orca runtimes."""

import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import uuid

from admission import safe_file
from materials import digest, immutable, tree_files
from native_driver import NativeDriver, load, result_or_raise, save
from stage_catalog import model_route
from ssh_target import destination, remote_path, ssh_argv
from strict_endpoint import approved_outputs, boot_id, dircheck, packed, require, unpack


SLOTS = ("gemini", "opus")
FIELDS = {
    "destination",
    "profile",
    "workdir",
    "workspaceId",
    "runId",
    "terminal",
    "launcher",
    "canaryMessageId",
    "canaryBodySha256",
}
REMOTE = Path(__file__).with_name("strict_endpoint.py")


def validate(config):
    require(
        isinstance(config, dict)
        and set(config) == {"version", *SLOTS}
        and type(config["version"]) is int
        and config["version"] == 1,
        "invalid strict-pair configuration version or slots",
    )
    for slot in SLOTS:
        ep = config[slot]
        require(
            isinstance(ep, dict) and set(ep) == FIELDS,
            "invalid endpoint fields for " + slot,
        )
        destination(ep["destination"])
        for key in ("profile", "workdir", "launcher"):
            require(
                remote_path(ep[key], key) == ep[key],
                "non-canonical strict endpoint path",
            )
        for key in ("workspaceId", "runId", "canaryMessageId", "terminal"):
            value = ep[key]
            require(
                isinstance(value, str)
                and value
                and len(value) <= 4096
                and value.isprintable()
                and not value.startswith("-"),
                "invalid endpoint " + key,
            )
        require(
            isinstance(ep["canaryBodySha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", ep["canaryBodySha256"]),
            "invalid native message SHA-256",
        )
    for field in (
        "destination",
        "profile",
        "workdir",
        "runId",
        "canaryMessageId",
        "canaryBodySha256",
    ):
        require(
            config["gemini"][field] != config["opus"][field],
            "strict endpoints share " + field,
        )


def call(endpoint, op, **arguments):
    target = {
        "destination": endpoint["destination"],
        "port": None,
        "python": "python3",
        "workdir": endpoint["workdir"],
        "source_root": None,
    }
    argv = ssh_argv(target, ["python3", "-I", "-B", "-c", REMOTE.read_text()])
    req = {"endpoint": endpoint, "op": op, **arguments}
    result = subprocess.run(
        argv, input=json.dumps(req), text=True, capture_output=True, timeout=180
    )
    try:
        reply = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError(
            f"Strict {op} has no verified SSH response from {endpoint['destination']} (exit {result.returncode})"
        ) from exc
    if result.returncode or reply.get("ok") is not True:
        raise ValueError(
            f"Strict {op} refused by {endpoint['destination']}: {str(reply.get('reason', 'transport error'))[:1200]}"
        )
    return reply["value"]


def config_digest(config):
    return digest(json.dumps(config, sort_keys=True, separators=(",", ":")).encode())


def probe(config, challenge, create):
    owners = {
        key: call(config[key], "owner", challenge=challenge, create=create)
        for key in SLOTS
    }
    a, b = owners.values()
    require(
        a["boot"] == b["boot"] and a["namespaces"] == b["namespaces"],
        "strict author accounts must share one host and permission namespace",
    )
    for key in (
        "uid",
        "runtime",
        "pid",
        "home",
        "workdir",
        "profile",
        "socket",
        "socketInode",
        "marker",
        "message",
    ):
        require(a[key] != b[key], "strict accounts share " + key)
    denials = {}
    for slot, peer in (("gemini", "opus"), ("opus", "gemini")):
        evidence = call(
            config[slot],
            "deny",
            owner=owners[slot],
            peer={k: owners[peer][k] for k in ("marker", "socket", "profile", "run")},
        )
        require(
            evidence.get("ownStorePeerRun") == "run_not_found"
            and all(
                evidence.get(k) in ("EACCES", "EPERM")
                for k in ("file", "metadata", "socket", "inbox")
            ),
            "incomplete peer denial evidence",
        )
        denials[slot] = evidence
    return dict(
        version=1,
        config=config_digest(config),
        challenge=challenge,
        owners=owners,
        denials=denials,
    )


def preflight(config):
    validate(config)
    return probe(config, uuid.uuid4().hex, True)


class Author:
    def __init__(self, root, config, row, job):
        validate(config)
        self.stage = row["id"]
        require(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", self.stage)
            and re.fullmatch(r"[0-9a-f]{32}", row["pair"]),
            "invalid strict stage or pair",
        )
        slots = {"gemini_draft": "gemini", "opus_draft": "opus"}
        self.slot = slots[row["role"]]
        self.ep = config[self.slot]
        self.proof = row["isolationProof"]
        require(
            self.proof.get("config") == config_digest(config),
            "strict config differs from the measured placement",
        )
        self.owner = self.proof["owners"][self.slot]
        require(
            os.name == "posix",
            "strict coordination needs private POSIX run directories",
        )
        dircheck(root)
        if self.owner["platform"] == sys.platform and self.owner["boot"] == boot_id():
            require(
                os.getuid() not in {o["uid"] for o in self.proof["owners"].values()},
                "the coordinator cannot share its OS account with an author",
            )
        jobs = job.parent
        require(
            jobs == jobs.resolve(strict=True) and jobs.stat().st_uid == os.getuid(),
            "unowned local job mirror",
        )
        jobs.chmod(0o700)
        dircheck(jobs)
        meta = load(root / "control" / "run-meta.json")
        expected_provider, model = model_route(meta, self.slot)
        self.spec = load(job / "assignment.json")
        require(
            (self.spec["kind"], self.spec["stage"]) == (row["role"], self.stage)
            and row["model"] == model,
            "strict author assignment changed",
        )
        self.key = digest((self.spec["run"] + "/" + row["pair"]).encode())[:32]
        self.folder = root / "control" / "strict" / row["pair"] / self.slot
        self.folder.mkdir(parents=True, exist_ok=True)
        self.job = PurePosixPath(
            self.ep["workdir"], ".orca-strict", self.key, self.stage
        )
        self.prompt = self.folder / (self.stage + ".txt")
        require(
            row.get("provider", expected_provider) == expected_provider,
            "provider differs from frozen route",
        )
        save(
            self.folder / "run-meta.json",
            dict(
                run=self.ep["runId"],
                terminal=self.ep["terminal"],
                workspaceId=self.ep["workspaceId"],
                opusProvider=meta.get("opusProvider", "claude"),
                **({"opusModel": meta["opusModel"]} if "opusModel" in meta else {}),
            ),
        )
        self.native = NativeDriver(self.folder, self.invoke, allow_coordinator_override=False)
        self.follow = row.get("repair") or row.get("follow")
        if self.follow:
            require(
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", self.follow)
                and self.spec.get("technical_repair", {}).get("stage") == self.follow,
                "strict return does not identify this author's original draft",
            )
        self.config = config

    def request(self, op, **args):
        return call(
            self.ep, op, owner=self.owner, key=self.key, stage=self.stage, **args
        )

    def recheck(self):
        require(
            probe(self.config, self.proof["challenge"], False) == self.proof,
            "strict pair isolation changed since admission",
        )

    def invoke(self, command, *args):
        translated = list(args)
        for flag in ("--body-file", "--spec-file"):
            if flag in translated:
                i = translated.index(flag) + 1
                require(
                    translated[i] == str(self.prompt), "unexpected native prompt source"
                )
                translated[i] = str(self.job / "prompt.txt")
        result = self.request("cli", args=[command, *translated])
        return result_or_raise(
            subprocess.CompletedProcess([], 0, json.dumps(result), "")
        )

    def scoped(self, stage):
        return self.key + "-" + stage


def dispatch(root, config, row, spec_path, prompt_path, job_directory):
    author = Author(root, config, row, job_directory)
    author.recheck()
    assignment = spec_path.read_bytes()
    manifest = load(root / "control" / "mounts" / (author.stage + ".json"))
    require(
        assignment == safe_file(job_directory, "assignment.json").read_bytes()
        and manifest["spec_sha256"] == digest(assignment)
        and manifest["stage"] == author.stage,
        "strict input assignment mismatch",
    )
    inputs = tree_files(job_directory / "inputs")
    input_hashes = {name: digest(data) for name, data in inputs.items()}
    require(
        input_hashes == manifest["files"],
        "strict input bytes differ from the frozen mount",
    )
    neutral = {
        name: checksum for name, checksum in input_hashes.items()
        if not name.startswith("prior-delivery/")
    }
    # Both authors must receive identical substantive inputs before the second native launch.
    save(author.folder.parent / "neutral-inputs.json", neutral)
    if not author.follow:
        require(len(neutral) == len(inputs), "fresh draft contains a prior delivery")
    require(
        not author.spec["parents"],
        "strict draft cannot directly mount prior author deliveries",
    )
    files = {"inputs/" + k: packed(v) for k, v in inputs.items()}
    files["assignment.json"] = packed(assignment)
    for name in ("record.py", "evidence.py"):
        data = safe_file(job_directory, name).read_bytes()
        require(
            digest(data) == load(root / "control" / "input-lock.json")["helpers"][name],
            "draft helper differs from freeze",
        )
        files[name] = packed(data)
    prompt = prompt_path.read_text()
    require(
        str(job_directory) in prompt, "native prompt lacks a pinned author directory"
    )
    if "workflow.md" in inputs:
        prompt = prompt.replace("读取 AGENTS.md、", "读取 inputs/workflow.md、")
    else:
        workflow = safe_file(job_directory, "AGENTS.md").read_bytes()
        require(digest(workflow) == author.spec["workflow_sha256"], "draft workflow rules differ from freeze")
        files["AGENTS.md"] = packed(workflow)
        files["CLAUDE.md"] = packed(safe_file(job_directory, "CLAUDE.md").read_bytes())
    prompt_bytes = prompt.replace(str(job_directory), str(author.job)).replace(
        "Placement: local Orca workspace.", "Placement: private native Orca workspace."
    ).encode()
    immutable(author.prompt, prompt_bytes)
    files["prompt.txt"] = packed(prompt_bytes)
    save(
        author.folder / (author.stage + ".mounts.json"),
        {name: rec["sha256"] for name, rec in files.items()},
    )
    response = author.request("stage", files=files)
    require(response["job"] == str(author.job), "wrong remote stage directory")
    return author.native.dispatch(
        author.scoped(author.stage),
        author.slot,
        author.prompt,
        [],
        author.scoped(author.follow) if author.follow else None,
    )


def collect(root, config, row, job_directory):
    author = Author(root, config, row, job_directory)
    receipt = author.native.status(author.scoped(author.stage))
    if receipt.get("state"):
        return receipt
    author.recheck()
    mounts = load(author.folder / (author.stage + ".mounts.json"))
    records = author.request("collect", required=author.spec["files"], mounts=mounts)
    files = {name: unpack(record) for name, record in records.items()}
    allowed = approved_outputs(author.spec["files"], files.get("evidence.json"))
    require(set(files) <= allowed, "unexpected strict delivery file")
    for name, data in files.items():
        immutable(job_directory / "out" / name, data)
    environment = digest(json.dumps(author.owner, sort_keys=True).encode())
    return {
        **receipt,
        "run": author.spec["run"],
        "stage": author.stage,
        "remote_run": receipt["run"],
        "remote_environment": environment,
        "remote_session": receipt["session"],
        "session": environment + "/" + receipt["session"],
    }
