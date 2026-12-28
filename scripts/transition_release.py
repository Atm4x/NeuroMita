"""Verify a pinned transition locally, in a GitHub draft and after publication."""

import argparse
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "transition-release.json"
REPO = "Atm4x/NeuroMita"
API = f"repos/{REPO}"
PARTS = ("Python", "Rust", "Unity")
MARKER = "Settings/distribution.json"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def constant(source, name):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == name:
            return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == name:
            return ast.literal_eval(node.value)
    raise ValueError("Missing " + name)


def tag():
    version = constant((ROOT / "src/_version.py").read_bytes(), "__version__")
    require(re.fullmatch(r"\d{4}\.\d{2}\.\d{2}(?:\.\d+)?", version), "Invalid release version")
    return "v" + version


def asset(kind):
    return f"{kind}Build-{tag()}.zip"


def url(kind):
    return f"https://github.com/{REPO}/releases/download/{tag()}/{asset(kind)}"


def payload_hash(archive):
    # The distribution marker refers to the commit containing this digest.
    digest = hashlib.sha256()
    seen = set()
    private = {"..", "", ".env", "userdata", "histories", "saves", "logs", "testtransition",
               "settings.json", "api_presets.json", "api_templates.json", "credentials.json"}
    for name in sorted(archive.namelist()):
        key = name.casefold()
        parts = key.split("/")
        require(key not in seen and not private.intersection(parts)
                and "\\" not in name and ":" not in name
                and not key.endswith((".db", ".sqlite", ".sqlite3", ".log", ".sav", ".key"))
                and (parts[0] != "settings" or name == MARKER), "Unexpected entry " + name)
        seen.add(key)
        if name != MARKER:
            digest.update(name.encode() + b"\0" + hashlib.sha256(archive.read(name)).digest())
    require({"launcher.exe", "neuromita.pyz", "run.py", "run.bat", "libs/python/python.exe",
             MARKER.lower()} <= seen, "Incomplete Python distribution")
    return digest.hexdigest()


def command(*args):
    return subprocess.check_output(args, cwd=ROOT, encoding="utf-8").strip()


def api(path, *args):
    return json.loads(command("gh", "api", f"{API}/{path}", *args))


def head():
    return command("git", "rev-parse", "HEAD")


def config():
    data = json.loads(CONFIG.read_bytes())
    require(data["tag"] == tag(), "Stale transition plan")
    for kind in PARTS[1:]:
        require(data["pins"][kind]["url"] == url(kind), f"Incorrect {kind} URL")
    return data


def verify_python(path, plan):
    with ZipFile(path) as archive:
        require(payload_hash(archive) == plan["python_payload_sha256"], "Python payload changed")
        require(json.loads(archive.read(MARKER)) == dict(schema=1, contour="test", source_repo=REPO,
                source_tag=tag(), source_commit=head()), "Wrong distribution marker")
        require(archive.read("Launcher.exe") == (ROOT / "scripts/Launcher.exe").read_bytes(),
                "Wrong native launcher")
        require(constant(archive.read("run.py"), "_TEST_PACKAGE_SHA256") ==
                plan["pins"]["package_sha256"], "Wrong launcher pin")
        with ZipFile(io.BytesIO(archive.read("NeuroMita.pyz"))) as pyz:
            require("v" + constant(pyz.read("_version.py"), "__version__") == tag(), "Wrong version")
            require(constant(pyz.read("rust_transition.py"), "_RELEASE") == plan["pins"],
                    "Wrong Python pins")
            for name in ("rust_history.py", "rust_settings.py", "controllers/gui/rust_transition_ui.py"):
                require(pyz.read(name).replace(b"\r\n", b"\n") ==
                        (ROOT / "src" / name).read_bytes().replace(b"\r\n", b"\n"), name)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def local(folder, stamp=False):
    plan = config()
    if stamp:
        from stamp_distribution_metadata import stamp_archive
        stamp_archive(folder / asset("Python"), contour="test", source_repo=REPO,
                      source_tag=tag(), source_commit=head())
    verify_python(folder / asset("Python"), plan)
    result = {}
    for kind in PARTS:
        path = folder / asset(kind)
        result[kind] = dict(size=path.stat().st_size, sha256=digest(path), url=url(kind))
        if kind != "Python":
            require(result[kind] == plan["pins"][kind], f"{kind} changed")
        print(path.name, result[kind]["size"], result[kind]["sha256"], flush=True)
    return result


