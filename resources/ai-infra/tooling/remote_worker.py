"""POSIX server side of the workflow SSH runner. Transmitted by remote_experiment.py."""
import base64
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
import platform
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import tempfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity_key(contract):
    fields = [contract["identity"], contract["stage"], contract["mode"]]
    return sha(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode())


def checked_file(directory, name):
    rel = PurePosixPath(name)
    if (not name or rel.is_absolute() or not rel.parts or str(rel) != name
            or ".." in rel.parts or "\\" in name or "\x00" in name):
        raise ValueError("invalid staging filename")
    path = directory
    for part in rel.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("unexpected symlink in experiment files")
    return path


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def package_hashes(contract):
    extra = {"candidate.patch":contract["candidate"]["patch_sha256"]} if "candidate" in contract else {}
    return {**extra,"bench.py": contract["bench_sha256"],
            **{"facts/" + name: value for name, value in contract["facts_sha256"].items()}}


def execute(directory):
    contract = json.loads((directory / "contract.json").read_bytes())
    argv = [sys.executable, "-B", "bench.py", "--facts", "facts", "--mode", contract["mode"],
            "--out", "results.json"]
    for key in ("run", "task", "dispatch"):
        argv.extend(["--" + key, contract["identity"][key]])
    try:
        env = os.environ.copy()
        if contract["source_root"]:
            root = Path(contract["source_root"])
            if not root.is_dir():
                raise ValueError("configured remote source_root does not exist")
            env.update(ORCA_SOURCE_ROOT=str(root), PYTHONPATH=str(root))
        for name, expected in package_hashes(contract).items():
            if sha(checked_file(directory, name).read_bytes()) != expected:
                raise ValueError("input differs from frozen experiment: " + name)
        candidate = contract.get("candidate")
        smoke_base = contract.get("source_base")
        if candidate or smoke_base:
            base = candidate["base"] if candidate else smoke_base
            checkout = directory / ("candidate" if candidate else "base")
            subprocess.run(["git","clone","--local","--no-checkout","--",str(root),str(checkout)],check=True)
            subprocess.run(["git","-C",str(checkout),"checkout","--detach",base],check=True)
            env.update(ORCA_SOURCE_ROOT=str(checkout), PYTHONPATH=str(checkout))
        if candidate:
            subprocess.run(["git","-C",str(checkout),"apply","--index","--binary","--",str(directory/"candidate.patch")],check=True)
            tree = subprocess.check_output(["git","-C",str(checkout),"write-tree"],text=True).strip()
            if tree != candidate["tree"]:
                raise ValueError("remote source tree is different from the reviewed candidate")
            env["ORCA_CANDIDATE_SHA"] = candidate["commit"]
        with (directory / "bench.log").open("wb") as log:
            proc = subprocess.run(argv, cwd=directory, env=env, stdout=log,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        if proc.returncode:
            with (directory / "bench.log").open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 2048))
                detail = stream.read().decode(errors="replace").strip()
            raise RuntimeError("bench.py exited with code %d; see %s\n%s" %
                               (proc.returncode, directory / "bench.log", detail))
        if smoke_base:
            git = ["git", "-C", str(checkout)]
            if (subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip() != smoke_base
                    or subprocess.check_output([*git, "diff", "--no-ext-diff", "--name-only", "HEAD", "--"])):
                raise ValueError("smoke changed the frozen base checkout")
        raw = checked_file(directory, "results.json").read_bytes()
        result = json.loads(raw)
        if (result.get("identity") != contract["identity"] or result.get("mode") != contract["mode"]
                or result.get("status") != "complete"):
            raise ValueError("benchmark must produce a complete result bound to this native identity and mode")
        receipt = dict(contract, raw_sha256=sha(raw), host=socket.gethostname(), python=sys.executable,
                       machine=platform.machine(), python_version=platform.python_version(),
                       argv=argv, exit_code=0, finished_at=datetime.now(timezone.utc).isoformat())
        atomic_json(directory / "receipt.json", receipt)
    except Exception as exc:
        atomic_json(directory / "failed.json", {"reason": str(exc)})


def prepare(root, directory, message):
    # Only the winner publishing a complete, nonempty directory owns the single launch.
    contract = message["contract"]
    files = message["files"]
    expected = package_hashes(contract)
    if set(files) != set(expected):
        raise ValueError("package contents differ from frozen manifest")
    with tempfile.TemporaryDirectory(prefix=".upload-", dir=root) as scratch:
        draft = Path(scratch) / "job"
        draft.mkdir(mode=0o700)
        for name, wanted in expected.items():
            data = base64.b64decode(files[name], validate=True)
            if sha(data) != wanted:
                raise ValueError("uploaded bytes differ from manifest: " + name)
            path = checked_file(draft, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (draft / "runner.py").write_text(message["program"], encoding="utf-8")
        atomic_json(draft / "contract.json", contract)
        try:
            os.rename(draft, directory)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return
    try:
        with (directory / "runner.log").open("wb") as log:
            subprocess.Popen([sys.executable, "-I", "-B", str(directory / "runner.py")],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                             cwd=directory, close_fds=True)
    except OSError as exc:
        atomic_json(directory / "failed.json", {"reason": str(exc)})


def handle(message):
    contract = message["contract"]
    root = Path(message["workdir"]) / ".orca-vllm-experiments"
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("invalid remote experiment root")
    directory = root / identity_key(contract)
    if directory.is_symlink():
        raise ValueError("invalid remote experiment directory")
    action = message["action"]
    if action not in ("start", "collect"):
        raise ValueError("unknown remote action")
    if not directory.exists():
        if action == "collect":
            return {"state": "absent"}
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        prepare(root, directory, message)
    if json.loads(checked_file(directory, "contract.json").read_bytes()) != contract:
        raise ValueError("existing launch is bound to different inputs or destination")
    receipt_path = checked_file(directory, "receipt.json")
    if receipt_path.is_file():
        raw = checked_file(directory, "results.json").read_bytes()
        receipt = json.loads(receipt_path.read_bytes())
        if sha(raw) != receipt["raw_sha256"]:
            raise ValueError("remote result changed after completion")
        return {"state": "complete", "receipt": receipt, "raw": base64.b64encode(raw).decode()}
    failed = checked_file(directory, "failed.json")
    if failed.is_file():
        return {"state": "failed", "reason": json.loads(failed.read_bytes())["reason"]}
    return {"state": "pending", "directory": str(directory)}


if __name__ == "__main__":
    execute(Path(__file__).resolve().parent)
