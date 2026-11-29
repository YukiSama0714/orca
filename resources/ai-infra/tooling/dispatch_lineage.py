"""One initial review per plan and one repair successor per rejected task."""
import json

from materials import checked_name, digest, immutable


def slot(store, group, key):
    if len(checked_name(key).parts) != 1:
        raise ValueError("invalid dispatch lineage key")
    return store / "dispatch-lineage" / group / (key + ".json")


def review_chain(store, plan, *, read_file=None):
    path = slot(store, "reviews", plan["sha256"])
    chain = set()
    tip = None
    while path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid dispatch lineage file")
        tip = json.loads(read_file(path) if read_file else path.read_bytes())["stage"]
        if tip in chain:
            raise ValueError("cyclic review repair lineage")
        chain.add(tip)
        path = slot(store, "repairs", tip)
    return chain, tip


def check(store, spec, *, reserve=False, require_reserved=False):
    if spec.get("workflow_version") != "1.9":
        return
    kind, parents = spec["kind"], spec["parents"]
    repair = spec.get("technical_repair")
    if kind in ("baseline", "replication"):
        if review_chain(store, parents["plan"])[1] != parents["approval"]["stage"]:
            raise ValueError("approval does not belong to the authoritative review chain")
    if kind in ("plan", "review") and "previous_review" in parents:
        if kind == "plan":
            previous_plan = parents["previous_plan"]
        else:
            report = store / "stages" / parents["previous_review"]["stage"] / "receipt.json"
            previous_plan = json.loads(report.read_bytes())["parents"]["plan"]
        if review_chain(store, previous_plan)[1] != parents["previous_review"]["stage"]:
            raise ValueError("revision does not reference the authoritative returned review")
    if repair:
        if kind == "review" and repair["stage"] not in review_chain(store, parents["plan"])[0]:
            raise ValueError("cannot repair a review outside the plan's authoritative review chain")
        path = slot(store, "repairs", repair["stage"])
    elif kind == "review":
        path = slot(store, "reviews", parents["plan"]["sha256"])
    else:
        return
    assignment = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    contents = json.dumps({"stage": spec["stage"], "assignment_sha256": digest(assignment)}, sort_keys=True).encode() + b"\n"
    if path.exists():
        if path.is_symlink() or path.read_bytes() != contents:
            raise ValueError("another stage owns this technical repair" if repair else "another stage owns this plan review")
    elif reserve:
        immutable(path, contents)
    elif require_reserved:
        raise ValueError("missing original dispatch reservation")
