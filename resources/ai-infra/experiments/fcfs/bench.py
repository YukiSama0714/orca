#!/usr/bin/env python3
"""Pinned real-vLLM FCFS comparison; smoke never calls the benchmark clock."""
import argparse
import datetime
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time


SIZES = (128, 4096)
POSITIONS = ("head", "middle", "tail")
WARMUP_PAIRS = 3
MEASURED_PAIRS = 15


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_sources(facts, root, manifest):
    digests = {}
    for name, entry in manifest["files"].items():
        active = (root / name).read_bytes()
        frozen = (facts / "source" / name).read_bytes()
        digest = hashlib.sha256(active).hexdigest()
        require(active == frozen and digest == entry["sha256"],
                f"source mismatch: {name}")
        digests[name] = digest
    return digests


def make_queue(api, items):
    queue = api.create_request_queue(api.SchedulingPolicy.FCFS)
    for item in items:
        queue.add_request(item)
    require(len(queue) == len(items) and
            all(a is b for a, b in zip(queue, items)), "initial identity order")
    return queue


def check_remaining(queue, expected, drain=False):
    actual = list(queue)
    require(len(queue) == len(actual) == len(expected), "survivor length")
    require(all(a is b for a, b in zip(actual, expected)), "survivor identity order")
    if drain:
        for item in expected:
            require(queue.pop_request() is item, "pop identity order")
        require(len(queue) == 0, "queue not empty after pop verification")
    return {"length": len(actual), "length_check_passed": True,
            "survivor_identity_order_check_passed": True,
            "pop_identity_order_check_passed": drain}


def semantic_checks(api, Request, params):
    u, r, v, w = [Request(label, [1], params, None, arrival_time=float(i))
                  for i, label in enumerate(("u", "r", "v", "w"))]
    base = [u, r, v]
    # Each step is (method, argument, expected exception, expected survivors).
    cases = [
        ("empty_list", base, [("A", [], None, base)]),
        ("empty_set", base, [("A", set(), None, base)]),
        ("missing_batch", base, [("A", [w], None, base)]),
        ("missing_single", base, [("B", w, "ValueError", base)]),
        ("duplicate_input", base, [("A", [r, r], None, [u, v])]),
        ("repeated_single", base, [("B", r, None, [u, v]),
                                   ("B", r, "ValueError", [u, v])]),
        ("duplicate_residency_batch", [u, r, v, r], [("A", [r], None, [u, v])]),
        ("duplicate_residency_single", [u, r, v, r], [("B", r, None, [u, v, r])]),
        ("empty_queue_empty_batch", [], [("A", [], None, [])]),
        ("empty_queue_missing_batch", [], [("A", [w], None, [])]),
        ("empty_queue_missing_single", [], [("B", w, "ValueError", [])]),
    ]
    records = []
    for name, initial, steps in cases:
        queue = make_queue(api, initial)
        record = {"case": name, "initial_ids": [x.request_id for x in initial],
                  "initial_object_ids": [id(x) for x in initial], "steps": []}
        for method, argument, expected_exception, expected in steps:
            returned, exception = None, None
            try:
                returned = (queue.remove_requests(argument) if method == "A"
                            else queue.remove_request(argument))
            except Exception as error:
                exception = type(error).__name__
            require(exception == expected_exception,
                    f"{name}: expected {expected_exception}, got {exception}")
            require(returned is None, f"{name}: unexpected return")
            check = check_remaining(queue, expected)
            passed = list(argument) if method == "A" else [argument]
            record["steps"].append({
                "method": method, "argument_type": type(argument).__name__,
                "argument_ids": [x.request_id for x in passed],
                "argument_object_ids": [id(x) for x in passed],
                "outcome": "raised" if exception else "returned",
                "return": None, "exception": exception,
                "survivor_ids": [x.request_id for x in queue],
                "survivor_object_ids": [id(x) for x in queue], **check,
            })
        check_remaining(queue, steps[-1][3], drain=True)
        record["final_pop_identity_order_check_passed"] = True
        records.append(record)
    return {"all_checks_passed": True, "generic_replacement_equivalent": False,
            "identity_matching": "real Request objects; comparisons use is",
            "single_api_empty_input": "not applicable: requires one Request",
            "cases": records}


