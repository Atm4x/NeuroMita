"""Exercise an existing release's home controller and native restart with offline or public assets."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from accept_transition import activate, require, sha


def worker(mode, archive, tag, build, previous):
    root = Path.cwd()
    sys.path.insert(0, str(root / "NeuroMita.pyz"))
    import updater
    import rust_transition
    from _version import __version__
    from controllers.gui.home_page_controller import HomePageController
    from managers.settings_manager import SettingsManager
    from PyQt6.QtWidgets import QApplication
    from services.release_catalog import build_release_manifest

    require(".pyz" in updater.__file__ and ".pyz" in rust_transition.__file__, "Wrong application")
    app = QApplication([])
    repo = "Atm4x/NeuroMita"
    checksum = sha(archive)
    url = f"https://github.com/{repo}/releases/download/{tag}/{archive.name}"
    with ExitStack() as stack:
        stack.enter_context(patch.object(SettingsManager, "get", side_effect=lambda key, default=None:
                                         "test" if key == "UPDATE_CONTOUR" else default))
        if mode != "online":
            asset = dict(id=1, name=archive.name, state="uploaded", size=archive.stat().st_size,
                         digest="sha256:" + checksum, browser_download_url=url)
            raw = dict(tag_name=tag, name=tag, draft=False, prerelease=False, assets=[asset],
                       published_at="2026-01-01T00:00:00Z", html_url=f"https://github.com/{repo}/releases/tag/{tag}")
            entries = build_release_manifest(repo, [raw], stable_tag=tag)["releases"]
            stack.enter_context(patch.object(updater, "_fetch_releases", return_value=entries))

            def download(source, dest, **kwargs):
                require(source == url and kwargs["expected_sha256"] == checksum
                        and kwargs["expected_size"] == archive.stat().st_size, "Wrong selected artifact")
                shutil.copyfile(archive, dest)
                return sha(dest)

            stack.enter_context(patch.object(updater, "_download", download))
        info = updater.get_python_update_info()
        require(info.get("latest_version") == build and info.get("release_tag") == tag
                and info.get("asset_name") == archive.name and info.get("asset_digest") == "sha256:" + checksum,
                "Unexpected update metadata")
        print(mode, __version__, build, "available", info["available"], flush=True)
        if mode == "activated":
            require("v" + __version__ == build and not info["available"] and rust_transition.available(root),
                    "Repeated update or Rust transition unavailable")
            return
        require("v" + __version__ == previous and info["available"], "No update offered")
        home = HomePageController()
        result = home.apply_updates(update_python=True, update_unity=False, channel="stable", tester_code="",
                                    unity_dir=None, update_mode="diff", preserve_prompts=True,
                                    logger_adapter=None, on_progress=None, on_extract_progress=None,
                                    on_verify_progress=None, on_stage=lambda *_: None, stop_event=threading.Event())
        require(result["ok"] and result["python_applied"] and result["python_pending_restart"]
                and result["results"]["python"]["archive_sha256"] == checksum, "Update was not staged")


def accept(folder, previous, previous_sha256, online):
    import transition_release as delivery
    plan = delivery.config()
    rev = plan["revision"]
    require(previous_sha256.lower() == sha(previous), "Previous archive mismatch")
    archive = folder / delivery.asset("Python")
    delivery.verify_python(archive, plan)
    with tempfile.TemporaryDirectory(dir=folder, prefix="Python #") as tmp:
        base = Path(tmp)
        root = base / "Python"
        with ZipFile(previous) as source:
            source.extractall(root)
        (root / "Histories").mkdir(exist_ok=True)
        (root / "Histories/world.db").write_bytes(b"fixture")
        (root / "Settings/settings.json").write_bytes(b'{"UPDATE_CONTOUR":"test"}')
        env = {k: v for k, v in os.environ.items() if not k.startswith("NEUROMITA_")}
        env.update(QT_QPA_PLATFORM="offscreen", APPDATA=str(base / "roaming"), LOCALAPPDATA=str(base / "local"),
                   NEUROMITA_BASE_DIR=str(root), NEUROMITA_HISTORIES_DIR=str(root / "Histories"))
        for mode in ("online" if online else "offline", "activated"):
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker",
                            mode, str(archive), plan["tag"], rev["build"], rev["previous"]],
                           cwd=root, env=env, check=True, timeout=600)
            if mode != "activated":
                activate(archive, root, env)
                with ZipFile(archive) as source:
                    (root / "run.bat").write_bytes(source.read("run.bat"))
        print("PASS home update, Launcher activation, intact settings and history, Rust offer", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2], Path(sys.argv[3]), *sys.argv[4:])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--folder", type=Path, required=True)
        parser.add_argument("--previous", type=Path, required=True)
        parser.add_argument("--previous-sha256", required=True)
        parser.add_argument("--online", action="store_true")
        args = parser.parse_args()
        accept(args.folder.resolve(), args.previous.resolve(), args.previous_sha256, args.online)
