"""Join the two formal, independently sealed measurements before G2."""

import hashlib
import json
import math
import re

from admission import encode, require, safe_file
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


MAX_FAMILY_ROOTS = 32
MAX_VARIANTS = 64
MAX_SQLITE_ROW_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 32 * 1024 * 1024
MAX_VERIFIED_FILES = 2000
MAX_METRICS_PER_RESULT = 512
MAX_RENDERED_BYTES = 4 * 1024 * 1024


class ReadBudget:
    def __init__(self):
        self.remaining_bytes = MAX_TOTAL_INPUT_BYTES
        self.files = 0

    def charge_bytes(self, size):
        require(0 <= size <= self.remaining_bytes, "total input exceeds read budget")
        self.remaining_bytes -= size

    def charge_file(self, path, limit=MAX_JSON_BYTES):
        size = path.stat().st_size
        require(self.files < MAX_VERIFIED_FILES, "verified files exceed read budget")
        require(size <= limit, "file exceeds read budget: " + path.name)
        self.charge_bytes(size)
        self.files += 1
        return size

    def read_file(self, path, limit=MAX_JSON_BYTES):
        size = self.charge_file(path, limit)
        with path.open("rb") as file:
            raw = file.read(size + 1)
        require(len(raw) == size, "file size changed during verification: " + path.name)
        return raw


def digest_file_streaming(path, budget):
    size = budget.charge_file(path)
    hashed = hashlib.sha256()
    with path.open("rb") as file:
        while size:
            chunk = file.read(min(size, 64 * 1024))
            require(chunk, "file truncated during verification: " + path.name)
            hashed.update(chunk)
            size -= len(chunk)
        require(not file.read(1), "file grew during verification: " + path.name)
    return hashed.hexdigest()


def bounded_tree_files(root, budget):
    require(not root.is_symlink() and root.is_dir(), "expected real directory: " + str(root))
    files = {}
    for path in root.rglob("*"):
        require(not path.is_symlink() and (path.is_file() or path.is_dir()), "unexpected input entry: " + str(path))
        if path.is_file():
            name = path.relative_to(root).as_posix()
            files[name] = budget.read_file(safe_file(root, name))
    return files


def _clean_cell(value):
    value = re.sub(r"[\r\n\t\u2028\u2029]+", " ", str(value))
    value = re.sub(r"[\x00-\x1f\x7f]", "", value)
    return re.sub(r"([\\|`*_\[\]<>])", r"\\\1", value)


def environment_comparability(left_receipt, right_receipt, *, compare_candidate_base=True):
    lines, drift = environment_note(left_receipt, right_receipt, right_label="candidate",
                                    compare_candidate_base=compare_candidate_base)
    remotes = [receipt.get("remote_execution") for receipt in (left_receipt, right_receipt)]
    if not any(remotes):
        return lines, drift, ["local_unfingerprinted"]
    environments = [(remote or {}).get("environment") for remote in remotes]
    left, right = (env if isinstance(env, dict) else {} for env in environments)

    def known(env, name, *, candidate):
        observation = env.get(name)
        if not isinstance(observation, dict):
            return False
        if name == "cuda_visible_devices":
            return observation.get("status") == "unset" or (
                observation.get("status") == "set" and isinstance(observation.get("value"), str))
        if name == "host_gpus":
            return observation.get("status") == "ok" and isinstance(observation.get("gpus"), list)
        if name == "packages":
            items = observation.get("items")
            return observation.get("status") == "ok" and isinstance(items, dict) and bool(items) and all(
                isinstance(item, dict) and (item.get("status") == "not_installed" or
                item.get("status") == "installed" and isinstance(item.get("version"), str))
                for item in items.values())
        if candidate:
            return observation.get("kind") == "candidate" and all(isinstance(observation.get(key), str)
                and observation[key] not in ("", "unavailable") for key in ("candidate_base", "candidate_tree"))
        return (observation.get("kind") == "checkout" and isinstance(observation.get("head"), str)
                and observation["head"] not in ("", "unavailable") and type(observation.get("dirty")) is bool)

    unknown = ["unavailable:" + name for name in ("cuda_visible_devices", "host_gpus", "packages", "source")
               if not known(left, name, candidate=False) or not known(right, name, candidate=compare_candidate_base)]
    if "unavailable:packages" not in unknown and left["packages"]["items"].keys() != right["packages"]["items"].keys():
        unknown.append("unavailable:packages")
    return lines, drift, unknown


def _invalid_json_constant(token):
    raise ValueError("invalid JSON constant: " + token)