def run_pair(api, Request, params, n, index, order, timed):
    items = [Request(str(i), [1], params, None, arrival_time=float(i))
             for i in range(n)]
    require(len({id(item) for item in items}) == n, "duplicate timed residency")
    target = items[index]
    expected = items[:index] + items[index + 1:]
    queues = {method: make_queue(api, items) for method in "AB"}
    # Bind calls and build A's singleton container before any timer starts.
    calls = {"A": (queues["A"].remove_requests, [target]),
             "B": (queues["B"].remove_request, target)}
    pair, checks = {"order": order}, {"order": order}
    for method in order:
        operation, argument = calls[method]
        gc_enabled = gc.isenabled()
        gc.disable()
        try:
            if timed:
                start = time.perf_counter_ns()
                returned = operation(argument)
                elapsed = time.perf_counter_ns() - start
            else:
                returned = operation(argument)
        finally:
            if gc_enabled:
                gc.enable()
        require(returned is None, f"{method}: unexpected return")
        require(all(item is not target for item in queues[method]),
                f"{method}: target still resident")
        checks[method] = {
            **check_remaining(queues[method], expected, drain=True),
            "return_none_check_passed": True, "target_absent_check_passed": True,
            "initial_unique_residency_check_passed": True,
        }
        if timed:
            require(type(elapsed) is int and elapsed >= 0, "invalid timer result")
            pair[method.lower() + "_ns"] = elapsed
    return pair, checks


def summarize(pairs):
    result = {}
    for method in ("a", "b"):
        values = [pair[method + "_ns"] for pair in pairs]
        result[method] = {"median_ns": statistics.median(values),
                          "min_ns": min(values), "max_ns": max(values)}
    a, b = result["a"]["median_ns"], result["b"]["median_ns"]
    result.update(median_difference_ns=a - b, median_ratio=a / b if b else None,
                  ratio_defined=b != 0)
    return result


