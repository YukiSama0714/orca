"""Read sealed upstream deliveries and assemble inputs for the next stage."""

import json
import os
from pathlib import Path
import re
import sys

from admission import FORK_REFS, load_baseline_fork, safe_file
from comparison import environment_note
from development import checkout, git
from experiment_ledger import read_ledger_bytes
from materials import digest, immutable, physical_subdir
from pilot import encoded, load, require
from stage_catalog import has_capability
from workspace_lessons import prior_lessons

BUNDLE = Path(__file__).resolve().parent.parent


def latest(state, role):
    row = latest_optional(state, role)
    if row is None:
        raise StopIteration
    return row


def latest_optional(state, role):
    return next((s for s in reversed(state["stages"])
                 if s["role"] == role and s["status"] == "sealed"), None)


def stage_by_id(state, ident):
    return next(s for s in state["stages"] if s["id"] == ident)


def package(root, row):
    return root / "control/store/stages" / row["id"]


def sealed_receipt(root, row):
    raw = safe_file(package(root, row), "receipt.json").read_bytes()
    require(digest(raw) == row["sha256"], "sealed receipt changed")
    return json.loads(raw)


def sealed_file(root, row, receipt, name):
    raw = safe_file(package(root, row) / "files", name).read_bytes()
    require(digest(raw) == receipt["files"][name], "sealed artifact changed: " + name)
    return raw


def run_baseline_fork(root, *, required=False):
    store = root / "control/store"
    if os.path.lexists(store / "anchor/baseline-fork.json"):
        return load_baseline_fork(store)[0]
    require(not required, "fork is missing its frozen baseline manifest")
    return None


def row_for_ref(state, ref, role):
    row = stage_by_id(state, ref["stage"])
    require((row["role"], row["status"], row["sha256"]) == (role, "sealed", ref["sha256"]),
            "workflow row differs from the frozen baseline: " + role)
    return row


def baseline_row(root, state, role, *, fork=None):
    fork = fork if fork is not None else run_baseline_fork(root, required=bool(state.get("forkedFrom")))
    actual = "review" if role == "approval" else role
    if fork is None:
        return latest_optional(state, actual)
    ref = fork[FORK_REFS[role]]
    return row_for_ref(state, ref, actual) if ref is not None else None


def candidate_environment_note(root, state, verified_row):
    verification = sealed_receipt(root, verified_row)
    ref = verification["parents"]["baseline"]
    if fork := run_baseline_fork(root, required=bool(state.get("forkedFrom"))):
        require(ref == fork["baseline_ref"], "verification refers to a different frozen baseline")
    baseline = row_for_ref(state, ref, "baseline")
    return environment_note(sealed_receipt(root, baseline), verification,
                            right_label="candidate", compare_candidate_base=True)


def blind_slots(root, state, pair):
    raw = safe_file(root / "pairs", pair + ".json").read_bytes()
    require(digest(raw) == state["publishedPairs"][pair], "sealed draft pair changed")
    return {slot: stage_by_id(state, stage)
            for slot, stage in json.loads(raw)["blindSlots"].items()}


def facts_for(request, *, confirmed_at_creation=False):
    raw = request.get("facts")
    require(raw is None or isinstance(raw, str), "facts must be a string")
    facts = {}
    if confirmed_at_creation:
        if request.get("skipFacts") is True and raw and not raw.strip():
            raw = None
        facts["BRIEF.md"] = (raw or "No additional user-supplied facts.").encode()
    if request["template"] == "fcfs":
        profile = BUNDLE / "experiments/fcfs"
        manifest = load(profile / "provenance.json")
        target = request.get("executionTarget")
        source = target["source_root"] if target else request["workspace"]
        require(source, "FCFS requires the pinned vLLM source directory")
        manifest.update(
            local_source_root=source,
            local_python=target["python"] if target else sys.executable,
        )
        facts["provenance.json"] = encoded(manifest)
        facts["FCFS-CONTRACT.md"] = (profile / "contract.md").read_bytes()
        for name, file in manifest["files"].items():
            raw = (profile / "source" / name).read_bytes()
            require(digest(raw) == file["sha256"], "bundled source fixture changed")
            facts["source/" + name] = raw
        if confirmed_at_creation:
            facts["BRIEF.md"] += (
                "\nFCFS benchmark source commit "
                + manifest["commit"]
                + "; GPU budget is zero."
            ).encode()
    return facts


