"""Render the experiment ledger owned by the SQLite workflow record."""

import re

from materials import digest


COLUMNS = ("ts", "stage", "kind", "commit", "verdict", "summary", "evidence")
HEADER = ("\t".join(COLUMNS) + "\n").encode()
TRUNCATION = b"\t\t\t\t\t[Earlier rows truncated for preview]\t\n"
LIMITS = {"verdict": 80, "summary": 240}
CONTROLS = re.compile(r"[\x00-\x1f\x7f]")
WHITESPACE = str.maketrans("\t\r\n", "   ")


def render_row(entry):
    return ("\t".join(entry[key] for key in COLUMNS) + "\n").encode()


def render_ledger(ledger):
    return HEADER + b"".join(map(render_row, ledger))


def verify_ledger_state(state):
    ledger, sha = state.get("ledger"), state.get("ledgerSha")
    if not ledger:
        if sha is not None:
            raise ValueError("empty experiment ledger cannot carry a digest")
        return None
    raw = render_ledger(ledger)
    if not isinstance(sha, str) or digest(raw) != sha:
        raise ValueError("experiment ledger integrity mismatch")
    return raw


def known_identities(state, extra_identities=()):
    identities = {*state.get("publishedPairs", {}), *extra_identities}
    for row in state.get("stages", ()):
        identities.update((row.get("pair"), row.get("session")))
        if row.get("role") in ("gemini_draft", "opus_draft"):
            identities.add(row["id"])
    return sorted((value for value in identities if isinstance(value, str) and value.strip()),
                  key=lambda value: (-len(value), value))


def prepare_entry(state, entry, *, extra_identities=()) -> tuple[list[dict], str]:
    verify_ledger_state(state)
    ledger = state.get("ledger") or []
    identities = known_identities(state, extra_identities)
    redact = re.compile("|".join(map(re.escape, identities))) if identities else None
    cells = {}
    for key in COLUMNS:
        value = " ".join(CONTROLS.sub("", entry[key].translate(WHITESPACE)).split())
        if key in LIMITS:
            if redact is not None:
                value = redact.sub("[redacted]", value)
            value = value[:LIMITS[key]].strip()
        cells[key] = "'" + value if value.startswith(("=", "+", "-", "@")) else value
    if any((row["stage"], row["kind"]) == (cells["stage"], cells["kind"]) for row in ledger):
        return ledger, state["ledgerSha"]
    next_ledger = [*ledger, cells]
    return next_ledger, digest(render_ledger(next_ledger))


def commit_prepared_entry(state, next_ledger, next_sha):
    state.update(ledger=next_ledger, ledgerSha=next_sha)


def record_entry(state, entry):
    commit_prepared_entry(state, *prepare_entry(state, entry))


def bounded_render(ledger, max_bytes):
    remaining = max_bytes - len(HEADER) - len(TRUNCATION)
    if remaining < 0:
        raise ValueError("experiment ledger preview is too small")
    latest = []
    for entry in reversed(ledger):
        row = render_row(entry)
        if len(row) > remaining:
            break
        latest.append(row)
        remaining -= len(row)
    return HEADER + TRUNCATION + b"".join(reversed(latest))


def read_ledger_bytes(state, *, max_bytes=None):
    raw = verify_ledger_state(state)
    if raw is None:
        raise ValueError("experiment ledger is unavailable")
    if max_bytes is not None and len(raw) > max_bytes:
        return bounded_render(state["ledger"], max_bytes)
    return raw