def parse_vllm_variant_measurements(raw_bytes):
    try:
        obj = json.loads(raw_bytes, parse_constant=_invalid_json_constant)
    except (ValueError, TypeError, RecursionError):
        return "non_standard", {}, {}, None, "invalid_json"
    if not isinstance(obj, dict) or not isinstance(obj.get("measurements"), list):
        return "non_standard", {}, {}, None, "non_standard_payload"
    if len(obj["measurements"]) > MAX_METRICS_PER_RESULT:
        return "non_standard", {}, {}, None, "metric_limit_exceeded"
    rows, directions = {}, {}
    try:
        rows = measurements(obj)
        for sample, key in zip(obj["measurements"], rows):
            direction = sample.get("direction")
            require(direction in (None, "higher_is_better", "lower_is_better"), "invalid metric direction")
            require(math.isfinite(float(rows[key])), "non-finite metric")
            for field in key:
                field.encode("utf-8")
            directions[key] = direction
    except (ValueError, OverflowError):
        return "non_standard", {}, {}, None, "invalid_measurement"
    workload, protocol = obj.get("workload"), obj.get("protocol")

    def valid(value):
        if not (isinstance(value, dict) and value or isinstance(value, str) and value.strip()):
            return False
        try:
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            return len(raw) <= 64 * 1024
        except (ValueError, TypeError, RecursionError):
            return False

    if valid(workload) and valid(protocol):
        return "ok", rows, directions, digest(encode({"workload": workload, "protocol": protocol})), None
    reason = "workload_protocol_incomplete" if "workload" in obj or "protocol" in obj else "workload_protocol_unspecified"
    return "ok", rows, directions, None, reason


def parse_fcfs_variant_cells(raw_bytes, *, expected_source_sha=None, expected_semantics=None):
    from statistics import median

    try:
        obj = json.loads(raw_bytes, parse_constant=_invalid_json_constant)
        require(obj["source_sha256"] and obj["semantics"] and obj["status"] == "complete" and obj["mode"] == "full",
                "missing complete FCFS workload")
        require(expected_source_sha is None or obj["source_sha256"] == expected_source_sha, "FCFS source differs")
        require(expected_semantics is None or obj["semantics"] == expected_semantics, "FCFS semantics differ")
        require(isinstance(obj["cells"], list) and len(obj["cells"]) == 6, "expected six FCFS cells")
        cells = {}
        for cell in obj["cells"]:
            n, position, pairs = cell["n"], cell["position"], cell["pairs"]
            require(type(n) is int and n in (128, 4096) and position in ("head", "middle", "tail")
                    and (n, position) not in cells, "invalid or duplicate FCFS cell")
            require(isinstance(pairs, list) and len(pairs) == 15, "expected 15 FCFS pairs")
            orders = [p["order"] for p in pairs]
            require(set(orders) == {"AB", "BA"} and all(a != b for a, b in zip(orders, orders[1:])), "FCFS order differs")
            require(all(type(pair[key]) is int and pair[key] > 0 and math.isfinite(float(pair[key]))
                        for pair in pairs for key in ("a_ns", "b_ns")), "invalid FCFS latency")
            cells[n, position] = median(pair["b_ns"] for pair in pairs)
        return "ok", cells
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return "non_standard", {}


def _format_variant_delta(candidate, baseline):
    delta = float(candidate) - float(baseline)
    if not math.isfinite(delta):
        return f"{candidate} (Δ unavailable / n/a%)"
    try:
        pct = delta / abs(float(baseline)) if baseline else None
    except OverflowError:
        pct = None
    percent = f"{pct:+.2%}" if pct is not None and math.isfinite(pct) and math.isfinite(pct * 100) else "n/a%"
    return f"{candidate} (Δ {delta:+.6g} / {percent})"


