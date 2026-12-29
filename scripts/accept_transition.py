"""Windows-only offline acceptance of a trusted old Python and the staged release."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from hashlib import file_digest
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from unittest.mock import patch
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def python_extractors(stack):
    from utils import archive_utils
    for name in ("find_7z_executable", "find_winrar_executable"):
        stack.enter_context(patch.object(archive_utils, name, return_value=None))
    stack.enter_context(patch.object(archive_utils, "_extract_zip_with_expand_archive", return_value=False))


def upgrade_worker(archive, root):
    import updater
    require(".pyz" in updater.__file__, "Expected the previous packaged updater")
    (root / "Histories").mkdir(exist_ok=True)
    (root / "Histories/world.db").write_bytes(b"fixture")
    (root / "Settings/settings.json").write_bytes(b'{"UPDATE_CONTOUR":"test"}')
    before = sha(root / "NeuroMita.pyz")
    with ExitStack() as stack:
        python_extractors(stack)
        deferred = updater._install_full_archive(
            archive, root, None, print, staging=root.parent / "stage", archive_sha256=sha(archive))
    require(before == sha(root / "NeuroMita.pyz"), "Old zipapp replaced while active")
    with ZipFile(archive) as source:
        require(Path(deferred["NeuroMita.pyz"]).read_bytes() == source.read("NeuroMita.pyz"),
                "Wrong pending zipapp")


def activate(archive, root, env):
    with ZipFile(archive) as source:
        for name in ("Launcher.exe", "run.bat", "run.py", "Settings/distribution.json"):
            require((root / name).read_bytes() == source.read(name), f"Update missed {name}")
        # The real native launcher activates the zipapp before invoking run.bat.
        (root / "run.bat").write_bytes(b"@echo off\r\necho OK>activation.txt\r\nexit /b 0\r\n")
        subprocess.run([str(root / "Launcher.exe")], cwd=root, env=env, timeout=30, check=True,
                       stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        # Launcher exits immediately after delegating to a separate process.
        signal = root / "activation.txt"
        deadline = time.monotonic() + 30
        while not signal.is_file() or not signal.stat().st_size:
            require(time.monotonic() < deadline, "Missing activation signal")
            time.sleep(0.1)
        require((root / "NeuroMita.pyz").read_bytes() == source.read("NeuroMita.pyz"), "Activation failed")
    require((root / "Histories/world.db").read_bytes() == b"fixture", "History changed")
    require((root / "Settings/settings.json").read_bytes() == b'{"UPDATE_CONTOUR":"test"}',
            "Preferences changed")


def install_worker(archive, root):
    import requests
    import rust_transition as transition

    require(".pyz" in transition.__file__ and transition.available(root), "Transition unavailable")
    password = sys.stdin.buffer.read().decode("utf-8")
    settings = ModuleType("managers.settings_manager")
    settings.SettingsManager = type("Settings", (), {
        "get": staticmethod(lambda key, default: password if key == "TESTER_CODE" else default)
    })

    @contextmanager
    def download(url, **kwargs):
        urls = {transition._RELEASE[k]["url"] for k in ("Unity", "Rust")}
        require(url in urls and kwargs.get("stream"), "Unexpected download")
        response = requests.Response()
        response.status_code = 200
        response.url = url
        with (archive.parent / url.split("/")[-1]).open("rb") as stream:
            response.raw = stream
            yield response

    with ExitStack() as stack:
        python_extractors(stack)
        stack.enter_context(patch.dict(sys.modules, {"managers.settings_manager": settings}))
        stack.enter_context(patch.object(requests, "get", download))
        messages = []
        operation = transition.install(root, messages.append)
        require("History 0 0 0" in messages and messages[-1] == "History check",
                "Packaged importer did not report progress")
    package = root / "TestTransition"
    require(not transition.available(root), "Duplicate transition available")
    report = json.loads((package / "UserData/migration-report.json").read_bytes())
    require(report["events"] == 0 and report["profile_ready"] and report["sqlite_replay_verified"],
            "Empty profile failed")
    spec = importlib.util.spec_from_file_location("bootstrap", root / "run.py")
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    with ExitStack() as lifetime:
        selected, command = launcher._select_test_command(lifetime, operation)
        require(selected == operation and Path(command[0]) == package / "Rust/neuromita.exe"
                and Path(command[command.index("--unity-dir") + 1]) == package / "Unity",
                "Wrong launch pair")
    require(operation in (package / "Restore-Python.cmd").read_text(), "Missing recovery operation")
    with patch.object(launcher, "_ask_restore_python", return_value=True), ExitStack() as lifetime:
        try:
            launcher._select_test_command(lifetime, restore=operation)
        except SystemExit as exc:
            require(exc.code == 0, "Restore failed")
        else:
            raise ValueError("Restore did not complete")
    with ExitStack() as lifetime:
        require(launcher._select_test_command(lifetime) is None, "Python not selected after restore")


def accept(folder, previous, previous_sha256):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import transition_release as delivery
    require(os.name == "nt", "Windows required")
    require(sha(previous) == previous_sha256.lower(), "Previous Python digest mismatch")
    password = os.environ.pop("NEUROMITA_ARCHIVE_PASSWORD")
    require(password and len(password.splitlines()) == 1, "Invalid archive password")
    delivery.local(folder)
    if "revision" in delivery.config():
        from accept_python_revision import accept as accept_revision
        accept_revision(folder, previous, previous_sha256, online=False)
    archive = folder / delivery.asset("Python")
    with tempfile.TemporaryDirectory(dir=folder, prefix="Переход #") as tmp:
        base = Path(tmp)
        env = dict(os.environ, LOCALAPPDATA=str(base / "local"), APPDATA=str(base / "roaming"))
        for mode, source in (("upgrade", previous), ("install", archive)):
            root = base / mode
            with ZipFile(source) as zipped:
                zipped.extractall(root)
            env["NEUROMITA_HISTORIES_DIR"] = str(root / "Histories")
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                            "--worker", mode, str(archive)], cwd=root, env=env, check=True,
                           input=(password if mode == "install" else "").encode("utf-8"), timeout=900)
            if mode == "upgrade":
                activate(archive, root, env)
                subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                "--worker", "availability", str(archive)], cwd=root, env=env, check=True)
            print("Passed:", mode, flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        sys.path.insert(0, str(Path.cwd() / "NeuroMita.pyz"))
        if sys.argv[2] == "availability":
            import rust_transition
            require(rust_transition.available(Path.cwd()), "Upgrade did not enable transition")
        else:
            worker = {"upgrade": upgrade_worker, "install": install_worker}[sys.argv[2]]
            worker(Path(sys.argv[3]), Path.cwd())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--folder", required=True, type=Path)
        parser.add_argument("--previous", required=True, type=Path)
        parser.add_argument("--previous-sha256", required=True)
        args = parser.parse_args()
        accept(args.folder.resolve(), args.previous.resolve(), args.previous_sha256)