def neutral_source_packet(root, state):
    source = state["source"]
    repo, revision = Path(source["repository"]), source["commit"]
    tree = {}
    for entry in git(repo, "ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if entry:
            meta, name = entry.split(b"\t", 1)
            tree[name.decode("utf-8", errors="surrogateescape")] = meta.split()[0]
    listing = bytearray()
    truncation = b"[source tree truncated]\n"
    for index, name in enumerate(sorted(tree)):
        line = name.replace("\n", "\\n").replace("\r", "\\r").encode("utf-8", errors="backslashreplace") + b"\n"
        if index >= 1999 or len(listing) + len(line) + len(truncation) > 256 * 1024:
            listing.extend(truncation)
            break
        listing.extend(line)
    candidates = set()
    research = "research" if latest_optional(state, "research") else "metrics"
    for role in (research, "research_codebase", "plan", "baseline", "replication"):
        row = baseline_row(root, state, role) if role in FORK_REFS else latest_optional(state, role)
        if row:
            report = sealed_file(root, row, sealed_receipt(root, row), "report.md").decode("utf-8")
            for quoted, token in re.findall(r"[`<]([^`<>\n]+)[`>]|([\w./+@%~:#\\-]+)", report):
                path = (quoted or token.rstrip(".")).removeprefix("./")
                if path not in tree:
                    path = re.sub(r"(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)$", "", path)
                if path in tree:
                    candidates.add(path)
    sources, omitted, byte_count = {}, [], 0
    for name in sorted(candidates):
        object_name = revision + ":" + name
        if (len(sources) >= 20 or tree[name] not in (b"100644", b"100755")
                or re.search(r'[\\:*?"<>|\x00-\x1f\udc80-\udcff]', name)
                or any(n.casefold() == name.casefold() for n in sources)):
            omitted.append(name)
            continue
        size = int(git(repo, "cat-file", "-s", object_name))
        if size > 64 * 1024 or byte_count + size > 512 * 1024:
            omitted.append(name)
            continue
        raw = git(repo, "show", object_name)
        if b"\x00" in raw:
            omitted.append(name)
            continue
        sources[name] = raw
        byte_count += size
    return {"neutral/source-tree.txt": bytes(listing),
            "neutral/source-manifest.json": encoded({"commit": revision, "files": list(sources), "omitted": omitted}),
            **{"neutral/source/" + name: raw for name, raw in sources.items()}}


def prepare_task(root, pilot, state, row, *, lock=None):
    role = row["role"]
    inputs = {}
    fix = ""
    blind_proposals = None
    if lock is None:
        lock = pilot.lock()
    design_smoke = role in ("design", "design_review") and has_capability(lock, "design_smoke")
    # Only signed user decisions reach both independent authors, without prior authors' recommendations.
    if state.get("criteria"):
        inputs["criteria.json"] = encoded(state["criteria"])
    decisions = [record for record in state["decisions"] if role == "meta_review" or record["gate"] != "facts"]
    if role == "meta_review":
        if state.get("ledgerSha") is not None:
            inputs["experiments.tsv"] = read_ledger_bytes(state, max_bytes=512 * 1024)
        for record in decisions:
            require(load(root / "decisions" / (record["token"] + ".json")) == record,
                    "signed decision differs from its recorded receipt")
    if decisions:
        inputs["decisions.json"] = encoded(
            [
                {
                    k: v
                    for k, v in record.items()
                    if k not in ("subjects", "token", "requestSha")
                    and (k != "repository" or not row.get("pair") and role != "design_arbiter")
                }
                for record in decisions
            ]
        )
    if role == "facts":
        if lessons := prior_lessons(root, pilot, state, row):
            inputs["prior-lessons.md"] = lessons
        initial = load(root / "origin/request.json").get("facts")
        if initial:
            inputs["user-notes.md"] = initial.encode()
    if row.get("replyToken"):
        token = row["replyToken"]
        decision = next(r for r in state["decisions"] if r["token"] == token)
        require(load(root / "decisions" / (token + ".json")) == decision,
                "the user's reply differs from its decision record")
        inputs["user-reply.md"] = decision["note"].encode()
    if row.get("pair"):
        if state["phase"] == "design":
            for role_name in ("baseline", "replication"):
                upstream = baseline_row(root, state, role_name)
                inputs[f"neutral/{role_name}-results.json"] = sealed_file(
                    root, upstream, sealed_receipt(root, upstream), "results.json"
                )
            if state.get("source"):
                inputs.update(neutral_source_packet(root, state))
        identity = {
            k: digest(v)
            for k, v in {**pilot.initial_inputs(lock, role), **inputs}.items()
            if k != "role.md"
        }
        row["packetSha"] = digest(encoded(identity))
    if role == "design_arbiter":
        pair = row["arbiterPair"]
        blind_proposals = {"pair": pair, "target_phase": row["pairTarget"]}
        for slot, draft in blind_slots(root, state, pair).items():
            receipt = sealed_receipt(root, draft)
            report = sealed_file(root, draft, receipt, "report.md")
            inputs[f"{slot}/report.md"] = report
            blind_proposals[slot + "_sha256"] = digest(report)
            for item in receipt["evidence"].values():
                name = item["path"]
                if name in ("handoff.json", "evidence.json", "report.md"):
                    continue
                raw = sealed_file(root, draft, receipt, name)
                require(digest(raw) == item["sha256"], "draft evidence changed")
                inputs[f"{slot}/{name}"] = raw
    if role in ("plan", "design") and "arbiter" in row["parents"]:
        arbiter = stage_by_id(state, row["parents"]["arbiter"])
        inputs["arbiter-unblinding.json"] = encoded({
            slot: draft["id"] for slot, draft in blind_slots(root, state, arbiter["arbiterPair"]).items()
        })
    if role == "baseline_analysis":
        replication = stage_by_id(state, row["parents"]["replication"])
        for name, ext, sha in (("baseline-comparison.md", ".md", "summarySha"),
                               ("fcfs-comparison.json", ".json", "fcfsSha")):
            if ext == ".json" and state["template"] != "fcfs":
                continue
            raw = safe_file(root / "comparisons", replication["id"] + ext).read_bytes()
            require(digest(raw) == replication[sha], "baseline comparison changed")
            inputs[name] = raw
    if role == "assessment" and has_capability(lock, "inference_engine_guardrails"):
        verification = stage_by_id(state, row["parents"]["verification"])
        lines, _ = candidate_environment_note(root, state, verification)
        if lines:
            inputs["environment-check.md"] = ("\n".join(lines).lstrip("\n") + "\n").encode()
    if state["template"] == "fcfs" and role == "plan" and "previous_plan" not in row["parents"]:
        inputs["reuse/bench.py"] = (BUNDLE / "experiments/fcfs/bench.py").read_bytes()
    if design_smoke and not lock.get("execution_target_sha256"):
        source = state["source"]
        repo = physical_subdir(pilot.work, "checkouts") / row["id"]
        checkout(repo, Path(source["repository"]), source["commit"])
        inputs["checkout.json"] = encoded({"path": str(repo), "base": source["commit"]})
    if role in ("implementation", "code_review", "candidate_verification"):
        source = state["source"]
        if role == "implementation":
            repo = pilot.work / "candidate"
            previous = []
            if repo.exists() and not (row.get("follow") or row.get("repair") or pilot.spec_file(row["id"]).exists()):
                previous = [
                    load(package(root, prior) / "files/handoff.json")["candidate_sha"]
                    for prior in state["stages"]
                    if prior["role"] == "implementation" and prior["status"] == "sealed"
                ]
            checkout(repo, Path(source["repository"]), source["commit"], preserve_candidates=previous)
        else:
            candidate = stage_by_id(state, row["parents"]["candidate"])
            version = load(package(root, candidate) / "files/handoff.json")[
                "candidate_sha"
            ]
            repo = physical_subdir(pilot.work, "checkouts") / row["id"]
            checkout(repo, pilot.work / "candidate", version)
            require(
                git(repo, "rev-parse", "HEAD").decode().strip() == version,
                "review checkout differs from candidate",
            )
        inputs["checkout.json"] = encoded({"path": str(repo), "base": source["commit"]})
    if role in ("research", "research_codebase", "design", "plan"):
        workspace = state["source"]["repository"] if role == "design" else state["workspace"]
        fix = "Source project for authorized inspection: " + workspace
    if row.get("strict"):
        routing = {
            k: row[k]
            for k in (
                "id",
                "role",
                "model",
                "provider",
                "status",
                "pair",
                "follow",
                "repair",
            )
            if k in row
        }
        routing.update(row["strict"])
        immutable(
            pilot.control / "strict-routing" / (row["id"] + ".json"), encoded(routing)
        )
    return inputs, fix, blind_proposals
