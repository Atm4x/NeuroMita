"""Export one Python world as a self-contained Timeline session for Rust."""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from domain.timeline import CausalLink, CausalRelation, EventKind, JsonDocument
from domain.timeline.archive import SessionArchive, validate_archive
from domain.timeline.models import require_id
from domain.timeline.time import message_timestamp
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from migrations.legacy_world import decode, require
from services.conversation_timeline import ConversationTimeline, semantic_message
from services.timeline_runtime import SessionTimelineRuntime


def _message(row: dict) -> dict:
    owner = require_id(row["character_id"], "character_id")
    role = row["role"]
    require(role in ("assistant", "user", "system", "event"), "unsupported_role")
    stamp = message_timestamp(row["timestamp"])
    require(stamp is not None, "invalid_timestamp")
    meta = decode(row["meta_data"]) if row.get("meta_data") else {}
    require(isinstance(meta, dict), "invalid_metadata")
    for key in ("message_id", "speaker", "sender", "target", "event_type", "participants", "structured_data"):
        value = row.get(key)
        if value in (None, ""):
            continue
        if key in ("participants", "structured_data"):
            value = decode(value)
            require(isinstance(value, list if key == "participants" else dict), "invalid_metadata")
        require(key not in meta or meta[key] == value, "conflicting_metadata")
        meta[key] = value
    actor = meta.pop("speaker", None) or meta.get("sender") or (owner if role == "assistant" else "Player")
    require(meta.pop("sender", None) in (None, "", actor), "conflicting_sender")
    mid = meta.pop("message_id", None)
    if mid in (None, ""):
        mid = f"history:{owner}:{row['id']}"
    content = row["content"]
    require(isinstance(content, str), "invalid_content")
    require(not meta.pop("multimodal_parts", None), "unsupported_legacy_attachment")
    if meta.pop("is_multimodal_list", False):
        content = [{"type": "text", "text": content}] if content else []
    require(semantic_message(meta) == meta and "content" not in meta, "unsupported_metadata")
    return dict(meta, message_id=require_id(mid, "message_id"), speaker=require_id(actor, "speaker"),
                role=role, time=stamp, content=content)


def _legacy_archive(db: sqlite3.Connection) -> SessionArchive:
    # Keep one private staging database alive across the writer's short transactions.
    uri = f"file:{uuid4().hex}?mode=memory&cache=shared"

    def connect():
        return sqlite3.connect(uri, uri=True)

    with closing(connect()):
        return _import_views(db, SQLiteTimelineRepository(connection_factory=connect))


def _import_views(db: sqlite3.Connection, repository: SQLiteTimelineRepository) -> SessionArchive:
    columns = {row[1] for row in db.execute("PRAGMA table_info(history)")}
    require({"id", "character_id", "role", "content", "timestamp"} <= columns, "unknown_history_schema")
    db.row_factory = sqlite3.Row
    views = defaultdict(list)
    records = []
    fields = columns & {"id", "character_id", "role", "content", "timestamp", "is_deleted",
                        "meta_data", "message_id", "speaker", "sender", "target", "event_type",
                        "participants", "structured_data"}
    for source in db.execute("SELECT " + ",".join(sorted(fields)) + " FROM history ORDER BY id"):
        row = dict(source)
        require(row.get("is_deleted", 0) in (0, 1), "invalid_deletion_flag")
        if row.get("is_deleted"):
            continue
        owner, message = row["character_id"], _message(row)
        views[owner].append(message)
        records.append((message["time"], row["id"], owner, message))

    records.sort(key=lambda record: record[:2])
    identity = sha256(JsonDocument({"records": records}).canonical.encode("utf-8")).hexdigest()
    branch = repository.create_session("legacy-" + identity, "history-" + identity)
    repository.select("desktop", branch.branch_id, expected=None)
    runtime = SessionTimelineRuntime(repository, repository)
    writer = ConversationTimeline(runtime)
    timeline = runtime.timeline
    originals = {}
    for stamp, _, owner, message in records:
        mid = message["message_id"]
        if mid not in originals:
            writer.import_history(owner, (message,))
            originals[mid] = timeline.event_id("message:" + mid)
        else:
            timeline.publish(EventKind.EVENT_OBSERVED, observers=[owner],
                             links=(CausalLink(CausalRelation.OBSERVES, originals[mid]),),
                             key=f"legacy-observer:{originals[mid]}:{owner}", occurred_at=stamp)

    archive = repository.export_session(timeline.branch.session_id)
    require(len(archive.events) == len(records), "history_count_mismatch")
    require({owner for event in archive.events for owner in event.observers} == set(views),
            "unexpected_observer")
    times = {event.event_id: event.occurred_at for event in archive.events}
    for owner, expected in views.items():
        actual = timeline.messages(owner)
        require(len(expected) == len(actual), "visibility_mismatch")
        for before, after in zip(expected, actual):
            require(before["time"] == times[after["timeline_event_id"]]
                    and before["role"] == after["role"] and before["speaker"] == after["speaker"]
                    and semantic_message(before) == semantic_message(after), "history_mismatch")
    return archive


