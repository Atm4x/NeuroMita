from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import zipfile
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


@pytest.mark.parametrize("phase", ["confirmed", "rolled_back"])
def test_launch_excludes_concurrent_selection_and_rollback(staged, monkeypatch, phase):
    launcher, root = staged
    db = sqlite3.connect(root / "selection.sqlite3", timeout=0)
    try:
        db.execute("UPDATE selection SET phase=?", (phase,))
        db.commit()
        calls = []

        def check_locked(*args, **kwargs):
            calls.append(phase)
            with pytest.raises(BlockingIOError, match="busy"):
                launcher._confirmed_test_command()
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                db.execute("BEGIN IMMEDIATE")
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(launcher.subprocess, "run", check_locked)
        monkeypatch.setattr(launcher, "_launch_python", check_locked)
        if phase == "confirmed":
            with pytest.raises(SystemExit) as result:
                launcher.main()
            assert result.value.code == 0
        else:
            launcher.main()
        assert calls == [phase]
        db.execute("BEGIN IMMEDIATE")
        db.rollback()
    finally:
        db.close()


def test_interrupted_bootstrap_releases_selection(staged):
    launcher, root = staged
    child = """
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('bootstrap', sys.argv[1])
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
app.ROOT = Path(sys.argv[2])
app._TEST_PACKAGE_SHA256 = sys.argv[3]
def wait_for_parent(*args, **kwargs):
    print('reserved', flush=True)
    sys.stdin.readline()
    os._exit(73)
app.subprocess.run = wait_for_parent
app.main()
"""
    with subprocess.Popen([sys.executable, "-B", "-c", child, launcher.__file__, str(root.parent),
                           launcher._TEST_PACKAGE_SHA256], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as process:
        try:
            assert process.stdout.readline().strip() == "reserved"
            with pytest.raises(BlockingIOError, match="busy"):
                launcher._confirmed_test_command()
            db = sqlite3.connect(root / "selection.sqlite3", timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    db.execute("UPDATE selection SET phase='rolled_back'")
            finally:
                db.close()
            process.communicate("exit", timeout=10)
            assert process.returncode == 73
        finally:
            if process.poll() is None:
                process.kill()
    assert launcher._confirmed_test_command()[0] == "a" * 32


@pytest.mark.parametrize("operation", ["", "not-an-id", "b" * 32, "a" * 32])
def test_explicit_trial_never_falls_through_to_python(staged, monkeypatch, operation):
    launcher, root = staged
    monkeypatch.setattr(sys, "argv", ["run.py", "--test-transition", operation])
    monkeypatch.setattr(launcher, "_launch_python", lambda: pytest.fail("unexpected Python fallback"))
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: pytest.fail("unexpected Rune launch"))
    for pin in (launcher._TEST_PACKAGE_SHA256, None):
        launcher._TEST_PACKAGE_SHA256 = pin
        with pytest.raises(SystemExit) as result:
            launcher.main()
        assert result.value.code in (1, 2)


@pytest.mark.parametrize("receipt,decision,expected", [
    ("interrupted", "retry", "trial"), ("interrupted", "rollback", "rolled_back"),
    ("loaded", "confirm", "confirmed"), ("loaded", "rollback", "rolled_back"),
    pytest.param("interrupted", "rollback", "trial", id="missing-original-python"),
    ("loaded", "cancel", "trial"), ("mismatch", "rollback", "rolled_back"),
    ("mismatch", "confirm", "trial"), ("interrupted", "confirm", "trial"),
])
def test_pending_on_next_launch(staged, monkeypatch, receipt, decision, expected):
    launcher, root = staged
    if expected == "rolled_back":
        (root.parent / "requirements.txt").write_text("fixture")
        with zipfile.ZipFile(root.parent / "NeuroMita.pyz", "w") as archive:
            archive.writestr("__main__.py", "pass")
    saves = root / "UnitySaves"
    db = sqlite3.connect(root / "selection.sqlite3", timeout=0)
    try:
        binding = json.loads(db.execute("SELECT binding FROM selection").fetchone()[0])
        world = dict(mode="hardcore", actor="kind", scene="CrazyHouse", sha256="d" * 64,
                     branch_id="branch", session_id="session", snapshot_id="snapshot")
        binding["identity"]["world"] = world
        db.execute("UPDATE selection SET binding=?, phase='trial'", (json.dumps(binding),))
        db.commit()
        (saves / "trial-actor.txt").write_text("kind")
        if receipt != "interrupted":
            token = ("a" if receipt == "loaded" else "b") * 32
            (saves / "loaded-world.json").write_text(json.dumps(dict(world, operation=token)))
        before = {p: p.read_bytes() for p in saves.iterdir()}
        launches = []

        def decide(status):
            assert status == receipt
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                db.execute("BEGIN IMMEDIATE")
            return decision

        def launched(engine):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                db.execute("BEGIN IMMEDIATE")
            launches.append(engine)
            return subprocess.CompletedProcess([], 0)

        monkeypatch.setattr(launcher, "_ask_trial_action", decide)
        monkeypatch.setattr(launcher, "_launch_python", lambda: launched("python"))
        monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: launched("rust"))
        if expected == "rolled_back":
            launcher.main()
            assert launches == ["python"]
        else:
            with pytest.raises(SystemExit) as result:
                launcher.main()
            invalid = decision in ("confirm", "rollback") and expected == "trial"
            assert result.value.code == int(invalid)
            assert launches == ([] if invalid or decision == "cancel" else ["rust"])
        assert db.execute("SELECT phase FROM selection").fetchone()[0] == expected
        assert {p: p.read_bytes() for p in saves.iterdir()} == before
    finally:
        db.close()