def release(optional=False):
    for delay in (0, 2, 4, 8, 12):
        time.sleep(delay)
        page = api("releases?per_page=100")
        matches = [r for r in page if r["tag_name"] == tag()]
        if matches:
            break
        if optional:
            require(not any(r["draft"] and r["name"] == "NeuroMita " + tag()
                            for r in page), "A draft with this title lost its tag. Check its ID.")
            return None
    require(len(matches) == 1, "Expected exactly one transition release")
    item = api("releases/" + str(matches[0]["id"]))
    require(item["target_commitish"] == head() and not item["prerelease"], "Wrong release target")
    return item


def check_assets(item, expected):
    require(item["tag_name"] == tag() and not item["prerelease"], "Wrong release channel")
    by_name = {a["name"]: a for a in item["assets"]}
    require(len(by_name) == len(item["assets"]), "Duplicate release assets")
    names = {asset(k) for k in PARTS}
    require(set(by_name) - (set() if item["draft"] else {"releases-manifest.json"}) == names,
            "Unexpected or missing release assets")
    for kind, pin in expected.items():
        remote = by_name[asset(kind)]
        require(remote["state"] == "uploaded" and remote["size"] == pin["size"]
                and remote["digest"] == "sha256:" + pin["sha256"]
                and (item["draft"] or remote["browser_download_url"] == pin["url"]),
                f"GitHub asset mismatch: {kind}")
    sys.path.insert(0, str(ROOT / "src"))
    from utils.release_assets import find_latest_python_full, find_latest_unity_asset, parse_release
    parsed = parse_release(item)
    for kind, selector in (("Python", find_latest_python_full), ("Unity", find_latest_unity_asset)):
        picked = selector([parsed], "stable")[1]
        require(picked and picked.name == asset(kind), "Updater did not select " + kind)
    return by_name


def draft(folder, notes):
    expected = local(folder)
    require(not command("git", "status", "--porcelain"), "Commit the reviewed release first")
    require(re.fullmatch(r"(?:https://github\.com/|git@github\.com:)Atm4x/NeuroMita(?:\.git)?",
                         command("git", "remote", "get-url", "--push", "origin")), "Wrong remote")
    require(not command("git", "ls-remote", "origin", "refs/tags/" + tag()), "Tag already exists")
    branch = command("git", "branch", "--show-current")
    require(branch.startswith("codex/"), "Use a dedicated staging branch")
    command("git", "push", "origin", f"HEAD:refs/heads/{branch}")
    item = release(optional=True)
    if item is None:
        command("gh", "release", "create", tag(), "--repo", REPO, "--draft", "--target", head(),
                "--title", "NeuroMita " + tag(), "--notes-file", str(notes))
        item = release()
    require(item["draft"], "Expected draft")
    existing = {a["name"]: a for a in item["assets"]}
    require(set(existing) <= {asset(k) for k in PARTS}, "Unexpected draft assets")
    for kind in PARTS:
        if asset(kind) in existing:
            remote = existing[asset(kind)]
            require(remote["state"] == "uploaded" and remote["size"] == expected[kind]["size"]
                    and remote["digest"] == "sha256:" + expected[kind]["sha256"], "Draft differs")
            continue
        command("gh", "release", "upload", tag(), str(folder / asset(kind)), "--repo", REPO)
        print("Uploaded", kind, flush=True)
    check_assets(release(), expected)


