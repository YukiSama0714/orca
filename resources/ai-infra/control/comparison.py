"""Join the two formal, independently sealed measurements before G2."""

import json
import math
import re

from admission import require, safe_file
from materials import digest


IDENTITY_FIELDS = ("metric", "cohort", "unit", "statistic")


def measurements(raw):
    rows = {}
    for sample in raw.get("measurements", []):
        require(isinstance(sample, dict), "invalid measurement entry")
        key = tuple(sample.get(k) for k in IDENTITY_FIELDS)
        require(
            all(isinstance(v, str) and v.strip() for v in key) and key not in rows,
            "missing or duplicate metric/cohort/unit/statistic",
        )
        value = sample.get("value")
        require(
            type(value) in (int, float) and math.isfinite(value),
            "measurement value must be finite",
        )
        rows[key] = value
    return rows


def comparison_observations(pilot, baseline, replication):
    packets = []
    for row in (baseline, replication):
        folder = pilot.store / "stages" / row["id"]
        body = safe_file(folder, "receipt.json").read_bytes()
        require(digest(body) == row["sha256"], "baseline receipt changed")
        record = json.loads(body)
        data = safe_file(folder / "files", "results.json").read_bytes()
        require(
            digest(data) == record["files"]["results.json"], "raw measurement changed"
        )
        packets.append(measurements(json.loads(data)))
    return tuple(packets)


def summarize_comparison(pilot, baseline, replication, *, observations=None):
    left, right = comparison_observations(pilot, baseline, replication) if observations is None else observations
    matched = left.keys() & right.keys()
    if not matched:
        return "no comparable observations"
    paired = [abs(right[key] - left[key]) / abs(left[key]) for key in matched if left[key] != 0]
    if not paired:
        return f"{len(matched)} matched observations; relative change unavailable (zero baseline)"
    summary = f"{len(matched)} matched observations; max relative delta {max(paired):.2%}"
    if zero := len(matched) - len(paired):
        summary += f"; {zero} zero-baseline observations excluded"
    if missing := len(left.keys() ^ right.keys()):
        summary += f"; {missing} observations missing a peer"
    return summary


def compare(pilot, baseline, replication, *, observations=None):
    left, right = comparison_observations(pilot, baseline, replication) if observations is None else observations
    lines = [
        "# Baseline and independent replication",
        "",
        "Sources: " + baseline["id"] + " / " + replication["id"] + ".",
        "",
    ]
    if not left and not right:
        lines.append(
            "No comparable aggregate rows were reported. Inspect both sealed raw results and the approved metrics before choosing G2."
        )
    else:
        lines += [
            "Metric | Cohort | Statistic | Unit | Baseline | Replication | Difference (replication − baseline)",
            "---|---|---|---|---:|---:|---:",
        ]
        for key in sorted(left.keys() | right.keys()):
            metric, cohort, unit, statistic = [
                v.replace("|", "／").replace("\n", " ") for v in key
            ]
            delta = right[key] - left[key] if key in left and key in right else None
            fields = [
                metric,
                cohort,
                statistic,
                unit,
                left.get(key),
                right.get(key),
                delta,
            ]
            lines.append(
                " | ".join(str(v) if v is not None else "missing" for v in fields)
            )
    return ("\n".join(lines) + "\n").encode()


def _clean(value):
    value = re.sub(r"[\r\n\t]+", " ", str(value))
    value = re.sub(r"[\x00-\x1f\x7f]", "", value)
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def environment_note(left_receipt, right_receipt, left_label="baseline", right_label="replication",
                     *, compare_candidate_base=False):
    left_remote = left_receipt.get("remote_execution")
    right_remote = right_receipt.get("remote_execution")
    if not left_remote and not right_remote:
        return [], []

    def field(obj, name):
        value = obj.get(name)
        return value if isinstance(value, dict) else {}

    left_env, right_env = (field(r or {}, "environment") for r in (left_remote, right_remote))
    lines = ["", "## Execution environment", "",
             f"| Observation | {_clean(left_label)} | {_clean(right_label)} |", "| --- | --- | --- |"]
    drift = []
    unavailable = "unavailable"

    def row(label, left, right, check=None):
        if check and left != unavailable and right != unavailable and left != right:
            drift.append(check)
        lines.append(f"| {_clean(label)} | {_clean(left)} | {_clean(right)} |")

    def fields(name):
        return field(left_env, name), field(right_env, name)

    def visibility(obj):
        if obj.get("status") == "unset":
            return "unset"
        if obj.get("status") == "set" and isinstance(obj.get("value"), str):
            return f'set({json.dumps(obj["value"], ensure_ascii=False)})'
        return unavailable

    def inventory(obj):
        if obj.get("status") == "ok" and isinstance(obj.get("gpus"), list):
            return json.dumps(obj["gpus"], sort_keys=True, ensure_ascii=False)
        return unavailable

    row("CUDA_VISIBLE_DEVICES", *(visibility(obj) for obj in fields("cuda_visible_devices")), "cuda_visible_devices")
    row("Host GPUs", *(inventory(obj) for obj in fields("host_gpus")), "host_gpus")
    left_pkgs, right_pkgs = (field(obj, "items") if obj.get("status") == "ok" else {} for obj in fields("packages"))

    def package_value(item):
        if item.get("status") == "not_installed":
            return "not_installed"
        if item.get("status") == "installed" and isinstance(item.get("version"), str):
            return f'installed ({item["version"]})'
        return unavailable

    if not (left_pkgs or right_pkgs):
        row("Python packages", unavailable, unavailable)
    for name in sorted(left_pkgs.keys() | right_pkgs.keys()):
        row(name, package_value(field(left_pkgs, name)), package_value(field(right_pkgs, name)), "packages." + name)

    left, right = fields("source")
    head, other_head = (obj.get("head", unavailable) if obj.get("kind") == "checkout" else unavailable
                        for obj in (left, right))
    if compare_candidate_base:
        base = right.get("candidate_base", unavailable) if right.get("kind") == "candidate" else unavailable
        tree = right.get("candidate_tree", unavailable) if right.get("kind") == "candidate" else unavailable
        row("Baseline source HEAD / candidate base", head, base, "source_base_provenance")
        row("Reviewed tree", "—", tree)
        dirty = left.get("dirty") if left.get("kind") == "checkout" else None
        row("Baseline source dirty", unavailable if dirty is None else dirty, "—")
        if dirty is True:
            drift.append("baseline_source_dirty")
    else:
        row("Source HEAD", head, other_head, "source_head")
        row("Tracked source dirty", *(obj.get("dirty", unavailable) if obj.get("kind") == "checkout"
                                      else unavailable for obj in (left, right)), "source_dirty")
    if drift:
        lines.extend(["", environment_drift(drift)])
    return lines, drift


def environment_drift(fields):
    return "Observed environment differences: " + ", ".join(_clean(field) for field in fields) + "." if fields else ""
