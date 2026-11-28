"""Join the two formal, independently sealed measurements before G2."""

import json
import math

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
