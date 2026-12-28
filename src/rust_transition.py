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


def _run_import(args, data: Path, sessions: int, events: int, progress: Callable[[str], None]) -> bytes:
    started = time.monotonic()
    last_active = started
    progress(f"History 0 {sessions} {events}")
    with subprocess.Popen(args, cwd=Path(args[0]).parent, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            activity = _import_activity(process, data)
            while True:
                try:
                    output, _ = process.communicate(timeout=_HISTORY_POLL_SECONDS)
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
            raise RuntimeError(f"Rust history import failed (exit {process.returncode})")
        return output


def _import_world(snapshot: Path | None, engine: Path, data: Path, progress: Callable[[str], None]) -> None:
    from datetime import datetime
    from rust_history import export_sessions

    args = [str(engine), "import-python-history", "--data-dir", str(data)]
    count = 0
    sessions = 0
    if snapshot:
        archive, branch, others = export_sessions(snapshot, snapshot.with_name("sessions"))
        count = sum(len(json.loads(path.read_bytes())["events"]) for path in [archive, *others])
        if count or branch or others:
            sessions = 1 + len(others)
            args.extend(["--archive", str(archive)])
            if branch:
                args.extend(["--branch", branch])
            for extra in others:
                args.extend(["--extra-archive", str(extra)])
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            knowledge = {"memories", "variables"} & tables
            if knowledge:
                if len(knowledge) != 2:
                    raise ValueError("Incomplete knowledge database")
                offset = datetime.now().astimezone().strftime("%z")
                args.extend(["--knowledge", str(snapshot), "--offset", offset[:3] + ":" + offset[3:]])
        if sessions or knowledge:
            args.append("--canonical-owners")

    output = _run_import(args, data, sessions, count, progress)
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
    (data / "migration-report.json").write_bytes(output)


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
    for name in ("settings.json", "api_presets.json", "api_templates.json", "distribution.json"):
        path = root / "Settings" / name
        if os.path.lexists(path):
            _check_path(path)
            result[name] = _sha(path)
    return result


def install(root: Path, progress: Callable[[str], None]) -> str:
    from rust_settings import stage_settings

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
        stage_settings(root, engine, data)
        data.mkdir(exist_ok=True)
        shutil.copytree(stage / "Rust/Prompts", data / "Prompts")
        with _snapshot(root, work) as snapshot:
            progress("History …")
            _import_world(snapshot, engine, data, progress)
        if settings_before != _settings_fingerprint(root):
            raise RuntimeError("Settings changed during transfer")
        for directory in (data, saves):
            (directory / "migration-id").write_text(operation, encoding="ascii")
        _journal(stage, operation, release, fresh=snapshot is None or not (root / "Settings/settings.json").exists())
        if not available(root):
            raise ValueError("Installation changed during transfer")
        stage.rename(root / "TestTransition")
    return operation