def _desktop_selection(db: sqlite3.Connection, tables: set[str]) -> str:
    require({"timeline_workspace", "timeline_sessions", "timeline_branches"} <= tables,
            "missing_branch_selection")
    if "timeline_pending_restores" in tables:
        require(not db.execute("SELECT 1 FROM timeline_pending_restores WHERE workspace='desktop'").fetchone(),
                "pending_desktop_restore")
    if "timeline_unity_operations" in tables:
        require(not db.execute("SELECT 1 FROM timeline_unity_operations "
                               "WHERE workspace='desktop' AND pending=1").fetchone(),
                "pending_unity_transition")
    choices = db.execute("SELECT branch_id, generation FROM timeline_workspace WHERE workspace='desktop'").fetchall()
    require(len(choices) == 1, "ambiguous_desktop_selection")
    branch_id, generation = choices[0]
    require(type(generation) is int and generation > 0, "invalid_desktop_selection")
    return require_id(branch_id, "branch_id")


def _snapshot_archive(path: Path, *, multiple: bool) -> tuple[SessionArchive, str | None, list[str]]:
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                and not db.execute("PRAGMA foreign_key_check").fetchone(), "database_integrity")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not any(name.startswith("timeline_") for name in tables):
            require("history" in tables, "unknown_world_schema")
            return _legacy_archive(db), None, []

        require({"timeline_schema", "timeline_sessions", "timeline_events", "timeline_branches",
                 "timeline_operations", "timeline_links", "timeline_observers"} <= tables,
                "incomplete_timeline")
        sessions = [row[0] for row in db.execute("SELECT session_id FROM timeline_sessions ORDER BY session_id")]
        if not sessions and not db.execute("SELECT 1 FROM timeline_events LIMIT 1").fetchone() and "history" in tables:
            return _legacy_archive(db), None, []
        require(sessions and (multiple or len(sessions) == 1), "expected_one_session")
        active = sessions[0]
        selected = None
        if multiple:
            branches = db.execute("SELECT branch_id, session_id FROM timeline_branches").fetchall()
            if len(sessions) > 1 or len(branches) > 1 or "timeline_workspace" in tables:
                selected = _desktop_selection(db, tables)
                matches = [session for branch, session in branches if branch == selected]
                require(len(matches) == 1 and matches[0] in sessions, "invalid_desktop_selection")
                active = matches[0]
        if "history" in tables and db.execute("SELECT 1 FROM history LIMIT 1").fetchone():
            require("timeline_migrations" in tables and db.execute(
                "SELECT 1 FROM timeline_migrations WHERE name='character-histories-v1'"
            ).fetchone(), "unfinished_history_import")
    archive = SQLiteTimelineRepository(path).export_session(active)
    if len(archive.branches) == 1:
        selected = None
    return archive, selected, [session for session in sessions if session != active]


@contextmanager
def _snapshot(source_db: Path):
    with TemporaryDirectory() as directory:
        snapshot = Path(directory) / "world.db"
        with closing(sqlite3.connect(source_db.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(snapshot)) as backup:
                source.backup(backup)
        yield snapshot


def _write_archive(archive: SessionArchive, destination: Path) -> None:
    validate_archive(archive)
    data = archive.to_document().canonical.encode("utf-8")
    output = destination.open("xb")
    try:
        with output:
            output.write(data)
    except OSError:
        destination.unlink(missing_ok=True)
        raise


def export_history(source_db: Path, destination: Path) -> None:
    """Export a single session only. Never discard other sessions."""
    with _snapshot(source_db) as snapshot:
        archive, _, _ = _snapshot_archive(snapshot, multiple=False)
        _write_archive(archive, destination)


def export_sessions(source_db: Path, directory: Path) -> tuple[Path, str | None, list[Path]]:
    """Export the desktop session first and preserve every other session separately."""
    with _snapshot(source_db) as snapshot, ExitStack() as cleanup:
        active, branch, others = _snapshot_archive(snapshot, multiple=True)
        directory.mkdir(parents=True, exist_ok=True)
        primary = directory / "archive.json"
        _write_archive(active, primary)
        cleanup.callback(primary.unlink, missing_ok=True)
        additional = []
        if others:
            repository = SQLiteTimelineRepository(snapshot)
            for index, session in enumerate(others, 1):
                path = directory / f"session-{index:04d}.json"
                _write_archive(repository.export_session(session), path)
                cleanup.callback(path.unlink, missing_ok=True)
                additional.append(path)
        cleanup.pop_all()
        return primary, branch, additional


def selected_branch(source_db: Path, archive: dict) -> str | None:
    """Resolve the desktop selection from the same offline backup used for export."""
    branches = archive.get("branches")
    require(isinstance(branches, list) and branches, "missing_archive_branches")
    session = require_id(archive.get("session_id"), "session_id")
    root = require_id(archive.get("root_branch_id"), "root_branch_id")
    by_id = {}
    for branch in branches:
        require(isinstance(branch, dict) and branch.get("session_id") == session, "branch_session_mismatch")
        identity = require_id(branch.get("branch_id"), "branch_id")
        require(identity not in by_id, "duplicate_archive_branch")
        by_id[identity] = branch
    require(root in by_id, "missing_archive_root")
    if len(branches) == 1:
        return None

    uri = source_db.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        branch_id = _desktop_selection(db, tables)
        sessions = db.execute("SELECT session_id, root_branch_id FROM timeline_sessions").fetchall()
        require(sessions == [(session, root)], "archive_session_mismatch")
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT branch_id, session_id, parent_branch_id, fork_sequence, head_sequence, "
                          "checkpoint_id FROM timeline_branches").fetchall()
        require(len(rows) == len(by_id) and all(by_id.get(row["branch_id"]) == dict(row) for row in rows),
                "archive_branch_mismatch")
        require(branch_id in by_id, "invalid_desktop_selection")
        return branch_id