@pytest.mark.parametrize("status,button,action", [
    ("interrupted", 6, "retry"), ("loaded", 6, "confirm"), ("loaded", 7, "rollback"),
    ("loaded", 2, "cancel"), ("mismatch", 6, "rollback"), ("mismatch", 7, "cancel"),
    ("interrupted", 0, "cancel"),
])
def test_native_recovery_choices(staged, monkeypatch, status, button, action):
    import ctypes
    from types import SimpleNamespace

    def choose(owner, message, title, flags):
        assert owner is None and "NeuroMita" in title
        assert "\n" in message and "Python" in message
        assert flags & 0x300 == (0x100 if status == "mismatch" else 0x200)
        return button

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=choose)), raising=False)
    assert staged[0]._ask_trial_action(status) == action


def test_restore_revalidates_original_after_prompt(staged, monkeypatch):
    launcher, root = staged
    (root.parent / "requirements.txt").write_text("fixture")
    app = root.parent / "NeuroMita.pyz"
    with zipfile.ZipFile(app, "w") as archive:
        archive.writestr("__main__.py", "pass")

    def decide():
        app.write_bytes(b"interrupted update")
        return True

    monkeypatch.setattr(launcher, "_ask_restore_python", decide)
    monkeypatch.setattr(sys, "argv", ["run.py", "--restore-python", "a" * 32])
    with pytest.raises(SystemExit) as result:
        launcher.main()
    assert result.value.code == 1
    assert app.read_bytes() == b"interrupted update"
    assert launcher._confirmed_test_command()[0] == "a" * 32


@pytest.mark.parametrize("case", ["confirmed", "trial", "missing_image", "no_rust", "no_unity",
                                  "cancel", "stale", "bad_zip", "no_entry",
                                  "wrong_contour", "changed_marker", "busy", "unpinned", "missing_journal"])
