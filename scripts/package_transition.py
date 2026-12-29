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

from prepare_rust_transition import prepare, _stamp
from transition_release import CONFIG, ROOT, asset, payload_hash, python_tag, url, api, digest, require, REPO


def package(runtime: Path, rust_dir: Path | None, unity_zip: Path, output: Path, *,
            previous: Path | None = None, previous_sha256: str | None = None, rust_zip: Path | None = None):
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
        if previous is not None:
            require(rust_zip is not None and rust_dir is None, "Revision requires --rust-zip, not --rust-dir")
            plan = revision_plan(previous, previous_sha256)
            pins = plan["pins"]
            for kind, path in (("Unity", unity_zip), ("Rust", rust_zip)):
                require(path.stat().st_size == pins[kind]["size"] and digest(path) == pins[kind]["sha256"],
                        f"Different {kind} archive")
                shutil.copyfile(path, output / f"{kind}Build-{plan['tag']}.zip")
            overlay.mkdir()
            _stamp(build, overlay, pins)
        else:
            require(rust_dir is not None and rust_zip is None and not previous_sha256,
                    "Full release requires --rust-dir")
            plan = dict(tag=python_tag())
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
        config = dict(plan, pins=pins, python_payload_sha256=payload_hash(archive))
    CONFIG.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print("Review and commit", CONFIG, "before stamping.")


def revision_plan(previous, previous_sha256):
    from transition_release import constant, validate_revision, python_tag
    import io

    require(digest(previous) == previous_sha256, "Previous Python digest mismatch")
    with ZipFile(previous) as package:
        with ZipFile(io.BytesIO(package.read("NeuroMita.pyz"))) as pyz:
            old = "v" + constant(pyz.read("_version.py"), "__version__")
            pins = constant(pyz.read("rust_transition.py"), "_RELEASE")
    release = api("releases/latest")
    base = release["tag_name"]
    plan = json.loads(CONFIG.read_bytes())
    require(plan["tag"] == base and plan["pins"] == pins, "Release pins changed")
    old_name = f"PythonBuild-{old}.zip"
    files = {a["name"]: a for a in release["assets"]}
    require(not (release["draft"] or release["prerelease"] or release.get("immutable"))
            and set(files) == {old_name, f"RustBuild-{base}.zip", f"UnityBuild-{base}.zip",
                               "releases-manifest.json"}, "Expected a complete mutable transition release")
    require(files[old_name]["digest"] == "sha256:" + previous_sha256, "Public Python changed")
    for kind in ("Rust", "Unity"):
        item = files[f"{kind}Build-{base}.zip"]
        require(item["digest"] == "sha256:" + pins[kind]["sha256"]
                and item["browser_download_url"] == pins[kind]["url"], f"Published {kind} changed")
    plan["revision"] = dict(build=python_tag(), previous=old, previous_id=files[old_name]["id"],
                            previous_sha256=previous_sha256, release_id=release["id"],
                            tag_commit=api("git/ref/tags/" + base)["object"]["sha"])
    validate_revision(plan)
    return plan


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("runtime", "unity-zip", "output", "rust-dir", "rust-zip", "previous"):
        parser.add_argument("--" + name, type=Path, required=name in ("runtime", "unity-zip", "output"))
    parser.add_argument("--previous-sha256")
    package(**{k: v.resolve() if isinstance(v, Path) else v for k, v in vars(parser.parse_args()).items()})
