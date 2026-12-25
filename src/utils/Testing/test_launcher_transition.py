from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def staged(tmp_path):
    path = Path(__file__).resolve().parents[3] / "scripts/run.py"
    spec = importlib.util.spec_from_file_location("transition_bootstrap", path)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    launcher.ROOT = tmp_path
    launcher.PYZ = tmp_path / "absent.pyz"
    settings = tmp_path / "Settings"
    settings.mkdir()
    (settings / "distribution.json").write_text(json.dumps(
        dict(schema=1, source_repo="Atm4x/NeuroMita", contour="test")))
    (settings / "settings.json").write_text('{"UPDATE_CONTOUR":"test"}')
    root = tmp_path / "TestTransition"
    operation = "a" * 32
    for name in ("Rust", "Unity", "UserData", "UnitySaves"):
        (root / name).mkdir(parents=True)
    for name in ("UserData", "UnitySaves"):
        (root / name / "migration-id").write_text(operation)
    (root / "UserData/timeline.sqlite3").write_bytes(b"fixture")
    (root / "UnitySaves/user_profile.json").write_text("{}")
    (root / "Rust/neuromita.exe").write_bytes(b"engine")
    (root / "Unity/NeuroMita.exe").write_bytes(b"unity")
    (root / "Unity/GameAssembly.dll").write_bytes(b"game code")
    launcher._TEST_PACKAGE_SHA256 = launcher._package_digest(root)
    engine, game = tuple(hashlib.sha256(s).hexdigest() for s in (b"engine", b"unity"))
    binding = dict(schema=1, scope="hardcore", identity=dict(engine_sha256=engine, unity_sha256=game,
                                                            package_sha256=launcher._TEST_PACKAGE_SHA256, world=dict(mode="hardcore")))
    db = sqlite3.connect(root / "selection.sqlite3")
    db.execute("CREATE TABLE selection(slot INTEGER PRIMARY KEY, binding TEXT, operation TEXT, phase TEXT)")
    db.execute("INSERT INTO selection VALUES (1, ?, ?, 'confirmed')", (json.dumps(binding), operation))
    db.commit()
    db.close()
    return launcher, root


def test_confirmed_before_core(staged, monkeypatch):
    launcher, root = staged
    calls = []

    def launch(command, *, cwd, env):
        calls.append(command)
        assert cwd == root / "Rust"
        assert env["NEUROMITA_TEST_SAVE_ROOT"] == str(root / "UnitySaves")
        assert env["NEUROMITA_TEST_OPERATION"] == "a" * 32
        assert "PYTHONPATH" not in env
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launcher.subprocess, "run", launch)
    with pytest.raises(SystemExit) as exc:
        launcher.main()
    assert exc.value.code == 0
    assert calls == [[str(root / "Rust/neuromita.exe"), "--data-dir", str(root / "UserData"),
                      "--unity-dir", str(root / "Unity")]]


@pytest.mark.parametrize("name", ["Rust/neuromita.exe", "Unity/NeuroMita.exe", "Unity/GameAssembly.dll", "UserData/migration-id",
                                  "UnitySaves/migration-id", "UserData/timeline.sqlite3", "UnitySaves/user_profile.json"])
def test_rejects_missing_or_changed_component(staged, name):
    launcher, root = staged
    component = root / name
    if name.endswith((".sqlite3", ".json")):
        component.unlink()
    else:
        component.write_bytes(b"changed")
    with pytest.raises((OSError, ValueError)):
        launcher._confirmed_test_command()


@pytest.mark.parametrize("phase", ["original", "rolled_back", "trial", "unknown"])
def test_early_selection(staged, phase):
    launcher, root = staged
    db = sqlite3.connect(root / "selection.sqlite3")
    db.execute("UPDATE selection SET phase=?", (phase,))
    db.commit()
    db.close()
    if phase in ("original", "rolled_back"):
        assert launcher._confirmed_test_command() is None
    else:
        with pytest.raises(ValueError):
            launcher._confirmed_test_command()


def test_no_package_or_wrong_contour(staged):
    launcher, root = staged
    (root.parent / "Settings/settings.json").write_text('{"UPDATE_CONTOUR":"release"}')
    with pytest.raises(ValueError):
        launcher._confirmed_test_command()
    launcher._TEST_PACKAGE_SHA256 = None
    assert launcher._confirmed_test_command() is None