def test_restore_never_executes_a_damaged_package(staged, monkeypatch, case):
    launcher, root = staged
    base = root.parent
    (base / "requirements.txt").write_text("fixture")
    with zipfile.ZipFile(base / "NeuroMita.pyz", "w") as archive:
        archive.writestr("other.py" if case == "no_entry" else "__main__.py", "raise SystemExit(99)")
    (root / "Unity/GameAssembly.dll").write_bytes(b"damaged")
    phase = "trial" if case == "trial" else "confirmed"
    token = ("b" if case == "stale" else "a") * 32
    if case == "wrong_contour":
        (base / "Settings/settings.json").write_text('{"UPDATE_CONTOUR":"release"}')
    if case == "missing_image":
        (root / "Rust/neuromita.exe").rename(root / "Rust/missing.exe")
    if case in ("no_rust", "no_unity"):
        (root / ("Rust" if case == "no_rust" else "Unity")).rename(root / "absent")
    if case == "bad_zip":
        (base / "NeuroMita.pyz").write_bytes(b"broken")
    if case == "changed_marker":
        (root / "UserData/migration-id").write_text("b" * 32)
    if case == "unpinned":
        launcher._TEST_PACKAGE_SHA256 = None
    journal = root / "selection.sqlite3"
    if case == "missing_journal":
        journal = journal.rename(root / "absent.sqlite3")
    before = {p: p.read_bytes() for p in base.rglob("*") if p.is_file() and p != journal}
    monkeypatch.setattr(sys, "argv", ["run.py", "--restore-python", token])
    monkeypatch.setattr(launcher, "_launch_python", lambda: pytest.fail("unexpected launch"))
    monkeypatch.setattr(launcher.subprocess, "run", lambda *a, **k: pytest.fail("unexpected child"))
    prompts = []
    monkeypatch.setattr(launcher, "_ask_restore_python", lambda: prompts.append(True) or case != "cancel")
    db = sqlite3.connect(journal, timeout=0)
    try:
        db.execute("UPDATE selection SET phase=?", (phase,))
        db.commit()
        if case == "busy":
            db.execute("BEGIN IMMEDIATE")
        with pytest.raises(SystemExit) as result:
            launcher.main()
        allowed = case in ("confirmed", "trial", "missing_image", "no_rust", "no_unity", "cancel")
        assert result.value.code == int(not allowed)
        assert prompts == ([True] if allowed else [])
        expected = "rolled_back" if allowed and case != "cancel" else phase
        assert db.execute("SELECT phase FROM selection").fetchone()[0] == expected
        if expected == "rolled_back":
            assert launcher._confirmed_test_command() is None
    finally:
        db.close()
    assert {p: p.read_bytes() for p in base.rglob("*") if p.is_file() and p != journal} == before


def test_telegram_draft_requires_reviewed_selection(staged):
    launcher, root = staged
    marker = root / "UserData/telegram-source.sha256"
    marker.write_bytes(b"f" * 64)
    with pytest.raises(ValueError, match="unapproved Telegram"):
        launcher._confirmed_test_command()
    db = sqlite3.connect(root / "selection.sqlite3")
    try:
        binding = json.loads(db.execute("SELECT binding FROM selection").fetchone()[0])
        binding["identity"].update(include_telegram=True, telegram_source_sha256="f" * 64)
        db.execute("UPDATE selection SET binding=?", (json.dumps(binding),))
        db.commit()
    finally:
        db.close()
    assert launcher._confirmed_test_command()[0] == "a" * 32
    marker.write_bytes(b"e" * 64)
    with pytest.raises(ValueError, match="unapproved Telegram"):
        launcher._confirmed_test_command()


@pytest.fixture
def profile_trial(staged, monkeypatch):
    from contextlib import closing

    launcher, root = staged
    (root / "UnitySaves/user_profile.json").unlink()
    with closing(sqlite3.connect(root / "selection.sqlite3")) as db:
        binding = json.loads(db.execute("SELECT binding FROM selection").fetchone()[0])
        binding["scope"] = "profile"
        binding["identity"]["world"] = {"mode": "profile"}
        db.execute("UPDATE selection SET binding=?, phase='trial'", (json.dumps(binding),))
        db.commit()
    monkeypatch.setattr(sys, "argv", ["run.py"])
    monkeypatch.delenv("NEUROMITA_LAUNCH_REQUEST", raising=False)
    return launcher, root, binding


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("decision,phase", [("retry", "trial"), ("confirm", "confirmed"),
                                            ("rollback", "rolled_back"), ("cancel", "trial")])
