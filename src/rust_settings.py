"""Transfer a packaged Python installation's settings into private Rust UserData."""

import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory


_PROFILE = ("settings.json", "presets.json", "preset-credentials.json")


def _present(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Unsafe settings transfer path: {path.name}")
    return True


def _object(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid JSON in {path.name}") from None
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path.name}")
    return value


def _has_profile(source: Path) -> bool:
    if not _present(source, directory=True):
        return False
    settings = source / "settings.json"
    presets = source / "api_presets.json"
    templates = source / "api_templates.json"
    has_templates = _present(templates)
    preferences = _object(settings) if _present(settings) else {}
    if _present(presets):
        catalog = _object(presets)
        if catalog.get("presets") or catalog.get("custom"):
            if not has_templates or not preferences:
                raise ValueError("Incomplete Python API profile")
            return True
        if catalog and (catalog.get("presets") not in ({}, []) or catalog.get("order", [])):
            raise ValueError("Invalid Python preset catalog")
    elif _present(source / "presets.json"):
        raise ValueError("Open Python to migrate legacy presets first")
    if preferences.get("LAST_API_PRESET_ID") not in (None, "", 0, "0"):
        raise ValueError("Missing Python preset catalog for active preset")
    return False


def stage_settings(root: Path, engine: Path, data: Path) -> None:
    """Call after package verification and Python settings flush, before Rust starts.

    root contains Settings. engine is the packaged Rust/neuromita.exe, beside
    stage_python_profile.exe. data is an exclusively owned, unpublished UserData
    directory (or a new path with existing parent). Discard staging on failure.
    Without user presets the combined CLI cannot migrate preferences alone.
    """
    root, engine, data = root.absolute(), engine.absolute(), data.absolute()
    if not _present(root, directory=True):
        raise FileNotFoundError(root)
    source = root / "Settings"
    configured = _has_profile(source)
    if data.resolve().is_relative_to(source.resolve()):
        raise ValueError("Rust UserData cannot be inside Python Settings")
    if _present(data, directory=True):
        for name in _PROFILE:
            if _present(data / name):
                raise FileExistsError(data / name)
    if not configured:
        data.mkdir(mode=0o700, exist_ok=True)
        return

    tool = engine.with_name("stage_python_profile.exe")
    if not _present(tool):
        raise FileNotFoundError(tool)
    with TemporaryDirectory(dir=data.parent) as scratch:
        profile = Path(scratch) / "profile"
        try:
            result = subprocess.run(
                [str(tool), str(source), str(profile)], cwd=scratch,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Rust settings transfer timed out") from None
        if result.returncode:
            raise RuntimeError(f"Rust settings transfer failed (exit {result.returncode})")
        if not _present(profile, directory=True):
            raise RuntimeError("Missing staged Rust profile")
        for name in _PROFILE:
            if not _present(profile / name) or not _object(profile / name):
                raise RuntimeError(f"Incomplete staged Rust profile: {name}")
        if not data.exists():
            profile.rename(data)
            return
        installed = []
        try:
            for name in _PROFILE:
                target = data / name
                if os.name == "nt":
                    (profile / name).rename(target)
                else:
                    os.link(profile / name, target)
                installed.append(target)
        except OSError:
            for target in installed:
                target.unlink()
            raise
