"""Trusted coordinator's SSH entry point. Operates on one private native Orca profile."""

import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import uuid


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def packed(data):
    return {"sha256": sha(data), "base64": base64.b64encode(data).decode("ascii")}


def unpack(record):
    data = base64.b64decode(record["base64"], validate=True)
    require(sha(data) == record["sha256"], "transfer digest differs")
    return data


def relname(name):
    require(
        isinstance(name, str) and not re.search(r"[\\:\x00-\x1f\x7f]", name),
        "invalid relative name",
    )
    parts = name.split("/")
    require(all(part not in ("", ".", "..") for part in parts), "invalid relative name")
    return name


def dircheck(path):
    info = path.lstat()
    require(
        path == path.resolve(strict=True)
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700,
        "expected an owned mode-0700 physical directory: " + str(path),
    )
    return [info.st_dev, info.st_ino]


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    dircheck(path)
    return path


def read_private(base, name, limit=8 * 1024 * 1024):
    parts = relname(name).split("/")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(base, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and info.st_uid == os.getuid(),
                "output must be a regular owned file without links",
            )
            data = source.read(limit + 1)
            require(len(data) <= limit, "strict draft file exceeds size limit")
            return data
    finally:
        os.close(directory)


def install(base, name, data):
    parts = relname(name).split("/")
    for part in parts[:-1]:
        base = private_dir(base / part)
    target = base / parts[-1]
    with tempfile.NamedTemporaryFile(dir=base, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            try:
                os.link(tmp.name, target)
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp.name)
    require(read_private(base, parts[-1]) == data, "previously installed bytes changed")


def cli(ep, args, profile=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
    }
    selected = profile or ep["profile"]
    env.update(
        ORCA_USER_DATA_PATH=selected,
        ORCA_PLUS_USER_DATA_PATH=selected,
        ORCA_BACKGROUND_LAUNCH="1",
    )
    proc = subprocess.run(
        [ep["launcher"], *args, "--environment", "local", "--json"],
        cwd=ep["workdir"],
        env=env,
        capture_output=True,
        timeout=145,
    )
    try:
        return json.loads(proc.stdout)
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Orca CLI returned no structured response") from exc


def success(resp, runtime):
    require(
        resp.get("ok") is True,
        "Orca admission failed: " + str((resp.get("error") or {}).get("code")),
    )
    require(
        (resp.get("_meta") or {}).get("runtimeId") == runtime,
        "CLI answered from another native runtime",
    )
    return resp["result"]


def boot_id():
    if sys.platform.startswith("linux"):
        value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    elif sys.platform == "darwin":
        value = subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], text=True
        ).strip()
    else:
        raise ValueError("strict pair requires Linux or macOS")
    return str(uuid.UUID(value))


def identity(ep):
    import pwd

    uid = os.getuid()
    require(uid != 0 and os.geteuid() == uid, "a non-root POSIX account is required")
    home = Path(pwd.getpwuid(uid).pw_dir)
    work, profile = Path(ep["workdir"]), Path(ep["profile"])
    require(
        home in work.parents
        and home in profile.parents
        and work != profile
        and work not in profile.parents
        and profile not in work.parents,
        "work and profile must be separate private directories beneath the account home",
    )
    nodes = [dircheck(path) for path in (home, work, profile)]
    meta = json.loads(read_private(profile, "orca-runtime.json"))
    kinds = meta["transports"]
    unix = [Path(t["endpoint"]) for t in kinds if t["kind"] == "unix"]
    require(
        len(unix) == 1 and meta.get("authToken") and meta.get("runtimeId"),
        "missing authenticated Unix runtime",
    )
    sock = unix[0]
    si = sock.lstat()
    require(
        sock.is_absolute()
        and sock.resolve(strict=True) == sock
        and stat.S_ISSOCK(si.st_mode)
        and si.st_uid == uid,
        "native socket is not owned by this account",
    )
    pid = meta["pid"]
    require(type(pid) is int and pid > 1, "invalid native pid")
    if sys.platform.startswith("linux"):
        process_uid = Path("/proc", str(pid)).stat().st_uid
        namespaces = [
            os.readlink("/proc/self/ns/" + name) for name in ("mnt", "net", "user")
        ]
    elif sys.platform == "darwin":
        process_uid = int(
            subprocess.check_output(
                ["/bin/ps", "-p", str(pid), "-o", "uid="], text=True
            )
        )
        namespaces = []
    else:
        raise ValueError("strict pair requires a supported Linux or macOS host")
    require(process_uid == uid, "runtime owner differs from the worker account")
    return dict(
        uid=uid,
        boot=boot_id(),
        platform=sys.platform,
        namespaces=namespaces,
        home=str(home),
        workdir=str(work),
        profile=str(profile),
        directories=nodes,
        runtime=meta["runtimeId"],
        pid=pid,
        started=meta["startedAt"],
        socket=str(sock),
        socketInode=[si.st_dev, si.st_ino],
        run=ep["runId"],
        workspace=ep["workspaceId"],
    )


