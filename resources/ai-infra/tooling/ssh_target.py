"""Configure an SSH measurement target and check it without starting an experiment."""
import argparse
import ipaddress
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import time


FIELDS = ("destination", "port", "python", "workdir", "source_root")


def destination(value):
    if not isinstance(value, str) or not value or len(value) > 320 or value.count("@") > 1:
        raise ValueError("SSH 目标应为别名、主机名或 user@host")
    user, sep, host = value.rpartition("@")
    if sep and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user):
        raise ValueError("SSH 用户名格式错误；额外的登录参数可在 OpenSSH Host 别名中配置")
    if ":" in host:
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        address, scope, interface = host.partition("%")
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            raise ValueError("SSH 端口请用 --port 或 ssh -p 指定；IPv6 目标可写为 user@[地址]") from None
        if scope and not re.fullmatch(r"[A-Za-z0-9_.-]+", interface):
            raise ValueError("IPv6 接口名无效")
    elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,252}", host):
        raise ValueError("SSH 目标应为单个主机名、IP 地址或 OpenSSH Host 别名")
    return user + sep + host


def port_number(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("SSH 端口须为 1 至 65535 的整数")
    return value


def parse_host(text, port=None):
    if not isinstance(text, str) or len(text) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError("请输入单行 SSH 主机或 ssh -p 命令")
    text = text.strip()
    if re.match(r"^ssh(?: |$)", text):
        args = shlex.split(text)[1:]
        if len(args) == 3 and args[0] == "-p":
            number, args = args[1], args[2:]
        elif len(args) == 2 and args[0].startswith("-p"):
            number, args = args[0][2:], args[1:]
        else:
            number = None
        if len(args) != 1:
            raise ValueError("支持 ssh user@host 或 ssh -p PORT user@host；跳板和密钥可写入本机 SSH 配置")
        if number is not None:
            if not re.fullmatch(r"[0-9]{1,5}", number):
                raise ValueError("ssh -p 后须填写端口号")
            parsed = port_number(int(number))
            if port is not None and port != parsed:
                raise ValueError("SSH 命令和 --port 的端口不同")
            port = parsed
        text = args[0]
    return destination(text), None if port is None else port_number(port)


def remote_path(value, label):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or not value.isprintable():
        raise ValueError(f"{label}须填写远端 POSIX 绝对路径")
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts or value.startswith("//"):
        raise ValueError(f"{label}须使用绝对路径且各级目录应明确")
    return str(path)


def validate_target(config):
    if not isinstance(config, dict) or set(config) != set(FIELDS):
        raise ValueError("SSH 目标 JSON 的字段须为 " + ", ".join(FIELDS))
    return {
        "destination": destination(config["destination"]),
        "port": None if config["port"] is None else port_number(config["port"]),
        "python": "python3" if config["python"] == "python3" else remote_path(config["python"], "Python"),
        "workdir": remote_path(config["workdir"], "实验目录"),
        "source_root": None if config["source_root"] is None else remote_path(config["source_root"], "源码目录"),
    }


def ssh_argv(config, command_argv):
    target = validate_target(config)
    if not isinstance(command_argv, (list, tuple)) or not command_argv or not all(
        isinstance(arg, str) and "\0" not in arg for arg in command_argv
    ):
        raise ValueError("远端命令应是参数列表")
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=10", "-o", "ClearAllForwardings=yes", "-o", "UpdateHostKeys=no",
            "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ForwardAgent=no"]
    if target["port"] is not None:
        args.extend(["-p", str(target["port"])])
    return args + ["--", target["destination"], shlex.join(command_argv)]


PROBE = """
import getpass, json, os, platform, socket, sys
from pathlib import Path

work = Path(sys.argv[1])
source = Path(sys.argv[2]) if sys.argv[2] else None
ancestor = work
while not ancestor.exists() and ancestor != ancestor.parent:
    if ancestor.is_symlink():
        sys.exit("实验目录路径含失效链接")
    ancestor = ancestor.parent
if sys.version_info < (3, 9):
    sys.exit("远端 Python 须为 3.9 或更高版本")
if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
    sys.exit("远端实验目录或已存在的上级目录缺少写入/进入权限")
if source and (not source.is_dir() or not os.access(source, os.R_OK | os.X_OK)):
    sys.exit("远端源码目录不可读取或无法进入")
print(json.dumps(dict(hostname=socket.gethostname(), account=getpass.getuser(),
    python_executable=sys.executable, python_version=platform.python_version(),
    workdir_exists=work.is_dir(), writable_ancestor=str(ancestor),
    source_root=str(source) if source else None, mode="read_only")))
"""


def check_target(config, *, timeout=30):
    target = validate_target(config)
    argv = ssh_argv(target, [target["python"], "-B", "-I", "-", target["workdir"], target["source_root"] or ""])
    started = time.monotonic()
    try:
        reply = subprocess.run(argv, input=PROBE, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"SSH 只读检查超过 {timeout} 秒，核对主机可达性与 SSH 配置") from None
    if reply.returncode:
        raise ValueError(f"SSH 只读检查退出码 {reply.returncode}。{reply.stderr.strip()[-1800:]}")
    try:
        facts = json.loads(reply.stdout)
    except ValueError:
        raise ValueError("远端预检没有返回 JSON，请检查登录脚本的额外输出") from None
    if not isinstance(facts, dict) or facts.get("mode") != "read_only" or not facts.get("python_executable"):
        raise ValueError("远端预检回执缺少 Python 身份")
    return {"target": target, "elapsed_seconds": round(time.monotonic()-started, 3), "remote": facts}


def configure(args):
    from materials import immutable
    interactive = args.host is None
    host = args.host if not interactive else input("SSH 主机、别名或 ssh -p 命令：")
    dest, port = parse_host(host, args.port)
    workdir = args.workdir
    if interactive:
        if port is None:
            value = input("SSH 端口（回车沿用 SSH 配置）：").strip()
            if value:
                if not re.fullmatch(r"[0-9]{1,5}", value):
                    raise ValueError("SSH 端口须为数字")
                port = port_number(int(value))
        if workdir is None:
            workdir = input("远端实验目录（绝对路径）：").strip()
    elif workdir is None:
        raise ValueError("命令行指定 --host 时也要提供 --workdir")
    python = args.python
    source = args.source_root
    if interactive and python is None:
        python = input("远端 Python（回车选 python3）：").strip()
    if interactive and source is None:
        source = input("远端源码目录（可选，回车跳过）：").strip()
    config = validate_target(dict(destination=dest, port=port, python=python or "python3", workdir=workdir,
                                  source_root=source or None))
    immutable(args.out, (json.dumps(config, ensure_ascii=False, indent=2)+"\n").encode())
    return {"saved": str(args.out), "target": config}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("configure", help="保存远端 SSH 目标，省略 --host 时逐项询问")
    create.add_argument("--out", type=Path, required=True)
    create.add_argument("--host", help="OpenSSH 别名、user@host 或引号包围的 ssh -p 命令")
    create.add_argument("--port", type=int)
    create.add_argument("--workdir")
    create.add_argument("--python", help="python3 或远端解释器绝对路径")
    create.add_argument("--source-root")
    check = commands.add_parser("check", help="以只读方式检查 SSH、Python 和远端目录条件")
    check.add_argument("--target", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = configure(args) if args.command == "configure" else check_target(json.loads(args.target.read_bytes()))
    except (ValueError, OSError, EOFError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