def dispatch(folder):
    expected = local(folder)
    item = release()
    require(item["draft"], "Already published")
    check_assets(item, expected)
    require(not command("git", "ls-remote", "origin", "refs/tags/" + tag()), "Tag already exists")
    command("git", "push", "origin", head() + ":refs/heads/releases")


def public_release():
    for delay in (0, 2, 4, 8, 12):
        time.sleep(delay)
        item = api("releases/latest")
        if item["tag_name"] == tag():
            break
    require(item["tag_name"] == tag() and not item["draft"], "Release is not latest")
    require(api("git/ref/tags/" + tag())["object"]["sha"] == head(), "Wrong published tag")
    return item


def publish_ci():
    require(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_REPOSITORY") == REPO
            and os.getenv("GITHUB_REF") == "refs/heads/releases" and os.getenv("GITHUB_SHA") == head(),
            "Use the releases workflow")
    plan = config()
    item = release()
    expected = {k: plan["pins"][k] for k in PARTS[1:]}
    assets = check_assets(item, expected)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / asset("Python")
        with path.open("xb") as stream:
            subprocess.run(["gh", "api", "-H", "Accept: application/octet-stream",
                            f"{API}/releases/assets/{assets[path.name]['id']}"], stdout=stream, check=True)
        verify_python(path, plan)
        expected["Python"] = dict(sha256=digest(path), size=path.stat().st_size, url=url("Python"))
    check_assets(release(), expected)
    require(api("git/ref/heads/releases")["object"]["sha"] == head(), "Superseded workflow")
    if item["draft"]:
        require(not api("git/matching-refs/tags/" + tag()), "Tag already exists")
        api("releases/" + str(item["id"]), "--method", "PATCH", "-F", "draft=false",
            "-f", "tag_name=" + tag(), "-f", "target_commitish=" + head(), "-f", "make_latest=true")
    check_assets(public_release(), expected)


def verify_public(folder):
    expected = local(folder)
    files = check_assets(public_release(), expected)
    require("releases-manifest.json" in files, "Missing catalog")
    from services.release_catalog import manifest_download_url, parse_release_manifest
    from utils.release_assets import find_latest_python_full, find_latest_unity_asset, parse_release
    from urllib.request import urlopen

    with urlopen(manifest_download_url(REPO), timeout=60) as response:
        manifest = json.load(response)
    require(manifest["channels"]["stable"] == tag(), "Wrong stable channel")
    releases = [parse_release(r) for r in parse_release_manifest(manifest, expected_repository=REPO)]
    for kind, pick in (("Unity", find_latest_unity_asset), ("Python", find_latest_python_full)):
        selected, file = pick(releases, "stable")
        require(selected and selected.tag == tag() and file and file.url == url(kind),
                "Wrong public catalog entry for " + kind)
    for kind, pin in expected.items():
        total = 0
        checksum = hashlib.sha256()
        with urlopen(pin["url"], timeout=120) as response:
            require(response.geturl().startswith("https://"), "Insecure redirect")
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                require(total <= pin["size"], "Oversized " + kind)
                checksum.update(chunk)
        require(total == pin["size"] and checksum.hexdigest() == pin["sha256"],
                "Public download mismatch for " + kind)
        print("Verified public download", asset(kind), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stamp", "check", "draft", "dispatch", "publish-ci", "verify"))
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--notes", type=Path)
    args = parser.parse_args()
    if args.action == "publish-ci":
        publish_ci()
        return
    if not args.folder:
        parser.error("--folder required")
    folder = args.folder.resolve()
    if args.action == "draft":
        if not args.notes or not args.notes.is_file():
            parser.error("--notes required")
        draft(folder, args.notes.resolve())
    elif args.action == "dispatch":
        dispatch(folder)
    elif args.action == "verify":
        verify_public(folder)
    else:
        local(folder, stamp=args.action == "stamp")


if __name__ == "__main__":
    main()
