"""Persist and recall lessons across runs in the same workspace."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from materials import digest, immutable
from pilot import encoded, load
from stage_catalog import has_capability


def needs_lesson_review(state):
    return (
        state["status"] in ("completed", "archived", "stopped")
        and not any(row["role"] == "meta_review" and row["status"] in ("ready", "running", "sealed")
                    for row in state["stages"])
    )


def can_distill_lessons(state, lock):
    return needs_lesson_review(state) and has_capability(lock, "meta_review")


def lessons_path(root, state):
    return root.parent / "workspace-lessons" / (digest(state["workspaceId"].encode())[:16] + ".json")


def record_lessons(root, state, handoff):
    path = lessons_path(root, state)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    run_id = load(root / "origin/request.json")["runId"]
    entry = {"runId": run_id, "lessons": handoff["lessons"], "summary": handoff["summary"]}
    # The lock spans Run databases so concurrent reviews preserve both entries.
    with closing(sqlite3.connect(path.parent / "writes.sqlite", timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        entries = load(path) if path.is_file() else []
        if any(row == entry for row in entries):
            return
        entries = [row for row in entries if row["runId"] != run_id]
        draft = NamedTemporaryFile(dir=path.parent, delete=False)
        tmp = Path(draft.name)
        try:
            with draft:
                draft.write(encoded([entry, *entries[:9]]))
                draft.flush()
                os.fsync(draft.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def prior_lessons(root, pilot, state, row):
    snapshot = pilot.control / "facts-recall" / (row["id"] + ".md")
    if not snapshot.is_file():
        path = lessons_path(root, state)
        content = bytearray()
        for entry in load(path) if path.is_file() else []:
            for lesson in entry["lessons"]:
                line = ("- " + " ".join(lesson.split()) + "\n").encode()
                if len(content) + len(line) <= 16 * 1024:
                    content.extend(line)
        immutable(snapshot, bytes(content))
    return snapshot.read_bytes()