def compare_variants(baseline_info, baseline_raw_bytes, variants, *, template="vllm"):
    require(len(variants) <= MAX_VARIANTS, "too many variants")
    if template == "fcfs":
        status, _ = parse_fcfs_variant_cells(baseline_raw_bytes)
        expected = json.loads(baseline_raw_bytes) if status == "ok" else {}

        def parse(raw):
            result, cells = parse_fcfs_variant_cells(raw, expected_source_sha=expected.get("source_sha256"),
                                                      expected_semantics=expected.get("semantics"))
            rows = {("FCFS B latency", f"{n} {position}", "ns", "median"): value
                    for (n, position), value in cells.items()}
            return result, rows, dict.fromkeys(rows, "lower_is_better"), None, (
                None if result == "ok" else "non_standard_fcfs_workload")
    else:
        parse = parse_vllm_variant_measurements

    base_status, baseline, directions, signature, base_reason = parse(baseline_raw_bytes)
    directed = tuple(key for key in sorted(directions) if directions[key])
    base_criteria = baseline_info["baseline_criteria_sha256"]
    lines, size = [], 0

    def line(value=""):
        nonlocal size
        size += len(value.encode("utf-8")) + 1
        require(size <= MAX_RENDERED_BYTES, "variant comparison exceeds render budget")
        lines.append(value)

    line("# Variant comparison")
    line()
    line("Frozen baseline " + _clean_cell(baseline_info["baseline_ref"]["stage"]) +
         " · family " + _clean_cell(baseline_info["baseline_family_key"]))
    context = [f"{label} {_clean_cell(baseline_info[key]['stage'])}"
               for label, key in (("Plan", "plan_ref"), ("Approval", "approval_ref"), ("Replication", "replication_ref"))
               if key in baseline_info]
    if context:
        line(" · ".join([template, *context]))
    line("Relative change uses Δ / |baseline|, including negative baselines. Zero baselines have no relative change.")
    line()
    line("| Variant | Verdict | Criteria | Environment | Measurements |")
    line("| --- | --- | --- | --- | --- |")
    parsed, excluded, eligible = [], [], []
    for variant in variants:
        label = _clean_cell(variant["label"])
        verdict = variant["verdict"]
        criteria = variant.get("criteria_sha256")
        criterion_label = "unknown" if criteria is None or base_criteria is None else (
            "base" if criteria == base_criteria else "amended")
        drift, unknown = variant.get("drift_fields", ()), variant.get("unknown_reasons", ())
        environment = ", ".join([*drift, *unknown]) or "comparable"
        raw = variant.get("raw_bytes")
        status, rows, variant_directions, workload, reason = parse(raw) if raw is not None else (
            "non_standard", {}, {}, None, "no_results_file")
        reasons = []
        if verdict != "passed":
            reasons.append("verdict:" + verdict)
        if base_status != "ok":
            reasons.append("baseline_measurements_non_standard")
        if status != "ok":
            reasons.append(reason)
        if not directed:
            reasons.append("no_baseline_directed_metrics")
        elif not all(key in rows and variant_directions[key] == directions[key] for key in directed):
            reasons.append("baseline_directed_metrics_incomplete_or_direction_mismatch")
        if template == "vllm" and status == "ok":
            if signature is None or workload is None:
                reasons.extend(dict.fromkeys(r for r in (base_reason, reason) if r))
            elif workload != signature:
                reasons.append("workload_protocol_mismatch")
        reasons.extend([*drift, *unknown])
        if criterion_label != "base":
            reasons.append("criteria_" + criterion_label)
        if reasons:
            excluded.append((label, reasons))
        else:
            eligible.append((label, rows))
        parsed.append((label, rows))
        line(f"| {label} | {_clean_cell(verdict)} | {criterion_label} | {_clean_cell(environment)} | {_clean_cell(reason or status)} |")
    line()
    line("| Variant | Metric | Cohort | Statistic | Unit | Baseline | Variant (Δ / Δ%) |")
    line("| --- | --- | --- | --- | --- | ---: | ---: |")
    for label, rows in parsed:
        for key in sorted(rows):
            metric, cohort, unit, statistic = map(_clean_cell, key)
            base = baseline.get(key)
            value = str(rows[key]) if base is None else _format_variant_delta(rows[key], base)
            line(f"| {label} | {metric} | {cohort} | {statistic} | {unit} | {base if base is not None else 'missing'} | {value} |")
    line()
    line("## Excluded from Pareto ranking")
    if not excluded:
        line("None.")
    for label, reasons in excluded:
        line(f"- {label} — " + ", ".join(map(_clean_cell, reasons)))
    line()
    if len(eligible) < 2 or not directed:
        line("Pareto ranking requires at least two comparable variants and directed baseline metrics.")
    else:
        def score(rows, key):
            return rows[key] if directions[key] == "higher_is_better" else -rows[key]

        line("## Pareto frontier")
        vectors = [(label, tuple(score(row, key) for key in directed)) for label, row in eligible]
        for label, values in vectors:
            if not any(other != values and all(a >= b for a, b in zip(other, values)) for _, other in vectors):
                line("- " + label)
        line()
        line("## Regressions vs baseline")
        for label, row in eligible:
            regressions = [" / ".join(map(_clean_cell, key)) for key in directed if score(row, key) < score(baseline, key)]
            line(f"- {label} — " + (", ".join(regressions) or "none"))
    return "\n".join(lines) + "\n"