def run_cell(api, Request, params, n, position, mode):
    index = {"head": 0, "middle": n // 2, "tail": n - 1}[position]
    cell = {"n": n, "position": position, "index": index, "warmup": [],
            "pairs": [], "pair_checks": []}
    for i in range(WARMUP_PAIRS):
        _, checks = run_pair(api, Request, params, n, index,
                             "AB" if i % 2 == 0 else "BA", False)
        cell["warmup"].append({"pair": i, **checks})
    if mode == "full":
        for i in range(MEASURED_PAIRS):
            # Continue alternation across the warmup/measurement boundary.
            order = "AB" if (WARMUP_PAIRS + i) % 2 == 0 else "BA"
            pair, checks = run_pair(api, Request, params, n, index, order, True)
            cell["pairs"].append(pair)
            cell["pair_checks"].append({"pair": i, **checks})
        cell["summary"] = summarize(cell["pairs"])
    cell["warmup_verified"] = True
    cell["all_survivor_checks_passed"] = True
    return cell


def execute(args, result):
    facts = args.facts.resolve()
    manifest = json.loads((facts / "provenance.json").read_text())
    root = Path(manifest["local_source_root"]).resolve()
    result["source_sha256"] = check_sources(facts, root, manifest)
    result["facts_provenance_sha256"] = sha256(facts / "provenance.json")
    result["bench_sha256"] = sha256(Path(__file__).resolve())
    # Match probe_source.py's normal imports; never patch or extract vLLM code.
    sys.dont_write_bytecode = True
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import vllm
    from vllm import sampling_params
    from vllm.v1 import request
    from vllm.v1.core.sched import request_queue

    require(Path(vllm.__file__).resolve().parent.parent == root, "vllm root mismatch")
    imported = {}
    for module in (request_queue, request, sampling_params):
        origin = Path(module.__file__).resolve()
        require(origin.is_relative_to(root), f"import outside pinned root: {origin}")
        relative = origin.relative_to(root).as_posix()
        require(relative in result["source_sha256"], f"unlisted import: {origin}")
        imported[module.__name__] = {"path": str(origin), "sha256": sha256(origin)}
        require(imported[module.__name__]["sha256"] == result["source_sha256"][relative],
                f"import changed: {origin}")
    result["environment"] = {
        "python_executable": sys.executable, "python_version": sys.version,
        "python_prefix": sys.prefix, "python_implementation": platform.python_implementation(),
        "host": platform.uname()._asdict(), "cpu_count": os.cpu_count(),
        "processor": platform.processor(), "load_average_before": list(os.getloadavg()),
        "source_root": str(root), "pinned_commit": manifest["commit"],
        "actual_imports": imported, "vllm_version": vllm.__version__,
        "cwd": str(Path.cwd()), "facts": str(facts),
        "clock": vars(time.get_clock_info("perf_counter")),
        "gc_initially_enabled": gc.isenabled(),
        "env": {name: os.environ.get(name) for name in
                ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "HF_HUB_OFFLINE",
                 "TRANSFORMERS_OFFLINE", "CUDA_VISIBLE_DEVICES")},
        "controls": "one process; no affinity/frequency pinning; ambient host load",
        "gpu_budget": 0,
    }
    result["protocol"] = {
        "A": "remove_requests(prebuilt_singleton_list)", "B": "remove_request(target)",
        "warmup_pairs_per_cell": WARMUP_PAIRS,
        "measured_pairs_per_cell": MEASURED_PAIRS if args.mode == "full" else 0,
        "pair_order": "warmup AB,BA,AB; full BA,AB,...,BA (continuous alternation)",
        "pair_isolation": "new Request objects and two new queues each pair; shared identities within pair",
        "request_data": {"prompt_token_ids": [1], "max_tokens": 1,
                         "request_id": "str(index)", "arrival_time": "float(index)"},
        "randomness": "none; deterministic construction, no seed needed",
        "cache": "normal imports and warmup; no model, KV cache, or cache flush",
        "gc": "cyclic GC disabled only around each deletion; restored before verification",
        "timing_scope": "perf_counter_ns around one prebound deletion call including return assignment; "
                        "A list and bound methods prebuilt; construction, GC toggles and checks excluded; "
                        "interpreter and clock overhead retained, no subtraction",
        "smoke_clock_calls": 0 if args.mode == "smoke" else None,
        "verification": "after every call: return, length, target absence, survivor is-order and pop is-order",
    }
    params = sampling_params.SamplingParams(max_tokens=1)
    result["semantics"] = semantic_checks(request_queue, request.Request, params)
    for n in SIZES:
        for position in POSITIONS:
            result["cells"].append(run_cell(request_queue, request.Request, params,
                                            n, position, args.mode))
    require(check_sources(facts, root, manifest) == result["source_sha256"],
            "source changed during run")
    result["source_verified_before_and_after"] = True
    result["environment"]["load_average_after"] = list(os.getloadavg())
    result["status"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", required=True, type=Path)
    parser.add_argument("--mode", required=True, choices=("smoke", "full"))
    parser.add_argument("--out", required=True, type=Path)
    for name in ("run", "task", "dispatch"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    for name in ("run", "task", "dispatch"):
        if not getattr(args, name).strip():
            parser.error(f"--{name} must not be empty")
    try:
        stream = args.out.open("x", encoding="utf-8")
    except FileExistsError:
        parser.exit(2, f"refusing existing output: {args.out}\n")
    result = {"identity": {name: getattr(args, name) for name in ("run", "task", "dispatch")},
              "mode": args.mode, "source_sha256": {}, "semantics": {}, "cells": [],
              "status": "incomplete", "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    with stream:
        try:
            execute(args, result)
        except BaseException as error:
            result["status"] = "failed"
            result["error"] = {"type": type(error).__name__, "message": str(error)}
            raise
        finally:
            result["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            json.dump(result, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
    print(json.dumps({"out": str(args.out.resolve()), "status": result["status"],
                      "mode": args.mode, "cells": len(result["cells"]),
                      "measured_pairs": sum(len(cell["pairs"]) for cell in result["cells"])}))


if __name__ == "__main__":
    main()