def test_profile_trial(profile_trial, monkeypatch, fresh, decision, phase):
    from contextlib import closing, ExitStack

    launcher, root, binding = profile_trial
    operation = "a" * 32
    with closing(sqlite3.connect(root / "selection.sqlite3")) as db:
        if fresh:
            (root.parent / "Settings/settings.json").unlink()
            binding["identity"]["fresh"] = True
            db.execute("UPDATE selection SET binding=?", (json.dumps(binding),))
            db.commit()
        calls = []

        def run(command, *, cwd, env):
            assert "NEUROMITA_LAUNCH_REQUEST" not in env
            assert env["NEUROMITA_TEST_OPERATION"] == operation
            calls.append(command)
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(launcher.subprocess, "run", run)
        monkeypatch.setenv("NEUROMITA_LAUNCH_REQUEST", "--test-transition " + operation)
        with pytest.raises(SystemExit) as exc:
            launcher.main()
        assert exc.value.code == 0 and len(calls) == 1
        (root.parent / "requirements.txt").touch()
        with zipfile.ZipFile(root.parent / "NeuroMita.pyz", "w") as archive:
            archive.writestr("__main__.py", "")
        monkeypatch.setattr(launcher, "_ask_trial_action", lambda status: {"profile": decision}[status])
        with ExitStack() as lifetime:
            if decision == "cancel":
                with pytest.raises(SystemExit, match="0"):
                    launcher._select_test_command(lifetime, interactive=True)
            else:
                selected = launcher._select_test_command(lifetime, interactive=True)
                assert selected == (None if decision == "rollback" else (operation, calls[0]))
        assert db.execute("SELECT phase FROM selection").fetchone() == (phase,)


@pytest.mark.parametrize("case", ["missing", "contour", "distribution", "world", "actor", "timeline"])
def test_profile_rejects_invalid_input(profile_trial, case):
    from contextlib import closing, ExitStack

    launcher, root, binding = profile_trial
    settings = root.parent / "Settings"
    binding["identity"]["fresh"] = case != "missing"
    (settings / "settings.json").unlink()
    if case == "contour":
        (settings / "settings.json").write_text('{"UPDATE_CONTOUR":"release"}')
    if case == "distribution":
        (settings / "distribution.json").write_text("{}")
    if case == "world":
        binding["identity"]["world"]["actor"] = "kind"
    if case == "actor":
        (root / "UnitySaves/trial-actor.txt").write_text("kind")
    if case == "timeline":
        (root / "UserData/timeline.sqlite3").unlink()
    with closing(sqlite3.connect(root / "selection.sqlite3")) as db:
        db.execute("UPDATE selection SET binding=?", (json.dumps(binding),))
        db.commit()
    with ExitStack() as lifetime, pytest.raises((ValueError, FileNotFoundError)):
        launcher._select_test_command(lifetime, "a" * 32)


@pytest.mark.parametrize("flag", ["--restore-python", "--test-transition"])
def test_launcher_request_bridge(profile_trial, monkeypatch, flag):
    launcher, root, _ = profile_trial
    operation = "a" * 32
    monkeypatch.setenv("NEUROMITA_LAUNCH_REQUEST", flag + " " + operation)

    def capture(lifetime, trial, *, restore):
        assert (trial, restore) == ((None, operation) if flag == "--restore-python" else (operation, None))
        raise SystemExit(0)

    monkeypatch.setattr(launcher, "_launch_selected_test_pair", capture)
    with pytest.raises(SystemExit, match="0"):
        launcher.main()
