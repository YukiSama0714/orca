"""Validate reviews and carry its blocker IDs across reviewed revisions."""
from evidence import need


def indexed(rows, label):
    need(isinstance(rows, list), label + " must be an array")
    result = {}
    for row in rows:
        need(isinstance(row, dict), label + " item must be an object")
        key = row.get("id")
        need(isinstance(key, str) and bool(key.strip()) and key == key.strip(),
             label + " needs a stable nonblank id")
        need(key not in result, label + " repeats id: " + key)
        result[key] = row
    return result


def text_fields(row, fields):
    for key in fields:
        need(isinstance(row.get(key), str) and row[key].strip(),
             row["id"] + " needs nonblank " + key)


def open_ids(history):
    return {key for key, state in history.items() if state == "open"}


def check_author_responses(handoff, history):
    if not open_ids(history):
        need(handoff.get("responses", []) == [], "no open blockers to respond to")
        return
    responses = indexed(handoff.get("responses"), "responses")
    need(responses.keys() == open_ids(history),
         "responses must address each previous open blocker exactly once")
    for row in responses.values():
        text_fields(row, ("response",))


def check_finding_proof(row, evidence_ids, evidence_commands):
    key, basis = row["id"], row.get("basis")
    if row["severity"] == "blocker":
        need(basis != "unverified", "unverified findings cannot be blockers; verify by execution or downgrade to suggestion")
        need(basis in ("executed", "static_contradiction"), key + " needs an executed or static_contradiction basis")
    elif "basis" in row:
        need(basis in ("executed", "static_contradiction", "unverified"), key + " has invalid basis")
    if basis not in ("executed", "static_contradiction"):
        need("proof" not in row, key + " cannot include proof without a verified basis")
        return
    proof = row.get("proof")
    need(isinstance(proof, dict), key + " needs a structured proof object")
    fields = (("command", 500), ("observed", 1500)) if basis == "executed" else (
        ("location", 300), ("contradiction", 1500)
    )
    for name, limit in fields:
        value = proof.get(name)
        need(isinstance(value, str) and value.strip() and len(value) <= limit,
             f"{key} proof needs nonblank {name} of at most {limit} characters")
    if basis == "executed":
        rc, ident = proof.get("exit_code"), proof.get("evidence_id")
        need(type(rc) is int, key + " executed proof needs an integer exit_code")
        need(isinstance(ident, str) and ident.strip() and (evidence_ids is None or ident in evidence_ids),
             key + " executed proof must reference a frozen evidence_id in this package")
        if evidence_commands is not None and ident in evidence_commands:
            need((proof["command"], rc) in evidence_commands[ident],
                 key + " executed proof does not match an observed command/rc in frozen evidence")


def blocker_states(handoff, previous, *, require_basis=False, evidence_ids=None, evidence_commands=None):
    findings = indexed(handoff.get("findings"), "findings")
    current = set()
    for key, row in findings.items():
        need(row.get("severity") in ("blocker", "suggestion"), key + " needs blocker or suggestion severity")
        need(row.get("status", "open") == "open", key + " must be current in findings")
        text_fields(row, ("trigger", "consequence", "recheck"))
        if require_basis:
            check_finding_proof(row, evidence_ids, evidence_commands)
        if row["severity"] == "blocker":
            current.add(key)
        else:
            need(key not in previous, key + " already identifies a blocker")
    need(handoff["verdict"] == ("changes_requested" if current else "approved"),
         "review verdict contradicts the current blocking findings")
    resolutions = indexed(handoff.get("resolutions", []), "resolutions")
    required = open_ids(previous) | (current & previous.keys())
    need(resolutions.keys() == required, "resolutions must account for each prior open or reopened blocker exactly once")
    updated = previous.copy()
    for key, row in resolutions.items():
        text_fields(row, ("reason",))
        if key not in current:
            expected = "closed"
        elif previous[key] == "open":
            expected = "still_open"
        else:
            expected = "reopened"
        need(row.get("status") == expected, key + " resolution must be " + expected)
        updated[key] = "closed" if expected == "closed" else "open"
    updated.update(dict.fromkeys(current, "open"))
    return updated


def validate_proposed_amendment(handoff):
    proposal = handoff.get("proposed_amendment")
    need(proposal is None or (isinstance(proposal, str) and proposal.strip() and len(proposal) <= 4000),
         "proposed_amendment must be nonblank and at most 4000 characters")


def validate_review_delivery(handoff, subject_sha, previous_states, author_session, reviewer_session, *,
                             require_basis=False, evidence_ids=None, evidence_commands=None):
    need(reviewer_session != author_session, "reviewer is the author")
    need(handoff.get("subject_sha256") == subject_sha, "review targets a different version")
    need(handoff.get("verdict") in ("approved", "changes_requested"), "invalid review verdict")
    validate_proposed_amendment(handoff)
    return {
        "decision": {key: handoff[key] for key in ("subject_sha256", "verdict")},
        "blocker_states": blocker_states(handoff, previous_states, require_basis=require_basis,
                                         evidence_ids=evidence_ids, evidence_commands=evidence_commands),
    }
