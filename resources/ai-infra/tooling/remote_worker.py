"""POSIX server side of the workflow SSH runner. Transmitted by remote_experiment.py."""
import base64
import csv
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
import platform
from pathlib import Path, PurePosixPath
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

PROFILER_ENV_VARS = ("VLLM_TORCH_PROFILER_DIR", "VLLM_TORCH_PROFILER_WITH_STACK",
                     "VLLM_TORCH_PROFILER_WITH_FLOPS", "SGLANG_TORCH_PROFILER_DIR",
                     "TORCH_PROFILER_DIR", "NSYS_PROFILING_SESSION_ID", "ORCA_PROFILE_MODE")
PACKAGES = ("torch", "vllm", "sglang", "flashinfer-python", "triton")
UNAVAILABLE = {"status": "unavailable"}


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


def probe(argv, env):
    with tempfile.TemporaryFile() as output:
        subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=output,
                       stderr=subprocess.DEVNULL, timeout=3, check=True)
        output.seek(0)
        raw = output.read(65537)
    if len(raw) > 65536:
        raise ValueError("environment probe output exceeds limit")
    return raw.decode("utf-8")


def clean(value, limit=256):
    return re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]", " ", value[:limit])


def capture_environment(env, source_root, candidate):
    cuda = env.get("CUDA_VISIBLE_DEVICES")
    visibility = ({"status": "unset"} if "CUDA_VISIBLE_DEVICES" not in env else
                  {"status": "set", "value": clean(cuda)} if isinstance(cuda, str) else UNAVAILABLE)
    gpus, packages = UNAVAILABLE, UNAVAILABLE
    errors = (OSError, subprocess.SubprocessError, ValueError)
    try:
        raw = probe(["nvidia-smi", "--query-gpu=uuid,name,driver_version,memory.total",
                     "--format=csv,noheader"], env)
        rows = [[cell.strip() for cell in row] for row in csv.reader(raw.splitlines(), strict=True)]
        if not rows or len(rows) > 128 or any(len(row) != 4 or not all(row) for row in rows):
            raise ValueError("invalid GPU inventory")
        gpus = {"status": "ok", "gpus": sorted([clean(cell) for cell in row] for row in rows)}
    except (*errors, csv.Error):
        pass
    try:
        script = """import importlib.metadata as m, json, sys
items = {}
for package in sys.argv[1:]:
    try:
        items[package] = m.version(package)
    except m.PackageNotFoundError:
        items[package] = None
print(json.dumps(items))
"""
        versions = json.loads(probe([sys.executable, "-B", "-c", script, *PACKAGES], env))
        if (not isinstance(versions, dict) or set(versions) != set(PACKAGES)
                or any(v is not None and (not isinstance(v, str) or not v.strip()) for v in versions.values())):
            raise ValueError("invalid package versions")
        packages = {"status": "ok", "items": {
            pkg: {"status": "not_installed"} if version is None else
            {"status": "installed", "version": clean(version)} for pkg, version in versions.items()
        }}
    except errors:
        pass
    source = {"kind": "none"}
    if candidate:
        source = {"kind": "candidate", "candidate_base": candidate["base"], "candidate_tree": candidate["tree"]}
    elif source_root:
        source = {"kind": "unavailable"}
        try:
            root = Path(source_root).resolve(strict=True)
            git_env = {k: env[k] for k in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
                                           "SYSTEMROOT") if k in env}
            git_env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1",
                           GIT_CEILING_DIRECTORIES=str(root.parent))
            git = ["git", "-C", str(root)]
            top = probe([*git, "rev-parse", "--show-toplevel"], git_env).removesuffix("\n")
            if Path(top).resolve() == root and top:
                head = probe([*git, "rev-parse", "HEAD"], git_env).strip()
                if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
                    dirty = probe([*git, "status", "--porcelain", "-uno"], git_env)
                    source = {"kind": "checkout", "head": head, "dirty": bool(dirty)}
        except (*errors, RuntimeError):
            pass
    return dict(cuda_visible_devices=visibility, host_gpus=gpus, packages=packages, source=source)


def _linux_stat(pid):
    raw = (Path("/proc") / str(pid) / "stat").read_text(errors="replace")
    fields = raw[raw.rindex(")") + 2:].split()
    return int(fields[2]), fields[0], int(fields[17]), fields[19]


