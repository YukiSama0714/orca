"""Resolve public experiment coordinates with the same parser used for measurement."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tooling"))
from ssh_target import check_target, parse_host, validate_target


def resolve(request):
    destination, port = parse_host(request["host"], request.get("port"))
    return validate_target({
        "destination": destination, "port": port, "workdir": request["workdir"],
        "python": request.get("python") or "python3", "source_root": request.get("sourceRoot") or None,
    })


if __name__ == "__main__":
    try:
        target = resolve(json.load(sys.stdin))
        if sys.argv[1:] == ["probe"]:
            remote = check_target(target)["remote"]
            target = {"hostname": remote["hostname"], "python": remote["python_executable"]}
        elif sys.argv[1:] != ["normalize"]:
            raise ValueError("Unknown SSH operation")
        print(json.dumps(target))
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(str(exc))
