"""Prepare local test-channel overlays. No downloads, publishing or profile access."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import py7zr

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from rust_transition import package_digest

ASSET_LIMIT = 2 ** 31
PRIVATE = {"userdata", "unitysaves", "histories", "saves", "logs", "testtransition",
           "settings.json", "api_presets.json", "api_templates.json", "presets.json",
           "preset-credentials.json", "user_profile.json", ".env", "player.log"}
PIN = b"_TEST_PACKAGE_SHA256: str | None = None"


def _member(name: str) -> str:
    parts = name.replace("\\", "/").rstrip("/").casefold().split("/")
    if any(p in ("", ".", "..") or ":" in p or p.endswith((" ", "."))
           or p in PRIVATE or p.endswith((".db", ".sqlite", ".sqlite3", ".log", ".sav", ".key", ".pem"))
           for p in parts):
        raise ValueError(f"Unsafe or private package entry: {name}")
    return "/".join(parts)


def _file(path: Path):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size):
        raise ValueError(f"Expected nonempty regular file: {path.name}")
    return info.st_size


def _asset(path: Path, url: str) -> dict:
    size = _file(path)
    if size >= ASSET_LIMIT:
        raise ValueError(f"{path.name} must be smaller than 2 GiB")
    with path.open("rb") as stream:
        return dict(url=url, size=size, sha256=hashlib.file_digest(stream, "sha256").hexdigest())


def _rust_zip(folder: Path, archive: Path, history_tool: str | None):
    required = {"neuromita.exe", "stage_python_profile.exe"}
    if history_tool:
        if _member(history_tool) != history_tool.lower() or "/" in history_tool or not history_tool.endswith(".exe"):
            raise ValueError("Expected a flat history tool executable name")
        required.add(history_tool)
    for name in required:
        _file(folder / name)
    trees = {"Prompts", "licenses"}
    found = set()
    pending = [folder]
    with ZipFile(archive, "x", ZIP_DEFLATED) as output:
        while pending:
            parent = pending.pop()
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("Unsafe Rust directory")
            for path in sorted(parent.iterdir()):
                rel = path.relative_to(folder)
                key = _member(rel.as_posix())
                top = rel.parts[0]
                if top not in trees | required or "settings" in key.split("/"):
                    raise ValueError(f"Unexpected Rust entry: {rel}")
                if path.is_dir():
                    pending.append(path)
                    continue
                if top in trees:
                    if len(rel.parts) == 1 or path.suffix.lower() not in {
                        "", ".script", ".system", ".postscript", ".txt", ".json", ".md"
                    }:
                        raise ValueError(f"Unexpected Rust resource: {rel}")
                    found.add(top)
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError(f"Unsafe Rust file: {rel}")
                output.write(path, rel.as_posix())
    if found != trees:
        raise ValueError("Both Prompts and licenses must contain files")


def _unity(archive: Path, dest: Path, password: str):
    try:
        with py7zr.SevenZipFile(archive):
            raise ValueError("Unity requires encrypted 7z headers")
    except py7zr.exceptions.PasswordRequired:
        pass
    with py7zr.SevenZipFile(archive, password=password) as source:
        seen = set()
        for item in source.files:
            key = _member(item.filename)
            if key in seen or item.is_symlink or item.is_junction or item.is_socket:
                raise ValueError("Duplicate or unsafe Unity archive member")
            seen.add(key)
            if item.uncompressed and not any(
                coder["method"] == py7zr.properties.COMPRESSION_METHOD.CRYPT_AES256_SHA256
                for coder in item.folder.coders
            ):
                raise ValueError("Unencrypted Unity content")
        source.extractall(dest)
    children = list(dest.iterdir())
    if len(children) == 1 and children[0].is_dir():
        wrapper = children[0]
        for child in wrapper.iterdir():
            child.rename(dest / child.name)
        wrapper.rmdir()
    _file(dest / "NeuroMita.exe")


def _stamp(build: Path, output: Path, release: dict):
    launcher = (build / "run.py").read_bytes()
    if launcher.splitlines().count(PIN) != 1 or launcher.count(PIN) != 1:
        raise ValueError("Expected one unstamped Launcher pin")
    launcher = launcher.replace(PIN, PIN[:-4] + repr(release["package_sha256"]).encode())
    compile(launcher, "run.py", "exec")
    (output / "run.py").write_bytes(launcher)

    module = (SRC / "rust_transition.py").read_bytes()
    if module.splitlines().count(b"_RELEASE = None") != 1:
        raise ValueError("Unexpected transition source")
    module = module.replace(b"_RELEASE = None", b"_RELEASE = " + ascii(release).encode())
    compile(module, "rust_transition.py", "exec")
    with ZipFile(build / "NeuroMita.pyz") as src, ZipFile(output / "NeuroMita.pyz", "x") as dst:
        if "__main__.py" not in src.namelist():
            raise ValueError("Missing pyz entry point")
        seen = set()
        for entry in src.infolist():
            key = _member(entry.filename)
            if key in seen or key.startswith("settings/"):
                raise ValueError(f"Duplicate or private pyz entry: {entry.filename}")
            seen.add(key)
            if key not in {"rust_transition.py", "rust_settings.py", "rust_media.py"}:
                dst.writestr(entry, src.read(entry))
        dst.writestr("rust_transition.py", module)
        dst.write(SRC / "rust_settings.py", "rust_settings.py")
        dst.write(SRC / "rust_media.py", "rust_media.py")


def prepare(python_build: Path, rust_dir: Path, unity_zip: Path, rust_url: str,
            unity_url: str, output: Path, history_tool: str | None = None) -> dict:
    if os.path.lexists(output) or any(output.resolve().is_relative_to(p.resolve()) for p in (python_build, rust_dir)):
        raise ValueError("Choose a new output directory outside both builds")
    for url in (rust_url, unity_url):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.fragment or "\\" in url or any(c.isspace() for c in url)):
            raise ValueError("Expected a public HTTPS asset URL")
    if rust_url == unity_url:
        raise ValueError("Expected distinct asset URLs")
    password = os.environ.get("NEUROMITA_ARCHIVE_PASSWORD")
    if not password:
        raise ValueError("Set NEUROMITA_ARCHIVE_PASSWORD")
    for name in ("run.py", "Launcher.exe", "NeuroMita.pyz"):
        _file(python_build / name)
    unity = _asset(unity_zip, unity_url)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp)
        result = work / "output"
        result.mkdir()
        archive = result / "Rust.zip"
        _rust_zip(rust_dir, archive, history_tool)
        rust = _asset(archive, rust_url)
        with ZipFile(archive) as source:
            source.extractall(work / "Rust")
        _unity(unity_zip, work / "Unity", password)
        if unity != _asset(unity_zip, unity_url):
            raise ValueError("Unity archive changed during preparation")
        digest = package_digest(work)
        unpacked = sum(p.stat().st_size for name in ("Unity", "Rust")
                       for p in (work / name).rglob("*") if p.is_file())
        prompts = sum(p.stat().st_size for p in (work / "Rust/Prompts").rglob("*") if p.is_file())
        release = dict(Rust=rust, Unity=unity, package_sha256=digest,
                       disk_bytes=unpacked + prompts + rust["size"] + unity["size"])
        _stamp(python_build, result, release)
        result.rename(output)
    return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("python-build", "rust-dir", "unity-zip", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--rust-url", required=True)
    parser.add_argument("--unity-url", required=True)
    parser.add_argument("--history-tool", help="Additional executable filename inside Rust")
    args = parser.parse_args()
    release = prepare(**vars(args))
    print("Package SHA-256:", release["package_sha256"])
    print("Required bytes:", release["disk_bytes"])


if __name__ == "__main__":
    main()
