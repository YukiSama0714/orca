"""Expose only the inputs and conversations authorized for one workflow dispatch."""

import json

from admission import safe_file
from materials import digest
from pilot import Pilot, require


def chat_visibility(state, row):
    if row.get("pair") and (row["status"] != "sealed" or row["pair"] not in state.get("publishedPairs", {})):
        return "awaiting_pair"
    if row.get("strict"):
        return "isolated"
    return None


def read_bounded(root, name, limit=1024 * 1024):
    path = safe_file(root, name)
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "File is too large for a text preview")
    return raw


def preview_text(raw):
    require(b"\x00" not in raw, "Binary input has no text preview")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Input is not UTF-8 text") from exc


def stage_context(root, state, row, request, *, material):
    require(not row.get("imported"), "Stage context belongs to the source Run; inspect sealed artifacts or the source Run")
    visibility = chat_visibility(state, row)
    require(visibility != "awaiting_pair", "Stage context is withheld for this draft")
    stage = row["id"]
    require(row.get("dispatchId"), "This stage has not been dispatched")
    preflight = json.loads(read_bounded(root, f"control/preflight/{stage}.json"))
    raw_manifest = read_bounded(root, f"control/mounts/{stage}.json", 4 * 1024 * 1024)
    require(digest(raw_manifest) == preflight["mounts_sha256"], "Stage input manifest changed")
    manifest = json.loads(raw_manifest)
    require(preflight["stage"] == manifest["stage"] == stage, "Stage input identity changed")
    files = manifest["files"]
    remote_mount = None
    native_stage = stage
    native_root = "control"
    prompt = f"control/specs/{stage}.txt"
    remote_prompt_sha = None
    if visibility == "isolated":
        author = released_author(root, state, row)
        native_root, native_stage = author["folder"], author["nativeStage"]
        prompt = f"{native_root}/{stage}.txt"
        remote_mount = json.loads(read_bounded(root, f"{native_root}/{stage}.mounts.json", 4 * 1024 * 1024))
        require({name[7:]: sha for name, sha in remote_mount.items() if name.startswith("inputs/")} == files,
                "Isolated input list differs from the released assignment")
        require(remote_mount["assignment.json"] == manifest["spec_sha256"],
                "Remote assignment differs from the released manifest")
        remote_prompt_sha = remote_mount["prompt.txt"]
    start = json.loads(read_bounded(root, f"{native_root}/native/{native_stage}.start.json"))
    require(start["dispatchId"] == row["dispatchId"], "Stage dispatch changed")
    pilot = Pilot(root)
    materials = {"assignment.json": ("assignment.json", manifest["spec_sha256"])}
    if "workflow.md" not in files:
        assignment = read_bounded(pilot.work, f"jobs/{stage}/assignment.json")
        require(digest(assignment) == manifest["spec_sha256"], "Assigned input changed since dispatch")
        workflow_sha = json.loads(assignment)["workflow_sha256"]
        require(remote_mount is None or remote_mount.get("AGENTS.md") == workflow_sha,
                "Remote workflow rules differ from the Run")
        materials["AGENTS.md"] = ("AGENTS.md", workflow_sha)
    materials.update({name: ("inputs/" + name, files[name]) for name in sorted(files)})
    if material:
        name = request.get("name")
        require(isinstance(name, str) and name in materials, "Input was not assigned to this stage")
        path, checksum = materials[name]
        raw = read_bounded(pilot.work, f"jobs/{stage}/{path}")
        require(digest(raw) == checksum, "Assigned input changed since dispatch")
        return {"text": preview_text(raw)}
    intent = json.loads(read_bounded(root, f"{native_root}/native/{native_stage}.intent.json"))
    raw_prompt = read_bounded(root, prompt)
    require(intent["stage"] == native_stage and digest(raw_prompt) == intent["prompt_sha256"],
            "Assigned prompt changed since dispatch")
    require(remote_prompt_sha is None or remote_prompt_sha == intent["prompt_sha256"],
            "Remote prompt differs from the released assignment")
    return {"prompt": preview_text(raw_prompt), "materials": list(materials)}


def released_author(root, state, row):
    require(chat_visibility(state, row) == "isolated" and row["status"] == "sealed",
            "Both strict drafts must be jointly released before reading this chat")
    from strict_pair import config_digest, validate

    stage, pair = row["id"], row["pair"]
    raw = read_bounded(root, f"pairs/{pair}.json")
    require(digest(raw) == state["publishedPairs"][pair], "Joint release receipt changed")
    release = json.loads(raw)
    drafts = [s for s in state["stages"] if s.get("pair") == pair and s["status"] == "sealed"]
    bindings = [{"stage": s["id"], **{k: s[k] for k in ("sha256", "dispatchId", "session")}} for s in drafts]
    require(release["pair"] == pair and len(drafts) == 2 and bindings == release["authors"]
            and {s["role"] for s in drafts} == {"gemini_draft", "opus_draft"},
            "This dispatch does not belong to the jointly released drafts")
    receipts = {}
    for s in drafts:
        receipt = read_bounded(root, f"control/store/stages/{s['id']}/receipt.json")
        require(digest(receipt) == s["sha256"], "Sealed author receipt changed")
        receipts[s["id"]] = json.loads(receipt)
    canonical = receipts[stage]
    require((canonical["stage"], canonical["kind"]) == (stage, row["role"]),
            "Sealed receipt belongs to another author")
    done = canonical["done"]
    directory = f"control/strict/{pair}"
    config = read_bounded(root, directory + "/config.json")
    proof = read_bounded(root, directory + "/attestation.json")
    require(digest(config) == row["strict"]["configSha"] and digest(proof) == row["strict"]["proofSha"],
            "Strict author placement changed")
    config, proof = json.loads(config), json.loads(proof)
    validate(config)
    require(proof["config"] == config_digest(config), "Attestation belongs to a different configuration")
    slot = {"opus_draft": "opus", "gemini_draft": "gemini"}[row["role"]]
    endpoint, owner = config[slot], proof["owners"][slot]
    environment = digest(json.dumps(owner, sort_keys=True).encode())
    require(done["stage"] == stage and done["dispatch"] == row["dispatchId"]
            and done["remote_run"] == endpoint["runId"] and done["remote_environment"] == environment
            and done["session"] == row["session"] and row["session"].startswith(environment + "/orca_session_id:"),
            "Sealed remote identity differs from the attested dispatch")
    key = digest((canonical["run"] + "/" + pair).encode())[:32]
    return {"folder": directory + "/" + slot, "nativeStage": key + "-" + stage,
            "endpoint": endpoint, "owner": owner, "task": done["task"], "dispatch": done["dispatch"],
            "session": done["session"].removeprefix(environment + "/")}


def isolated_chat(root, state, row, cursor):
    require(not row.get("imported"), "Stage context belongs to the source Run; inspect sealed artifacts or the source Run")
    author = released_author(root, state, row)
    from strict_pair import call

    return call(author["endpoint"], "transcript", **{k: author[k] for k in ("owner", "task", "dispatch", "session")},
                cursor=cursor)
