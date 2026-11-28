"""Run or collect a frozen experiment on a verified OpenSSH destination."""
import argparse
import base64
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from materials import digest, immutable, tree_files
from ssh_target import ssh_argv, validate_target


BOOTSTRAP = (
    "import json,sys; m=json.load(sys.stdin); n={'__name__':'orca_remote'}; "
    "exec(compile(m['program'],'<orca-worker>','exec'),n); "
    "print(json.dumps(n['handle'](m),ensure_ascii=True))"
)


def receipt_bytes(receipt):
    return (json.dumps(receipt, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def regular(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing regular experiment file: " + str(path))
    return path.read_bytes()


def get_contract(job, target, identity, mode):
    spec = json.loads(regular(job / "assignment.json"))
    kind = spec["kind"]
    if (not isinstance(identity, dict) or set(identity) != {"run", "task", "dispatch"}
            or not all(isinstance(v, str) and v for v in identity.values()) or identity["run"] != spec["run"]):
        raise ValueError("experiment requires this Run and native Task/Dispatch identities")
    if mode == "full":
        if kind not in ("baseline", "replication", "candidate_verification") or "technical_repair" in spec:
            raise ValueError("full execution is only available for original baseline and replication tasks")
        if not spec.get("parents", {}).get("approval", {}).get("sha256"):
            raise ValueError("formal execution requires an approved plan")
    elif mode != "smoke" or kind not in ("plan", "review", "design", "design_review"):
        raise ValueError("smoke execution requires an author or reviewer task")
    target_bytes = regular(job / "inputs/execution-target.json")
    if (digest(target_bytes) != spec.get("execution_target_sha256")
            or validate_target(json.loads(target_bytes)) != validate_target(target)):
        raise ValueError("SSH target differs from frozen assignment")
    facts = tree_files(job / "inputs/facts")
    facts_sha = {name: digest(data) for name, data in facts.items()}
    if not facts or facts_sha != spec.get("execution_facts_sha256"):
        raise ValueError("remote experiment facts differ from frozen assignment")
    if kind in ("plan", "design"):
        bench = regular(job / ("out/verify.py" if kind == "design" else "out/bench.py"))
        plan_sha = None
    else:
        design = kind in ("design_review", "candidate_verification")
        bench = regular(job / ("inputs/design/verify.py" if design else "inputs/plan/bench.py"))
        plan_sha = spec["parents"]["design" if design else "plan"]["sha256"]
        if digest(bench) != spec.get("execution_bench_sha256"):
            raise ValueError("benchmark script differs from frozen assignment")
    contract = dict(version=1, mode=mode, stage=spec["stage"], kind=kind, identity=identity,
                    target_sha256=digest(target_bytes), plan_sha256=plan_sha, bench_sha256=digest(bench),
                    facts_sha256=facts_sha,
                    source_root=target.get("source_root"))
    files = {"bench.py": bench, **{"facts/" + name: data for name, data in facts.items()}}
    if kind in ("design", "design_review"):
        base = spec.get("source_base", "")
        if not target["source_root"] or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
            raise ValueError("design smoke requires a frozen commit and an SSH source checkout")
        contract["source_base"] = base
    if kind == "candidate_verification":
        contract["candidate"] = spec["candidate"]
        contract["approval_sha256"] = spec["parents"]["design_approval"]["sha256"]
        patch = regular(job / "inputs/candidate/candidate.patch")
        if digest(patch) != spec["candidate"]["patch_sha256"] or not target["source_root"]:
            raise ValueError("candidate patch or source root does not match the reviewed version")
        files["candidate.patch"] = patch
    return contract, files


def exchange(target, contract, action, files=None):
    program = regular(Path(__file__).with_name("remote_worker.py")).decode("utf-8")
    message = dict(program=program, action=action, contract=contract, workdir=target["workdir"])
    if files is not None:
        message["files"] = {name: base64.b64encode(data).decode() for name, data in files.items()}
    argv = ssh_argv(target, [target["python"], "-I", "-B", "-c", BOOTSTRAP])
    try:
        run = subprocess.run(argv, input=json.dumps(message).encode(), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("SSH exchange timed out; use collect with the same task and dispatch") from exc
    if run.returncode != 0:
        error = run.stderr.decode(errors="replace").strip()[-3000:]
        raise RuntimeError("SSH exchange failed (%s): %s\nCollect using the same task and dispatch." %
                           (run.returncode, error))
    reply = json.loads(run.stdout)
    if reply.get("state") == "failed":
        raise RuntimeError("remote experiment failed: " + str(reply.get("reason")))
    return reply


class RemotePending(RuntimeError):
    pass


def unpack(contract, reply):
    state = reply.get("state")
    if state == "pending":
        raise RemotePending("Remote measurement is still running; collect its original task and dispatch")
    if state != "complete":
        raise RuntimeError("remote experiment is %s; collect the same task and dispatch (%s)" %
                           (state, reply.get("directory", "no completed experiment")))
    receipt = reply["receipt"]
    raw = base64.b64decode(reply["raw"], validate=True)
    if (any(receipt.get(key) != value for key, value in contract.items()) or receipt["raw_sha256"] != digest(raw)
            or receipt.get("exit_code") != 0 or not receipt.get("host") or not receipt.get("python")):
        raise ValueError("remote receipt does not match the frozen experiment and result")
    obj = json.loads(raw)
    if obj.get("identity") != contract["identity"] or obj.get("mode") != contract["mode"] or obj.get("status") != "complete":
        raise ValueError("returned raw record has a different measurement identity or status")
    return raw, receipt


def fetch_result(job, target, identity, mode="full"):
    """Re-read remote bytes against trusted inputs without launching, creating or replacing anything."""
    target = validate_target(target)
    contract, _ = get_contract(Path(job), target, identity, mode)
    return unpack(contract, exchange(target, contract, "collect"))


def reserve_launch(out, contract):
    path = out / (".ssh-" + contract["mode"] + "-intent.json")
    data = receipt_bytes(contract)
    with tempfile.NamedTemporaryFile(dir=out) as draft:
        draft.write(data)
        draft.flush()
        os.fsync(draft.fileno())
        try:
            os.link(draft.name, path)
        except FileExistsError:
            if regular(path) != data:
                raise ValueError("local launch intent belongs to a different experiment")
            return False
    return True


def deliver(job, command, identity, mode, wait_seconds):
    target = validate_target(json.loads(regular(job / "inputs/execution-target.json")))
    contract, files = get_contract(job, target, identity, mode)
    out = job / "out"
    if out.is_symlink() or not out.is_dir():
        raise ValueError("experiment requires the assigned physical output directory")
    if command == "collect":
        reply = exchange(target, contract, "collect")
    elif reserve_launch(out, contract):
        reply = exchange(target, contract, "start", files)
    else:
        reply = exchange(target, contract, "collect")
        if reply.get("state") == "absent":
            reply = exchange(target, contract, "start", files)
    deadline = time.monotonic() + wait_seconds
    while reply.get("state") == "pending" and time.monotonic() < deadline:
        time.sleep(max(0.0, min(2.0, deadline - time.monotonic())))
        reply = exchange(target, contract, "collect")
    raw, receipt = unpack(contract, reply)
    if mode == "full":
        immutable(out / "results.json", raw)
        immutable(out / "remote-execution.json", receipt_bytes(receipt))
        immutable(out / "SHA256SUMS", (digest(raw) + "  results.json\n").encode())
    else:
        immutable(out / "remote-smoke.json", raw)
        immutable(out / "remote-smoke-execution.json", receipt_bytes(receipt))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, default_mode in (("run", "full"), ("smoke", "smoke"), ("collect", "full")):
        cmd = commands.add_parser(name)
        cmd.add_argument("--task", required=True)
        cmd.add_argument("--dispatch", required=True)
        cmd.add_argument("--mode", choices=("full", "smoke") if name == "collect" else (default_mode,),
                         default=default_mode)
        cmd.add_argument("--wait-seconds", type=float, default=0 if name == "collect" else 3600)
    args = parser.parse_args()
    try:
        if not math.isfinite(args.wait_seconds) or args.wait_seconds < 0:
            raise ValueError("--wait-seconds must be a non-negative finite number")
        job = Path.cwd()
        identity = {"run": json.loads(regular(job / "assignment.json"))["run"],
                    "task": args.task, "dispatch": args.dispatch}
        receipt = deliver(job, args.command, identity, args.mode, args.wait_seconds)
    except (KeyError, OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + "\n")
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