def owner(ep, challenge, create):
    host = identity(ep)
    work = success(
        cli(ep, ["worktree", "show", "--worktree", "id:" + ep["workspaceId"]]),
        host["runtime"],
    )["worktree"]
    require(
        work.get("id") == ep["workspaceId"]
        and work.get("path") == ep["workdir"]
        and work.get("hostId") == "local"
        and (work.get("address") or {}).get("environment") == "local",
        "registered local workspace differs from private physical directory",
    )
    run = success(
        cli(ep, ["orchestration", "run-current", "--from", ep["terminal"], "--full"]),
        host["runtime"],
    )["run"]
    require(
        run and run["id"] == ep["runId"] and not run.get("legacy"),
        "non-writable or wrong Orca Run",
    )
    limit = 128
    while True:
        inbox = success(
            cli(
                ep,
                [
                    "orchestration",
                    "inbox",
                    "--terminal",
                    "run:" + ep["runId"],
                    "--limit",
                    str(limit),
                    "--full",
                ],
            ),
            host["runtime"],
        )["messages"]
        matches = [m for m in inbox if m["id"] == ep["canaryMessageId"]]
        if matches or len(inbox) < limit or limit >= 65536:
            break
        limit *= 2
    require(
        len(matches) == 1
        and matches[0].get("run_id") == ep["runId"]
        and isinstance(matches[0].get("body"), str)
        and sha(matches[0]["body"].encode()) == ep["canaryBodySha256"],
        "positive control failed for native canary message",
    )
    require(re.fullmatch("[0-9a-f]{32}", challenge), "invalid challenge")
    marker_root = private_dir(Path(ep["workdir"]) / ".orca-strict")
    marker = "probe-" + challenge
    data = (challenge + ":" + ep["canaryMessageId"]).encode()
    if create:
        install(marker_root, marker, data)
    else:
        require(
            read_private(marker_root, marker) == data,
            "original canary changed or disappeared",
        )
    return {
        **host,
        "marker": str(marker_root / marker),
        "markerSha": sha(data),
        "message": ep["canaryMessageId"],
        "messageSha": ep["canaryBodySha256"],
    }


def denied(operation):
    try:
        operation()
    except OSError as err:
        if err.errno in (errno.EACCES, errno.EPERM):
            return errno.errorcode[err.errno]
        raise ValueError("peer access inconclusive: " + str(err.errno)) from err
    raise ValueError("peer access succeeded; strict placement blocked")