def _ps(*args):
    return subprocess.check_output(["ps", *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env={**os.environ, "LC_ALL": "C"}, timeout=3, text=True)


def _pid_start_token(pid):
    if sys.platform.startswith("linux"):
        return _linux_stat(pid)[3]
    return " ".join(_ps("-p", str(pid), "-o", "lstart=").split())


def _sample_pgid(pgid):
    members, vanished = [], 0
    try:
        if sys.platform.startswith("linux"):
            for path in Path("/proc").iterdir():
                if not path.name.isdecimal():
                    continue
                pid = int(path.name)
                try:
                    group, state, threads, token = _linux_stat(pid)
                except (FileNotFoundError, ProcessLookupError):
                    vanished += 1
                    continue
                if group == pgid:
                    members.append((pid, state, threads, token))
        else:
            for line in _ps("-ax", "-o", "pid=,pgid=,state=,lstart=").splitlines():
                pid, group, state, token = line.split(None, 3)
                if int(group) == pgid:
                    members.append((int(pid), state, 1, " ".join(token.split())))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    return members, vanished


def _attempt_environment(pid, token):
    marker = "ORCA_ATTEMPT_ID=" + token
    if sys.platform.startswith("linux"):
        raw = (Path("/proc") / str(pid) / "environ").read_bytes()
        return marker.encode() in raw.split(b"\x00") if raw else None
    line = _ps("eww", "-p", str(pid), "-o", "command=")
    if re.search(r"(?:^|\s)" + re.escape(marker) + r"(?:\s|$)", line):
        return True
    # ps can return a command line even when it cannot read the environment.
    return False if re.search(r"\s(?:PATH|HOME|USER|SHELL)=", line) else None


def _executing_ownership(executing, meta):
    unresolved = False
    for pid, _state, _threads, token in executing:
        leader = pid == meta["pid"]
        if leader and token and token == meta["start_token"]:
            return "owned"
        try:
            tagged = _attempt_environment(pid, meta["attempt_token"])
            if tagged:
                return "owned"
            if tagged is None or (leader and not token) or _pid_start_token(pid) != token:
                unresolved = True
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            unresolved = True
    return "unresolved" if unresolved else "foreign"


def _pgid_owned_by_attempt(meta):
    previous = None
    for scan in range(4):
        if scan:
            time.sleep(0.02)
        try:
            os.killpg(meta["pgid"], 0)
        except ProcessLookupError:
            return "dead"
        except PermissionError:
            pass
        sample = _sample_pgid(meta["pgid"])
        if not sample or not sample[0]:
            return "unresolved"
        members, vanished = sample
        executing = [row for row in members if not (row[1].startswith("Z") and row[2] == 1)]
        if executing:
            return _executing_ownership(executing, meta)
        zombies = {(pid, token) for pid, _, _, token in members}
        if vanished == 0 and zombies == previous:
            return "dead"
        previous = zombies
    return "unresolved"


def _terminate_pgid(meta):
    for sig, seconds in ((signal.SIGTERM, 10), (signal.SIGKILL, 10), (None, 5)):
        if sig is not None and _pgid_owned_by_attempt(meta) == "owned":
            try:
                os.killpg(meta["pgid"], sig)
            except ProcessLookupError:
                return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if _pgid_owned_by_attempt(meta) in ("dead", "foreign"):
                return
            time.sleep(0.1)


def _open_lease(path):
    if path.is_symlink():
        raise ValueError("unexpected symlink in lease: " + str(path))
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)


