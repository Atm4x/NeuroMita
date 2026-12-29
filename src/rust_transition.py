"""Transactional installation of a pinned Rust + Unity pair for the test channel."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

# Set in the packaged Python application only, together with the launcher pin.
_RELEASE = None


def _check_path(path: Path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unexpected transition path: {path.name}")
    return info


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package_digest(folder: Path) -> str:
    entries = {}
    pending = [folder / "Rust", folder / "Unity"]
    while pending:
        parent = pending.pop()
        _check_path(parent, True)
        for item in parent.iterdir():
            if item.is_dir():
                pending.append(item)
            else:
                info = _check_path(item)
                if info.st_nlink != 1:
                    raise ValueError("Unexpected hard link")
                entries[item.relative_to(folder).as_posix()] = info.st_size, _sha(item)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def available(root: Path) -> bool:
    if not _RELEASE or os.path.lexists(root / "TestTransition"):
        return False
    try:
        settings = root / "Settings"
        _check_path(settings, True)
        marker = json.loads((settings / "distribution.json").read_bytes())
        prefs = settings / "settings.json"
        return (marker.get("schema") == 1 and marker.get("source_repo") == "Atm4x/NeuroMita"
                and marker.get("contour") == "test"
                and (not prefs.exists() or json.loads(prefs.read_bytes()).get("UPDATE_CONTOUR") == "test"))
    except (ValueError, OSError, AttributeError):
        return False


def _download(asset: dict, path: Path, progress: Callable[[str], None]) -> None:
    import requests

    url = asset["url"]
    if urlsplit(url).scheme != "https":
        raise ValueError("Expected HTTPS release asset")
    digest = hashlib.sha256()
    size = 0
    percent = -1
    with requests.get(url, stream=True, timeout=(15, 90)) as response:
        response.raise_for_status()
        if urlsplit(response.url).scheme != "https":
            raise ValueError("Insecure download redirect")
        with path.open("xb") as stream:
            for chunk in response.iter_content(1024 * 1024):
                size += len(chunk)
                if size > asset["size"]:
                    raise ValueError("Unexpected download size")
                digest.update(chunk)
                stream.write(chunk)
                current = size * 100 // asset["size"]
                if current != percent:
                    percent = current
                    progress(f"{path.stem} {percent}%")
    if size != asset["size"] or digest.hexdigest() != asset["sha256"]:
        raise ValueError("Download verification failed")


def _unpack(release, work, stage, progress):
    from managers.settings_manager import SettingsManager
    from utils.archive_utils import extract_archive

    for name in ("Rust", "Unity"):
        archive = work / (name + ".zip")
        _download(release[name], archive, progress)
        progress(f"{name} …")
        password = SettingsManager.get("TESTER_CODE", "") if name == "Unity" else None
        extract_archive(archive, stage / name, password)
        archive.unlink()
    if package_digest(stage) != release["package_sha256"]:
        raise ValueError("Installed package verification failed")


@contextmanager
def _snapshot(root, work):
    override = os.environ.get("NEUROMITA_HISTORIES_DIR")
    histories = root / "Histories"
    if override and Path(override).resolve() != histories.resolve():
        raise ValueError("External history directory requires manual review")
    if os.path.lexists(histories):
        _check_path(histories, True)
    source = histories / "world.db"
    if not os.path.lexists(source):
        yield None
        if os.path.lexists(source):
            raise RuntimeError("History created during transfer")
        return
    original = _check_path(source)
    destination = work / "world.db"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        version = db.execute("PRAGMA data_version").fetchone()
        with closing(sqlite3.connect(destination)) as copy:
            db.backup(copy)
            if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Corrupt Python history")
        yield destination
        if (version != db.execute("PRAGMA data_version").fetchone()
                or not os.path.samestat(original, source.stat())):
            raise RuntimeError("History changed during transfer")


_HISTORY_POLL_SECONDS = 5
_HISTORY_IDLE_SECONDS = 600


def _import_activity(process, data: Path):
    # Rust may spend minutes replaying history without writing to SQLite.
    cpu = None
    if os.name == "nt":
        import ctypes
        times = (ctypes.c_ulonglong * 4)()
        # Borrow the child handle owned by Popen, never reopen a potentially reused PID.
        handle = ctypes.c_void_p(int(process._handle))
        pointers = [ctypes.byref(times, i * ctypes.sizeof(ctypes.c_ulonglong)) for i in range(4)]
        if ctypes.windll.kernel32.GetProcessTimes(handle, *pointers):
            cpu = times[2] + times[3]
    files = []
    for path in data.glob("timeline.sqlite3*"):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        files.append((path.name, info.st_size, info.st_mtime_ns))
    return cpu, sorted(files)


class HistoryImportError(RuntimeError):
    def __init__(self, status, stderr, sessions, events):
        # Only allowlisted categories and counters may reach logs or the UI.
        reason = (stderr or b"").lower()
        rules = (
            (b"invalid character variable value or name", "VARIABLE"),
            (b"invalid json variable", "VARIABLE"),
            (b"duplicate memory content", "MEMORY-DUPLICATE"),
            (b"duplicate rag-only memory content", "MEMORY-DUPLICATE"),
            (b"missing python observer binding", "OBSERVER"),
            (b"archive byte limit", "ARCHIVE-BYTES"),
            (b"archive collection limit", "LIMIT"),
            (b"invalid native memory", "MEMORY"),
            (b"memory operation", "MEMORY"),
            (b"database or disk is full", "DISK"),
            (b"database disk image is malformed", "DATABASE"),
            (b"database is locked", "LOCKED"),
            (b"attachment", "ATTACHMENT"),
        )
        self.category = next((name for token, name in rules if token in reason), "UNKNOWN")
        super().__init__(f"NM-HISTORY-{self.category} (exit {status}, sessions={sessions}, events={events})")


def _run_import(args, data: Path, sessions: int, events: int, progress: Callable[[str], None]) -> bytes:
    started = time.monotonic()
    last_active = started
    progress(f"History 0 {sessions} {events}")
    with subprocess.Popen(args, cwd=Path(args[0]).parent, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            activity = _import_activity(process, data)
            while True:
                try:
                    output, stderr = process.communicate(timeout=_HISTORY_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    current = _import_activity(process, data)
                    if current != activity:
                        last_active, activity = now, current
                    elif now - last_active >= _HISTORY_IDLE_SECONDS and process.poll() is None:
                        raise TimeoutError("Rust history import stopped responding")
                    progress(f"History {int(now - started)} {sessions} {events}")
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.communicate()
            raise
        if process.returncode:
            raise HistoryImportError(process.returncode, stderr, sessions, events)
        return output


# Match the pinned Core's JSON byte budget and per-owner memory uniqueness.
_VARIABLE_JSON_BYTES = 4096
_ARCHIVE_NAME = "python-knowledge-archive.sqlite3"


_CORE_VARIABLES = {"CHARACTER_ID", "CURRENT_INPUT", "ACCEPTED_REPLIES", "attitude", "boredom", "stress"}


def _variable_conflicts(db):
    import re
    from collections import Counter

    used = Counter()
    # Reserve native slots for user variables before volatile game snapshots.
    for owner, key, raw in db.execute(
            "SELECT character_id,key,value FROM variables ORDER BY character_id,substr(key,1,5)='GAME_',key"):
        if owner == "_system" or key in _CORE_VARIABLES:
            continue
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,79}", key):
            yield owner, key, "name"
            continue
        try:
            value = json.loads(raw)
            size = len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
        except (ValueError, RecursionError, TypeError):
            yield owner, key, "json"
            continue
        if size > _VARIABLE_JSON_BYTES:
            yield owner, key, "size"
        elif used[owner] >= 64:
            yield owner, key, "capacity"
        else:
            used[owner] += 1


def _legacy_conflicts(db):
    from collections import defaultdict

    snapshots = list(_variable_conflicts(db))
    columns = {row[1] for row in db.execute("PRAGMA table_info(memories)")}
    forgotten = "is_forgotten" if "is_forgotten" in columns else "0"
    groups = defaultdict(list)
    ranks = {"low": 0, "normal": 1, "high": 2, "critical": 3}
    rejected = []
    entities = "entities" if "entities" in columns else "NULL"
    for owner, row_id, text, kind, priority, hidden, deleted, names in db.execute(
            f"SELECT character_id,id,content,lower(type),lower(priority),{forgotten},is_deleted,{entities} "
            "FROM memories"):
        if hidden not in (0, 1) or deleted not in (0, 1) or priority not in ranks:
            rejected.append((row_id, "metadata"))
            continue
        if not isinstance(text, str) or not text.strip():
            rejected.append((row_id, "content"))
            continue
        if names is not None:
            try:
                items = json.loads(names)
                if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                    raise ValueError
            except (TypeError, ValueError, RecursionError):
                rejected.append((row_id, "entities"))
                continue
        if kind not in ("fact", "seed_lore"):
            if not kind or not kind.startswith("island:"):
                rejected.append((row_id, "type"))
            continue
        if deleted:
            continue
        key = owner, kind, " ".join(text.split()).lower()
        groups[key].append((not hidden, ranks[priority], row_id))

    aliases = []
    for group in groups.values():
        if len(group) > 1:
            # Prefer a visible record, then higher priority and the most recent row.
            retained = max(group)[2]
            aliases.extend((row_id, retained) for _, _, row_id in group if row_id != retained)
    return snapshots, aliases, rejected


def _memory_ids(db, aliases, rejected):
    excluded = {row for row, _ in aliases + rejected}
    seen = set()
    next_id = db.execute("SELECT coalesce(max(eternal_id),0) FROM memories").fetchone()[0]
    for row, owner, identity in db.execute(
            "SELECT id,character_id,eternal_id FROM memories ORDER BY is_deleted,id DESC"):
        if row in excluded:
            continue
        if (owner, identity) in seen:
            next_id += 1
            yield row, owner, identity, next_id
        seen.add((owner, identity))


def _knowledge_source(snapshot: Path, db, data: Path):
    snapshots, aliases, rejected = _legacy_conflicts(db)
    remapped = list(_memory_ids(db, aliases, rejected))
    if not snapshots and not aliases and not remapped and not rejected:
        return snapshot, None

    # Only project the two tables. Never run triggers or change the source or its snapshot.
    projected = snapshot.with_name("knowledge.sqlite3")
    archive = data / _ARCHIVE_NAME
    for target in (projected, archive):
        target.touch(exist_ok=False)
    with closing(sqlite3.connect(projected, uri=True)) as output, output:
        output.execute("PRAGMA trusted_schema=OFF")
        output.execute("ATTACH DATABASE ? AS original", (snapshot.as_uri() + "?mode=ro",))
        output.execute("ATTACH DATABASE ? AS legacy", (str(archive),))
        output.execute("BEGIN")
        output.execute("CREATE TABLE legacy.memory_aliases(id INTEGER PRIMARY KEY, retained_id INTEGER NOT NULL)")
        output.executemany("INSERT INTO legacy.memory_aliases VALUES(?,?)", aliases)
        output.execute("CREATE TABLE legacy.memory_rejections(id INTEGER PRIMARY KEY, reason TEXT NOT NULL)")
        output.executemany("INSERT INTO legacy.memory_rejections VALUES(?,?)", rejected)
        output.execute("CREATE TABLE legacy.variable_reasons(character_id,key,reason,PRIMARY KEY(character_id,key))")
        output.executemany("INSERT INTO legacy.variable_reasons VALUES(?,?,?)", snapshots)
        for table, condition in (
                ("variables", "(character_id,key) IN (SELECT character_id,key FROM legacy.variable_reasons)"),
                ("memories", "id IN (SELECT id FROM legacy.memory_aliases UNION SELECT id FROM legacy.memory_rejections)")):
            output.execute(f"CREATE TABLE legacy.{table} AS SELECT * FROM original.{table} WHERE {condition}")
            output.execute(f"CREATE TABLE main.{table} AS SELECT * FROM original.{table} WHERE NOT ({condition})")
            total, kept, saved = (output.execute(f"SELECT count(*) FROM {schema}.{table}").fetchone()[0]
                                  for schema in ("original", "main", "legacy"))
            if kept + saved != total or saved != (len(aliases) + len(rejected) if table == "memories" else len(snapshots)):
                raise ValueError("Incomplete Python knowledge projection")
        output.execute("CREATE TABLE legacy.memory_ids(id INTEGER PRIMARY KEY,character_id,original_id,imported_id)")
        output.executemany("INSERT INTO legacy.memory_ids VALUES(?,?,?,?)", remapped)
        output.execute("UPDATE main.memories SET eternal_id=(SELECT imported_id FROM legacy.memory_ids "
                       "WHERE id=memories.id) WHERE id IN (SELECT id FROM legacy.memory_ids)")
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True)) as saved_db:
        if saved_db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Inconsistent Python knowledge archive")
    return projected, {"file": archive.name, "duplicate_memories": len(aliases),
                       "archived_memories": len(rejected), "archived_variables": len(snapshots), "remapped_memories": len(remapped),
                       "oversized_game_snapshots": sum(key == "GAME_ACTUAL_INFO" and reason == "size"
                                                       for _, key, reason in snapshots)}


def _import_attempt(args, data, sessions, count, progress, paths, media):
    from rust_media import prepare_session

    if not paths:
        return _run_import(args, data, sessions, count, progress)

    # A rejected replay may already have populated SQLite. Each attempt starts
    # with just the private staged profile. Never reuse a partially imported DB.
    while True:
        with tempfile.TemporaryDirectory(dir=data.parent) as temp:
            scratch = Path(temp)
            attempt = scratch / "UserData"
            shutil.copytree(data, attempt)
            command = list(args)
            command[command.index("--data-dir") + 1] = str(attempt)
            try:
                result = _run_import(command, attempt, sessions, count, progress)
            except HistoryImportError as error:
                if error.category != "ARCHIVE-BYTES":
                    raise
                for path in sorted(paths, key=lambda p: p.stat().st_size, reverse=True):
                    _, _, moved = prepare_session(path, data, reduce=True)
                    if moved:
                        media["archived_images"] += moved
                        progress("History retry")
                        break
                else:
                    raise
            else:
                data.rename(scratch / "initial")
                attempt.rename(data)
                return result


def _import_world(snapshot: Path | None, engine: Path, data: Path, progress: Callable[[str], None]) -> None:
    from datetime import datetime
    from rust_history import export_sessions
    from rust_media import prepare_session

    args = [str(engine), "import-python-history", "--data-dir", str(data)]
    legacy = None
    count = 0
    sessions = 0
    paths = []
    media = {"external_images": 0, "archived_images": 0}
    if snapshot:
        archive, branch, others = export_sessions(snapshot, snapshot.with_name("sessions"))
        paths = [archive, *others]
        for path in paths:
            events, external, _ = prepare_session(path, data)
            count += events
            media["external_images"] += external
        if count or branch or others:
            sessions = 1 + len(others)
            args.extend(["--archive", str(archive)])
            if branch:
                args.extend(["--branch", branch])
            for extra in others:
                args.extend(["--extra-archive", str(extra)])
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            knowledge = {"memories", "variables"} & tables
            if knowledge:
                if len(knowledge) != 2:
                    raise ValueError("Incomplete knowledge database")
                source, legacy = _knowledge_source(snapshot, db, data)
                offset = datetime.now().astimezone().strftime("%z")
                args.extend(["--knowledge", str(source), "--offset", offset[:3] + ":" + offset[3:]])
        if sessions or knowledge:
            args.append("--canonical-owners")

    output = _import_attempt(args, data, sessions, count, progress, paths, media)
    progress("History check")
    report = json.loads(output)
    if (report.get("profile_ready") is not True or report["events"] != count
            or not report["sqlite_replay_verified"] or (sessions and report["sessions"] != sessions)):
        raise ValueError("Incomplete history transfer")
    timeline = data / "timeline.sqlite3"
    _check_path(timeline)
    with closing(sqlite3.connect(timeline.as_uri() + "?mode=ro", uri=True)) as db:
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("Inconsistent Rust timeline")
    if legacy:
        report["python_archive"] = legacy
    if any(media.values()):
        report["python_media"] = media
    (data / "migration-report.json").write_bytes(json.dumps(report).encode())


def _journal(stage, operation, release, fresh):
    binding = {"schema": 1, "scope": "profile", "identity": {
        "world": {"mode": "profile"}, "fresh": fresh, "package_sha256": release["package_sha256"],
        "engine_sha256": _sha(stage / "Rust/neuromita.exe"),
        "unity_sha256": _sha(stage / "Unity/NeuroMita.exe"),
    }}
    with closing(sqlite3.connect(stage / "selection.sqlite3")) as db, db:
        db.execute("CREATE TABLE selection(slot INTEGER PRIMARY KEY, binding TEXT NOT NULL, "
                   "operation TEXT NOT NULL, phase TEXT NOT NULL)")
        db.execute("INSERT INTO selection VALUES(1, ?, ?, 'trial')", (json.dumps(binding), operation))
    (stage / "Restore-Python.cmd").write_bytes(
        f'@echo off\r\n"%~dp0..\\Launcher.exe" --restore-python {operation}\r\n'.encode("ascii"))


def _settings_fingerprint(root: Path):
    result = {}
    for name in ("settings.json", "api_presets.json", "api_templates.json", "distribution.json", "presets.json"):
        path = root / "Settings" / name
        if os.path.lexists(path):
            _check_path(path)
            result[name] = _sha(path)
    schemas = root / "Settings/APIModelSchemas"
    if os.path.lexists(schemas):
        _check_path(schemas, True)
        for path in schemas.iterdir():
            _check_path(path)
            result[f"APIModelSchemas/{path.name}"] = _sha(path)
    return result


def install(root: Path, progress: Callable[[str], None]) -> str:
    from rust_settings import stage_compatible_settings

    root = root.resolve()
    if not available(root):
        raise ValueError("Test transition unavailable")
    release = _RELEASE
    operation = uuid.uuid4().hex
    source = root / "Histories/world.db"
    reserve = source.stat().st_size * 4 if source.exists() else 0
    if shutil.disk_usage(root).free < release["disk_bytes"] + reserve:
        raise OSError("Insufficient disk space")
    with tempfile.TemporaryDirectory(prefix=".transition-", dir=root) as temp:
        work = Path(temp)
        stage = work / "package"
        stage.mkdir()
        _unpack(release, work, stage, progress)
        engine = stage / "Rust/neuromita.exe"
        data = stage / "UserData"
        saves = stage / "UnitySaves"
        saves.mkdir()
        (saves / "user_profile.json").write_bytes(b"{}")
        progress("Settings …")
        settings_before = _settings_fingerprint(root)
        notices = stage_compatible_settings(root, engine, data)
        data.mkdir(exist_ok=True)
        shutil.copytree(stage / "Rust/Prompts", data / "Prompts")
        with _snapshot(root, work) as snapshot:
            progress("History …")
            _import_world(snapshot, engine, data, progress)
        if notices:
            report_path = data / "migration-report.json"
            report = json.loads(report_path.read_bytes())
            report["python_settings"] = notices
            report_path.write_bytes(json.dumps(report).encode())
        if settings_before != _settings_fingerprint(root):
            raise RuntimeError("Settings changed during transfer")
        for directory in (data, saves):
            (directory / "migration-id").write_text(operation, encoding="ascii")
        _journal(stage, operation, release, fresh=snapshot is None or not (root / "Settings/settings.json").exists())
        if not available(root):
            raise ValueError("Installation changed during transfer")
        stage.rename(root / "TestTransition")
    return operation
