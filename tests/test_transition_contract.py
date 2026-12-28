from pathlib import Path
import sys
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from release_contract import RUST_KIND, validate_archive_contract, validate_release_assets


def test_transition_requires_full_triplet():
    tag = "v2026.12.29"
    names = [f"{kind}Build-{tag}.zip" for kind in ("Python", "Unity", "Rust")]
    assert validate_release_assets(tag, names).ok
    assert validate_release_assets(tag, names[:2]).ok
    assert not validate_release_assets(tag, names[1:]).ok
    assert not validate_release_assets(tag, names[::2]).ok
    assert not validate_release_assets(tag, names + names[2:]).ok
    assert not validate_release_assets(tag, names[:2] + ["RustBuild-v2026.12.28.zip"]).ok


def test_rust_requires_migration_executable(tmp_path):
    path = tmp_path / "Rust.zip"
    with ZipFile(path, "w") as archive:
        for name in ("neuromita.exe", "licenses/LICENSE", "Prompts/test.script"):
            archive.writestr(name, b"fixture")
    assert not validate_archive_contract(path, RUST_KIND).ok
    with ZipFile(path, "a") as archive:
        archive.writestr("stage_python_profile.exe", b"fixture")
    assert validate_archive_contract(path, RUST_KIND).ok


def test_encrypted_unity_with_zip_extension(tmp_path, monkeypatch):
    import py7zr
    path = tmp_path / "Unity.zip"
    with py7zr.SevenZipFile(path, "w", password="fixture", header_encryption=True) as archive:
        archive.writestr(b"fixture", "NeuroMita.exe")
    monkeypatch.delenv("NEUROMITA_ARCHIVE_PASSWORD", raising=False)
    assert not validate_archive_contract(path, "unity").ok
    monkeypatch.setenv("NEUROMITA_ARCHIVE_PASSWORD", "fixture")
    assert validate_archive_contract(path, "unity").ok