def _acquire(path):
    fd = _open_lease(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


def _lease_meta(fd):
    raw = os.pread(fd, 16385, 0)
    if not raw:
        return None
    meta = json.loads(raw)
    if (not isinstance(meta, dict) or type(meta.get("pgid")) is not int or meta["pgid"] <= 0
            or meta.get("pid") != meta["pgid"] or not meta.get("start_token")
            or not meta.get("attempt_token")):
        raise ValueError("invalid remote process-group lease")
    return meta


def _write_lease(fd, meta=None):
    data = json.dumps(meta).encode() if meta else b""
    os.lseek(fd, 0, os.SEEK_SET)
    while data:
        data = data[os.write(fd, data):]
    os.ftruncate(fd, os.lseek(fd, 0, os.SEEK_CUR))
    os.fsync(fd)


def _workdir_lease(root):
    fd = _acquire(root / ".runner.lock")
    try:
        meta = _lease_meta(fd)
        if meta and _pgid_owned_by_attempt(meta) in ("owned", "unresolved"):
            raise BlockingIOError("orphaned remote benchmark process group is still running")
        if meta:
            _write_lease(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _failed(directory, reason):
    path = checked_file(directory, "failed.json")
    if not path.exists():
        atomic_json(path, {"reason": reason or "remote experiment failed"})


def run_watchdog(directory, ack_fd):
    try:
        with checked_file(directory, ".attempt.lock").open("rb") as stream:
            meta = _lease_meta(stream.fileno())
        deadline = meta["deadline"]
        os.write(ack_fd, b"1")
    finally:
        os.close(ack_fd)
    while (remaining := deadline - time.time()) > 0:
        if ((directory / "receipt.json").exists() or (directory / "failed.json").exists()
                or _pgid_owned_by_attempt(meta) in ("dead", "foreign")):
            return
        time.sleep(min(0.5, remaining))
    if _pgid_owned_by_attempt(meta) == "owned":
        _terminate_pgid(meta)
    if _pgid_owned_by_attempt(meta) not in ("dead", "foreign"):
        return
    try:
        fd = _acquire(directory / ".attempt.lock")
    except BlockingIOError:
        return
    try:
        _write_lease(fd)
        if not (directory / "receipt.json").exists():
            _failed(directory, "profile benchmark timed out after %ds (enforced by remote watchdog); "
                    "process group terminated" % round(deadline - meta["started_at"]))
    finally:
        os.close(fd)


def _start_watchdog(directory):
    read_fd, write_fd = os.pipe()
    try:
        try:
            subprocess.Popen([sys.executable, "-I", "-B", str(directory / "runner.py"),
                              "--watchdog", str(directory), "--ack-fd", str(write_fd)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True, pass_fds=(write_fd,))
        finally:
            os.close(write_fd)
        if not select.select([read_fd], [], [], 5)[0] or os.read(read_fd, 1) != b"1":
            raise RuntimeError("remote profile watchdog did not acknowledge its deadline")
    finally:
        os.close(read_fd)


def _run_benchmark(directory, contract, argv, env, workdir_fd, attempt_fd):
    mode = contract["mode"]
    timeout = contract.get("profile_timeout_seconds") if mode == "profile" else None
    if mode == "profile" and not (type(timeout) is int and 1 <= timeout <= 600):
        raise ValueError("invalid remote profile time cap")
    gate = ("import os,sys; fd=int(sys.argv[1]); assert os.read(fd,1)==b'1'; "
            "os.close(fd); os.execv(sys.argv[2],sys.argv[2:])")
    with (directory / "bench.log").open("wb") as log:
        ready_r, ready_w = os.pipe()
        proc, meta = None, None
        try:
            try:
                proc = subprocess.Popen([sys.executable, "-I", "-B", "-c", gate, str(ready_r), *argv],
                                        cwd=directory, env=env, stdout=log, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True,
                                        pass_fds=(workdir_fd, ready_r))
            finally:
                os.close(ready_r)
            started = time.time()
            token = _pid_start_token(proc.pid)
            if not token:
                raise RuntimeError("remote benchmark has no process start token")
            meta = dict(pgid=proc.pid, pid=proc.pid, start_token=token, attempt_token=identity_key(contract),
                        mode=mode, stage=contract["stage"], directory=str(directory), started_at=started,
                        deadline=started + timeout if timeout is not None else None)
            _write_lease(workdir_fd, meta)
            _write_lease(attempt_fd, meta)
            if timeout is not None:
                _start_watchdog(directory)
            os.write(ready_w, b"1")
        finally:
            os.close(ready_w)
            if proc is not None and sys.exc_info()[0] is not None:
                proc.wait()
        try:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                _terminate_pgid(meta)
                proc.poll()
                raise RuntimeError("profile benchmark timed out after %ds" % timeout) from exc
            if mode == "profile" and _pgid_owned_by_attempt(meta) == "owned":
                _terminate_pgid(meta)
                raise RuntimeError("profile benchmark left a running process group")
        finally:
            if _pgid_owned_by_attempt(meta) in ("dead", "foreign"):
                _write_lease(workdir_fd)
                _write_lease(attempt_fd)
    return proc.returncode


def execute(directory, workdir_fd=None, attempt_fd=None):
    try:
        if workdir_fd is None:
            workdir_fd = _workdir_lease(directory.parent)
        if attempt_fd is None:
            attempt_fd = _acquire(directory / ".attempt.lock")
        _execute(directory, workdir_fd, attempt_fd)
    finally:
        for fd in (attempt_fd, workdir_fd):
            if fd is not None:
                os.close(fd)


def _execute(directory, workdir_fd, attempt_fd):
    contract = json.loads(checked_file(directory, "contract.json").read_bytes())
    argv = [sys.executable, "-B", "bench.py", "--facts", "facts", "--mode", contract["mode"],
            "--out", "results.json"]
    for key in ("run", "task", "dispatch"):
        argv.extend(["--" + key, contract["identity"][key]])
    try:
        env = os.environ.copy()
        guarded = contract.get("guardrails") is True
        mode = contract["mode"]
        if guarded:
            env["ORCA_ATTEMPT_ID"] = identity_key(contract)
            if mode == "full":
                for name in PROFILER_ENV_VARS:
                    env.pop(name, None)
            if mode == "profile":
                env["ORCA_PROFILE_MODE"] = "1"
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
        environment = capture_environment(env, contract["source_root"], candidate) if guarded and mode != "smoke" else None
        returncode = _run_benchmark(directory, contract, argv, env, workdir_fd, attempt_fd)
        if returncode:
            with (directory / "bench.log").open("rb") as stream:
                stream.seek(max(0, os.fstat(stream.fileno()).st_size - 2048))
                detail = stream.read().decode(errors="replace").strip()
            raise RuntimeError("bench.py exited with code %d; see %s\n%s" %
                               (returncode, directory / "bench.log", detail))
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
        if environment is not None:
            receipt["environment"] = environment
        atomic_json(directory / "receipt.json", receipt)
    except Exception as exc:
        _failed(directory, str(exc))


def prepare(root, directory, message):
    try:
        workdir_fd = _workdir_lease(root)
    except BlockingIOError as exc:
        reason = str(exc) if exc.errno is None else "another remote experiment is currently running in this workdir"
        return {"state": "busy", "reason": reason}
    try:
        _prepare(root, directory, message, workdir_fd)
    finally:
        os.close(workdir_fd)


def _prepare(root, directory, message, workdir_fd):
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
        attempt_fd = _acquire(draft / ".attempt.lock")
        try:
            try:
                os.rename(draft, directory)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                return
            try:
                with (directory / "runner.log").open("wb") as log:
                    subprocess.Popen([sys.executable, "-I", "-B", str(directory / "runner.py"),
                                      "--workdir-lock-fd", str(workdir_fd), "--attempt-lock-fd", str(attempt_fd)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                     cwd=directory, close_fds=True, pass_fds=(workdir_fd, attempt_fd))
            except OSError as exc:
                _failed(directory, str(exc))
        finally:
            os.close(attempt_fd)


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
        busy = prepare(root, directory, message)
        if busy is not None:
            return busy
    lease = checked_file(directory, ".attempt.lock")
    if not lease.exists():
        return _collect(directory, contract, action)
    pending = {"state": "pending", "directory": str(directory)}
    try:
        fd = _acquire(lease)
    except BlockingIOError:
        return pending
    try:
        meta = _lease_meta(fd)
        if meta:
            ownership = _pgid_owned_by_attempt(meta)
            if ownership == "unresolved":
                return dict(pending, reason="orphaned process group ownership unresolved")
            if ownership == "owned":
                if meta["mode"] != "profile":
                    return pending
                _terminate_pgid(meta)
                if _pgid_owned_by_attempt(meta) not in ("dead", "foreign"):
                    return dict(pending, reason="orphaned profile process group still alive")
                _failed(directory, "orphaned profile process group terminated after supervisor exit")
            _write_lease(fd)
        return _collect(directory, contract, action, supervised=True)
    finally:
        os.close(fd)


def _collect(directory, contract, action, *, supervised=False):
    try:
        return _read_result(directory, contract, supervised)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        if action == "collect" and contract.get("guardrails") is True and contract["mode"] in ("full", "profile"):
            return {"state": "invalid", "reason": str(exc)}
        raise


def _read_result(directory, contract, supervised):
    if json.loads(checked_file(directory, "contract.json").read_bytes()) != contract:
        raise ValueError("existing launch is bound to different inputs or destination")
    receipt_path = checked_file(directory, "receipt.json")
    if receipt_path.exists():
        raw = checked_file(directory, "results.json").read_bytes()
        receipt = json.loads(receipt_path.read_bytes())
        if not isinstance(receipt, dict) or sha(raw) != receipt.get("raw_sha256"):
            raise ValueError("remote result changed after completion")
        return {"state": "complete", "receipt": receipt, "raw": base64.b64encode(raw).decode()}
    failed = checked_file(directory, "failed.json")
    if supervised and not failed.exists():
        _failed(directory, "remote experiment supervisor exited before recording completion")
    if failed.is_file():
        reason = json.loads(failed.read_bytes())["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("remote failure record has no reason")
        return {"state": "failed", "reason": reason}
    if supervised:
        raise ValueError("remote failure record is not a regular file")
    return {"state": "pending", "directory": str(directory)}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir-lock-fd", type=int)
    parser.add_argument("--attempt-lock-fd", type=int)
    parser.add_argument("--watchdog", type=Path)
    parser.add_argument("--ack-fd", type=int)
    args = parser.parse_args()
    if args.watchdog:
        run_watchdog(args.watchdog, args.ack_fd)
    else:
        execute(Path(__file__).resolve().parent, args.workdir_lock_fd, args.attempt_lock_fd)
