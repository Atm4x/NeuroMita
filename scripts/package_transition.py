"""Build the three test-channel assets locally before any GitHub publication."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from prepare_rust_transition import prepare
from transition_release import CONFIG, ROOT, asset, payload_hash, tag, url


def package(runtime: Path, rust_dir: Path, unity_zip: Path, output: Path):
    if runtime.name.lower() != "libs" or not (runtime / "python/python.exe").is_file():
        raise ValueError("Expected a clean embedded libs/python runtime")
    if output.is_relative_to(ROOT) or output.exists() or (ROOT / ".env").exists():
        raise ValueError("Use a new external output path and a clean checkout without .env")
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        build = Path(temp) / "Python"
        overlay = Path(temp) / "overlay"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BUILD_")}
        env.pop("NEUROMITA_ARCHIVE_PASSWORD", None)
        env.update(BUILD_MODE="full", BUILD_IS_TEST="1", BUILD_ARCHIVE="0",
                   BUILD_CLEAN_OUTPUT="0", BUILD_OUTPUT_DIR=str(build),
                   BUILD_COPY_DIRS=f"extra/Prompts,assets,{runtime}",
                   BUILD_COPY_FILES="assets/launcher_ui/NM_Logo.ico,assets/launcher_ui/NM_Logo.png",
                   BUILD_ROOT_SCRIPTS="scripts/Launcher.exe,scripts/run.bat,scripts/run.py",
                   BUILD_REBUILD_LAUNCHER="0")
        subprocess.run([sys.executable, "build.py"], cwd=ROOT, env=env, check=True)
        unity = output / asset("Unity")
        shutil.copyfile(unity_zip, unity)
        pins = prepare(build, rust_dir, unity, url("Rust"), url("Unity"), overlay)
        (overlay / "Rust.zip").rename(output / asset("Rust"))
        for name in ("run.py", "NeuroMita.pyz"):
            shutil.copyfile(overlay / name, build / name)
        with ZipFile(output / asset("Python"), "x", ZIP_DEFLATED) as archive:
            for file in sorted(build.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(build).as_posix())
    with ZipFile(output / asset("Python")) as archive:
        config = dict(tag=tag(), pins=pins, python_payload_sha256=payload_hash(archive))
    CONFIG.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print("Review and commit", CONFIG, "before stamping.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("runtime", "rust-dir", "unity-zip", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    package(**{k: v.resolve() for k, v in vars(parser.parse_args()).items()})