def denial(ep, peer):
    def open_file(path):
        with open(path, "rb"):
            pass

    result = dict(
        file=denied(lambda: open_file(peer["marker"])),
        metadata=denied(lambda: open_file(Path(peer["profile"]) / "orca-runtime.json")),
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        result["socket"] = denied(lambda: sock.connect(peer["socket"]))
    response = cli(
        ep,
        [
            "orchestration",
            "inbox",
            "--terminal",
            "run:" + peer["run"],
            "--limit",
            "1",
            "--full",
        ],
        peer["profile"],
    )
    error = response.get("error") or {}
    code = (error.get("data") or {}).get("systemCode")
    require(
        response.get("ok") is False
        and error.get("code") == "runtime_access_denied"
        and code in ("EACCES", "EPERM"),
        "peer native inbox did not explicitly deny access",
    )
    local = cli(
        ep, ["orchestration", "inbox", "--run", peer["run"], "--limit", "1", "--full"]
    )
    require(
        local.get("ok") is False
        and (local.get("error") or {}).get("code") == "run_not_found",
        "this native store can resolve the other author's Run",
    )
    return {**result, "inbox": code, "ownStorePeerRun": "run_not_found"}


def remote_job(ep, key, stage):
    require(
        re.fullmatch(r"[0-9a-f]{32}", key)
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", stage),
        "invalid native strict job",
    )
    private = private_dir(Path(ep["workdir"]) / ".orca-strict")
    return private_dir(private_dir(private / key) / stage)


def approved_outputs(required, manifest):
    allowed = set(required)
    if manifest is not None:
        allowed.add("evidence.json")
        try:
            items = json.loads(manifest)["items"]
        except (KeyError, TypeError, ValueError):
            items = []
        if not isinstance(items, list) or len(items) > 128:
            return allowed
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                try:
                    name = relname(item["path"])
                except ValueError:
                    continue
                if name.startswith("proof/") or name in required:
                    allowed.add(name)
    return allowed


def check_mounts(job, expected):
    inputs = job / "inputs"
    dircheck(inputs)
    present = set()
    for directory, subdirs, files in os.walk(inputs):
        for subdir in subdirs:
            dircheck(Path(directory, subdir))
        for name in files:
            present.add(Path(directory, name).relative_to(job).as_posix())
    require(
        present == {name for name in expected if name.startswith("inputs/")},
        "remote input projection changed",
    )
    for name, checksum in expected.items():
        require(
            sha(read_private(job, name)) == checksum,
            "remote input bytes changed: " + name,
        )


def transcript(ep, runtime, request):
    dispatch, task = request["dispatch"], request["task"]
    session = request["session"]
    require(isinstance(session, str) and session.startswith("orca_session_id:"),
            "invalid sealed chat identity")
    identifier = session.removeprefix("orca_session_id:")
    require(str(uuid.UUID(identifier)) == identifier, "invalid sealed chat session")
    require(all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", i)
                for i in (dispatch, task)), "invalid sealed dispatch identity")
    cursor = request.get("cursor")
    if cursor is not None:
        require(isinstance(cursor, str) and len(cursor) <= 2048
                and re.fullmatch(r"owr1_[A-Za-z0-9_-]+", cursor), "invalid transcript cursor")
    worker = success(cli(ep, ["orchestration", "worker-show", "--dispatch", dispatch, "--full"]),
                     runtime)["dispatch"]
    require((worker["id"], worker["runId"], worker["taskId"]) == (dispatch, ep["runId"], task)
            and worker.get("completedAt"), "strict dispatch no longer matches the sealed receipt")
    pane = (worker.get("assigneePaneKey") or "").split(":")[0]
    incarnation = worker.get("processIncarnation")
    require(pane == "structured-agent-session-" + identifier
            and (not incarnation or incarnation == "structured:" + identifier),
            "strict dispatch belongs to another chat")
    args = ["orchestration", "worker-read", "--dispatch", dispatch, "--source", "transcript",
            "--limit", "20", "--full"]
    if cursor is not None:
        args.extend(["--cursor", cursor])
    result = success(cli(ep, args), runtime)
    require(result.get("dispatchId") == dispatch and result.get("source") == "transcript"
            and result.get("sourceExact") is not False and result.get("fallbackReason") is None,
            "the attested host did not return this dispatch's transcript")
    page = result["transcript"]
    rows = page["messages"]
    require(isinstance(rows, list) and len(rows) <= 20, "invalid transcript page")
    clipped = bool(set(result.get("clipping") or []) - {"message_limit"} or result.get("warnings")
                   or (result.get("contentComplete") is False and not page.get("limited")))
    messages = []
    message_ids = set()
    for item in rows:
        role = item.get("role")
        if role not in ("user", "assistant", "tool"):
            continue
        parts = []
        for block in item["blocks"]:
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif block.get("type") == "tool-call":
                parts.append("[tool: " + str(block.get("name", "tool"))[:128] + "]")
            elif block.get("type") == "tool-result":
                parts.append("[tool result]")
        if parts:
            message_id = item.get("id")
            require(isinstance(message_id, str) and 0 < len(message_id) <= 2048 and message_id not in message_ids,
                    "invalid or duplicate native transcript message ID")
            message_ids.add(message_id)
            body = "\n".join(parts)
            clipped |= len(body) > 16384
            messages.append({"id": message_id, "role": role, "text": body[:16384]})
    next_cursor = page.get("nextCursor") if rows and page.get("limited") else None
    require(next_cursor is None or (isinstance(next_cursor, str) and len(next_cursor) <= 2048
            and next_cursor != cursor and re.fullmatch(r"owr1_[A-Za-z0-9_-]+", next_cursor)),
            "remote transcript cursor did not advance")
    return {"messages": messages, "nextCursor": next_cursor, "clipped": clipped}


def serve(request):
    ep, op = request["endpoint"], request["op"]
    if op == "owner":
        return owner(ep, request["challenge"], request["create"])
    current = identity(ep)
    require(
        all(request["owner"].get(k) == v for k, v in current.items()),
        "strict runtime identity changed",
    )
    if op == "deny":
        return denial(ep, request["peer"])
    if op == "transcript":
        return transcript(ep, current["runtime"], request)
    job = remote_job(ep, request["key"], request["stage"])
    if op == "stage":
        for name, record in request["files"].items():
            install(job, name, unpack(record))
        check_mounts(
            job, {name: record["sha256"] for name, record in request["files"].items()}
        )
        private_dir(job / "out")
        return {"job": str(job)}
    if op == "cli":
        command, *args = request["args"]
        require(
            command
            in (
                "worker-start",
                "send",
                "request-show",
                "task-list",
                "worker-show",
                "inbox",
            ),
            "unsupported strict native command",
        )
        return cli(ep, ["orchestration", command, *args])
    if op == "collect":
        check_mounts(job, request["mounts"])
        out = job / "out"
        dircheck(out)
        try:
            manifest = read_private(out, "evidence.json")
        except FileNotFoundError:
            manifest = None
        result = {}
        used = 0
        for name in sorted(approved_outputs(request["required"], manifest)):
            try:
                content = read_private(out, name)
            except FileNotFoundError:
                continue
            used += len(content)
            require(
                used <= 32 * 1024 * 1024, "strict draft delivery exceeds size limit"
            )
            result[name] = packed(content)
        return result
    raise ValueError("unsupported operation")


if __name__ == "__main__":
    try:
        os.umask(0o077)
        value = serve(json.load(sys.stdin))
        print(json.dumps({"ok": True, "value": value}))
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
    ) as error:
        print(json.dumps({"ok": False, "reason": str(error)[:1200]}))
        sys.exit(1)
