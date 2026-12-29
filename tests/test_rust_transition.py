"""Cross-process migration checks. Set NM_RUST_DIR to a built Windows Rust directory."""

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
import rust_transition as transition


def world(path):
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE history(id INTEGER PRIMARY KEY,character_id,message_id,role,content,
            is_active,is_deleted,meta_data,timestamp DEFAULT '2026-10-15 09:00:00+03:00');
        CREATE TABLE memories(id INTEGER PRIMARY KEY,character_id,eternal_id,content,
            priority DEFAULT 'Normal',type DEFAULT 'fact',date_created DEFAULT '15.10.2026 09:00:00',
            is_deleted DEFAULT 0);
        CREATE TABLE variables(character_id,key,value);
        """)
        for owner in ("Crazy", "Kind"):
            for i in range(501):
                mid = str(i) if i < 200 else f"{owner}:{i}"
                db.execute("INSERT INTO history(character_id,message_id,role,content,is_active,is_deleted)"
                           " VALUES(?,?,?,?,?,?)", (owner, mid, "user" if i < 340 else "assistant",
                                                     "Привет " + mid, i % 2, int(i >= 480)))
            for i in range(3):
                db.execute("INSERT INTO memories(character_id,eternal_id,content,is_deleted)"
                           " VALUES(?,?,?,?)", (owner, i + 1, f"{owner} {i}", int(i == 2)))
            db.execute("INSERT INTO variables VALUES(?,?,?)", (owner, "note", json.dumps(owner)))


class TestTransition(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "Тест #1"
        settings = self.root / "Settings"
        settings.mkdir(parents=True)
        (settings / "distribution.json").write_text(json.dumps({
            "schema": 1, "source_repo": "Atm4x/NeuroMita", "contour": "test"}))
        self.source = self.root / "Histories/world.db"
        self.package = self.root / "TestTransition"
        self.release = {"disk_bytes": 1}
        stack.enter_context(patch.object(transition, "_RELEASE", self.release))
        stack.enter_context(patch.object(transition, "_unpack", self.unpack))
        stack.enter_context(patch.dict(os.environ, {"NEUROMITA_HISTORIES_DIR": str(self.source.parent)}))

    def unpack(self, release, work, stage, progress):
        rust = stage / "Rust"
        (rust / "Prompts").mkdir(parents=True)
        (stage / "Unity").mkdir()
        (stage / "Unity/NeuroMita.exe").write_bytes(b"fixture")
        if "NM_RUST_DIR" in os.environ:
            directory = Path(os.environ["NM_RUST_DIR"])
            shutil.copyfile(directory / "neuromita.exe", rust / "neuromita.exe")
            if (directory / "stage_python_profile.exe").exists():
                shutil.copyfile(directory / "stage_python_profile.exe", rust / "stage_python_profile.exe")
        else:
            (rust / "neuromita.exe").write_bytes(b"fixture")
        release["package_sha256"] = transition.package_digest(stage)

    def test_isolate_invalid_records_and_remap_duplicate_ids(self):
        world(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executemany("INSERT INTO variables VALUES('Crazy',?,?)",
                           [("bad key", "0"), ("broken", "{")] + [(f"GAME_{i}", "1") for i in range(65)])
            db.executemany("INSERT INTO memories(character_id,eternal_id,content,priority) VALUES('Crazy',?,?,?)",
                           [(1, "Other", "Normal"), (2, "Bad", "invalid")])
        with closing(sqlite3.connect(self.source)) as db:
            projected, report = transition._knowledge_source(self.source, db, self.root)
        self.assertEqual(report["archived_memories"], 1)
        self.assertEqual(report["remapped_memories"], 1)
        self.assertEqual(report["archived_variables"], 4)
        with closing(sqlite3.connect(projected)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM variables WHERE character_id='Crazy'").fetchone(), (64,))
            self.assertEqual(db.execute("SELECT COUNT(DISTINCT eternal_id) FROM memories "
                                        "WHERE character_id='Crazy'").fetchone(), (4,))
        with closing(sqlite3.connect(self.root / report["file"])) as db:
            self.assertEqual(set(db.execute("SELECT reason FROM variable_reasons")),
                             {("capacity",), ("name",), ("json",)})
            self.assertEqual(db.execute("SELECT content FROM memories").fetchone(), ("Bad",))

    def test_retry_replaces_only_images_and_discards_failed_database(self):
        import hashlib
        from rust_media import prepare_session

        key = "sha256:" + hashlib.sha256(b"image/jpeg\x00abc").hexdigest()
        payload = {"content": [{"type": "image_ref", "asset_id": key}, {"type": "text", "text": "hello"},
                               {"type": "image_url", "image_url": {"url": "file:///missing"}}]}
        event = {"payload": dict(payload, message=payload)}
        path = self.root / "archive.json"
        path.write_text(json.dumps({"events": [event], "operations": [{"intent": {"events": [event]}}],
                                    "assets": [{"asset_id": key, "media_type": "image/jpeg", "base64": "YWJj"}]}))
        data = self.root / "data"
        data.mkdir()
        self.assertEqual(prepare_session(path, data), (1, 1, 0))

        def attempt(command, attempt_dir, *_):
            db = attempt_dir / "timeline.sqlite3"
            self.assertFalse(db.exists())
            db.touch()
            current = json.loads(path.read_bytes())
            self.assertEqual(current["events"], current["operations"][0]["intent"]["events"])
            if current["assets"]:
                raise transition.HistoryImportError(1, b"archive byte limit", 1, 1)
            parts = current["events"][0]["payload"]["content"]
            self.assertIn(key, parts[0]["text"])
            self.assertEqual(parts[1]["text"], "hello")
            self.assertNotIn("file:", parts[2]["text"])
            return b"ok"

        media = {"archived_images": 0}
        with patch.object(transition, "_run_import", side_effect=attempt):
            self.assertEqual(transition._import_attempt(["--data-dir", str(data)], data, 1, 1,
                                                       lambda _: None, [path], media), b"ok")
        self.assertEqual(media["archived_images"], 1)
        with closing(sqlite3.connect(data / "python-images.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT content FROM images").fetchone(), (b"abc",))

    def test_conflicts_are_isolated_by_owner_kind_and_state(self):
        world(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("ALTER TABLE memories ADD COLUMN is_forgotten INTEGER DEFAULT 0")
            db.executemany("INSERT INTO memories(character_id,eternal_id,content,type,priority,is_forgotten) "
                           "VALUES(?,?,?,?,?,?)", [
                               ("Crazy", 4, "  crazy  0 ", "fact", "High", 1),
                               ("Crazy", 5, "Crazy 0", "seed_lore", "High", 1),
                               ("Kind", 4, "Crazy 0", "fact", "Normal", 0),
                               ("Crazy", 6, "Crazy 2", "fact", "Normal", 0),
                               ("Crazy", 7, "Слово", "fact", "High", 1),
                               ("Crazy", 8, "слово", "fact", "Low", 1)])
            db.executemany("INSERT INTO variables VALUES(?,?,?)", [
                ("Crazy", "GAME_ACTUAL_INFO", json.dumps("Я" * 2047)),
                ("Kind", "GAME_ACTUAL_INFO", json.dumps("Я" * 2048)),
                ("Kind", "custom", json.dumps("Я" * 2048))])
        original = self.source.read_bytes()
        with closing(sqlite3.connect(self.source)) as db:
            projected, report = transition._knowledge_source(self.source, db, self.root)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(report["duplicate_memories"], 2)
        self.assertEqual(report["oversized_game_snapshots"], 1)
        with closing(sqlite3.connect(projected)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone(), (10,))
            self.assertEqual(set(db.execute("SELECT character_id,key FROM variables WHERE key!='note'")),
                             {("Crazy", "GAME_ACTUAL_INFO")})
        with closing(sqlite3.connect(self.root / report["file"])) as db:
            self.assertEqual(set(db.execute("SELECT character_id,eternal_id FROM memories")),
                             {("Crazy", 4), ("Crazy", 8)})
            self.assertEqual(db.execute("SELECT value FROM variables").fetchone(), (json.dumps("Я" * 2048),))
            self.assertEqual(set(db.execute("SELECT * FROM memory_aliases")), {(7, 1), (12, 11)})

    @unittest.skipUnless(os.getenv("NM_RUST_DIR"), "needs compiled Rust")
    def test_transition_with_legacy_conflicts(self):
        world(self.source)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("ALTER TABLE memories ADD COLUMN is_forgotten INTEGER DEFAULT 0")
            db.executemany("INSERT INTO memories(character_id,eternal_id,content,is_forgotten) "
                           "VALUES('Crazy',?,?,1)", [(4, "Повтор"), (5, "повтор ")])
            db.execute("INSERT INTO variables VALUES('Crazy','GAME_ACTUAL_INFO',?)", (json.dumps("Я" * 5000),))
        before = self.source.read_bytes()
        report = self.check_launcher()
        self.assertEqual(before, self.source.read_bytes())
        self.assertEqual(report["knowledge"]["owners"]["Crazy"]["added_memories"], 4)
        legacy = report["python_archive"]
        self.assertEqual(legacy["duplicate_memories"], 1)
        self.assertEqual(legacy["oversized_game_snapshots"], 1)
        self.assertTrue((self.package / "UserData" / legacy["file"]).is_file())

    def test_incomplete_powershell_zip_falls_back_before_install(self):
        import zipfile
        from utils import archive_utils

        archive = self.root / "sample.zip"
        with zipfile.ZipFile(archive, "w") as source:
            source.writestr("a", "complete")
            source.writestr("b", "second")
        for partial in (False, True):
            target = self.root / str(partial)

            def incomplete(*args, **kwargs):
                if partial:
                    stage = self.root / f".{target.name}.expand_archive_tmp"
                    (stage / "a").write_bytes(b"bad")
                    (stage / "extra").write_bytes(b"unexpected")
                return 0, ""

            with ExitStack() as stack:
                for name in ("find_7z_executable", "find_winrar_executable"):
                    stack.enter_context(patch.object(archive_utils, name, return_value=None))
                stack.enter_context(patch.object(archive_utils.shutil, "which", return_value="powershell.exe"))
                runner = stack.enter_context(patch.object(archive_utils, "_run_command_with_heartbeat",
                                                          side_effect=incomplete))
                archive_utils.extract_archive(archive, target)
                runner.assert_called_once()
            self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()},
                             {"a": b"complete", "b": b"second"})

    def test_import_error_does_not_expose_private_stderr(self):
        for reason, expected in (("invalid character variable value or name", "VARIABLE"),
                                 ("duplicate memory content", "MEMORY-DUPLICATE"),
                                 ("missing Python observer binding", "OBSERVER"),
                                 ("unrecognized", "UNKNOWN")):
            script = f"import sys; print('private-value: {reason}', file=sys.stderr); sys.exit(1)"
            with self.assertRaises(transition.HistoryImportError) as error:
                transition._run_import([sys.executable, "-I", "-c", script],
                                       self.root, 2, 17, lambda _: None)
            self.assertEqual(str(error.exception), f"NM-HISTORY-{expected} (exit 1, sessions=2, events=17)")
            self.assertIsNone(error.exception.__context__)

    def test_busy_import_outlives_ten_minutes(self):
        messages = []
        timeout = subprocess.TimeoutExpired("engine", 5)
        with patch.object(transition.subprocess, "Popen") as start, \
                patch.object(transition, "_import_activity", side_effect=[1, 2, 3, 4]), \
                patch.object(transition.time, "monotonic", side_effect=[0, 5, 600, 1250]):
            child = start.return_value.__enter__.return_value
            child.communicate.side_effect = [timeout, timeout, timeout, (b"{}", None)]
            child.returncode = 0
            result = transition._run_import(["engine"], self.root, 6, 19451, messages.append)
            self.assertEqual(result, b"{}")
            child.kill.assert_not_called()
            self.assertEqual(messages[-1], "History 1250 6 19451")

    def test_stalled_import_reaped(self):
        with patch.object(transition.subprocess, "Popen") as start, \
                patch.object(transition, "_import_activity", return_value=(0, [])), \
                patch.object(transition.time, "monotonic", side_effect=[0, 601]):
            child = start.return_value.__enter__.return_value
            child.poll.return_value = None
            child.communicate.side_effect = [subprocess.TimeoutExpired("engine", 5), (b"", None)]
            with self.assertRaises(TimeoutError):
                transition._run_import(["engine"], self.root, 6, 19451, print)
            child.kill.assert_called_once()
            self.assertEqual(child.communicate.call_count, 2)

    def test_progress_does_not_consume_report(self):
        script = "import time; time.sleep(0.3); print('ok')"
        messages = []
        with patch.object(transition, "_HISTORY_POLL_SECONDS", 0.05):
            output = transition._run_import([sys.executable, "-I", "-c", script],
                                            self.root, 2, 17, messages.append)
        self.assertEqual(output.strip(), b"ok")
        self.assertGreater(len(messages), 1)

    def test_settings_change_aborts(self):
        def changed(snapshot, engine, data, progress):
            (self.root / "Settings/settings.json").write_text('{"UPDATE_CONTOUR":"test"}')

        with patch.object(transition, "_import_world", side_effect=changed):
            with self.assertRaisesRegex(RuntimeError, "Settings changed"):
                transition.install(self.root, print)
        self.assertFalse(self.package.exists())

    def test_abort(self):
        world(self.source)
        original = self.source.read_bytes()
        with patch.object(transition, "_import_world", side_effect=ValueError("rejected")):
            with self.assertRaisesRegex(ValueError, "rejected"):
                transition.install(self.root, print)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(self.package.exists())
        self.assertTrue(transition.available(self.root))

    def test_busy(self):
        world(self.source)
        with self.assertRaisesRegex(RuntimeError, "History changed"):
            with transition._snapshot(self.root, self.root):
                with closing(sqlite3.connect(self.source)) as db, db:
                    db.execute("DELETE FROM history")

    def check_launcher(self):
        operation = transition.install(self.root, print)
        spec = importlib.util.spec_from_file_location("test_bootstrap", PROJECT / "scripts/run.py")
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        launcher.ROOT = self.root
        launcher._TEST_PACKAGE_SHA256 = self.release["package_sha256"]
        with ExitStack() as lifetime:
            actual, command = launcher._select_test_command(lifetime, operation)
        self.assertEqual(actual, operation)
        self.assertEqual(Path(command[0]), self.package / "Rust/neuromita.exe")
        self.assertFalse(transition.available(self.root))
        return json.loads((self.package / "UserData/migration-report.json").read_bytes())

    @unittest.skipUnless(os.getenv("NM_RUST_DIR"), "needs compiled Rust")
    def test_fresh(self):
        self.assertEqual(self.check_launcher()["events"], 0)

    @unittest.skipUnless(os.getenv("NM_RUST_DIR"), "needs compiled Rust")
    def test_sessions(self):
        from infrastructure.timeline.sqlite import SQLiteTimelineRepository
        from services.conversation_timeline import ConversationTimeline
        from services.timeline_runtime import SessionTimelineRuntime

        self.source.parent.mkdir()
        repo = SQLiteTimelineRepository(self.source)
        repo.create_session("past", "old")
        repo.select("desktop", "old", expected=None)
        runtime = SessionTimelineRuntime(repo, repo)
        for label in ("past", "current"):
            if label == "current":
                runtime.start_session(session_id="world", branch_id="main")
            ConversationTimeline(runtime).record_message(
                {"message_id": "same", "content": label}, ["Kind"], actor_id="Kind")
            checkpoint = runtime.timeline.checkpoint({"world": {}}, key="save")
        runtime.restore(checkpoint.event_id)
        repo.create_session("unused", "empty")
        report = self.check_launcher()
        self.assertEqual(report["sessions"], 3)
        self.assertEqual(report["branches"], 4)
        self.assertEqual(report["events"], 5)

    @unittest.skipUnless(os.getenv("NM_RUST_DIR"), "needs compiled Rust")
    def test_history(self):
        world(self.source)
        original = self.source.read_bytes()
        (self.root / "Settings/settings.json").write_text('{"UPDATE_CONTOUR":"test"}')
        report = self.check_launcher()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(report["events"], 960)
        self.assertEqual(report["disclosures"], 200)
        owners = report["knowledge"]["owners"]
        self.assertEqual(len(owners), 2)
        for owner in owners.values():
            self.assertEqual(owner["added_memories"], 3)
            self.assertEqual(owner["added_variables"], 1)


if __name__ == "__main__":
    unittest.main()
