from contextlib import closing
from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from domain.timeline import EventKind, JsonDocument
from domain.timeline.archive import SessionArchive
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from rust_history import export_history, export_sessions, selected_branch
from services.conversation_timeline import ConversationTimeline
from services.session_timeline import SessionTimeline
from services.timeline_runtime import SessionTimelineRuntime


class RustHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "Мир #1.db"
        self.output = self.root / "archive.json"

    def legacy(self, rows):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("""CREATE TABLE history (
                id INTEGER PRIMARY KEY, character_id TEXT, message_id TEXT, role TEXT,
                content TEXT, is_active INTEGER, is_deleted INTEGER, meta_data TEXT,
                timestamp TEXT DEFAULT '2026-10-15 09:00:00+03:00')""")
            db.executemany("INSERT INTO history VALUES (NULL,?,?,?,?,?,?,?, '2026-10-15 09:00:00+03:00')", rows)
            db.commit()

    def export(self):
        before = self.source.read_bytes()
        export_history(self.source, self.output)
        self.assertEqual(self.source.read_bytes(), before)
        return SessionArchive.from_document(JsonDocument.parse(self.output.read_text("utf-8")))

    def test_scale_and_visibility(self):
        rows = []
        expected = {}
        for owner in ("Crazy", "Kind"):
            expected[owner] = []
            for i in range(480):
                shared = i < 200
                mid = str(i) if shared else f"{owner}:{i}"
                content = f"Сообщение {mid}"
                role = "user" if i < 340 else "assistant"
                rows.append((owner, mid, role, content, i % 2, 0, None))
                expected[owner].append((mid, role, content))
            for i in range(21):
                rows.append((owner, f"deleted:{owner}:{i % 20}", "user", "удалено", 0, 1, None))
        self.legacy(rows)
        archive = self.export()
        self.assertEqual(len(archive.events), 960)
        self.assertEqual(len(archive.operations), 960)
        self.assertEqual(sum(event.kind == EventKind.EVENT_OBSERVED for event in archive.events), 200)
        repo = SQLiteTimelineRepository(self.root / "restored.db")
        repo.import_session(archive)
        timeline = SessionTimeline(repo, archive.root_branch_id)
        for owner, messages in expected.items():
            self.assertEqual([(m["message_id"], m["role"], m["content"])
                              for m in timeline.messages(owner)], messages)

    def test_repeatable_shared_history(self):
        self.legacy([(owner, "in:1", "user", "Привет", 1, 0, '{"target":"Kind"}')
                     for owner in ("Crazy", "Kind")])
        archive = self.export()
        self.assertEqual(archive.events[0].occurred_at, "2026-10-15T06:00:00.000000+00:00")
        second = self.root / "second.json"
        export_history(self.source, second)
        self.assertEqual(self.output.read_bytes(), second.read_bytes())

    def test_empty(self):
        self.legacy([])
        archive = self.export()
        self.assertEqual(archive.events, ())
        self.assertEqual(len(archive.branches), 1)
        self.assertIsNone(selected_branch(self.source, archive.to_document().to_dict()))

    def test_conflicting_shared_content(self):
        self.legacy([(owner, "shared", "user", owner, 1, 0, None) for owner in ("Crazy", "Kind")])
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_unsupported_role(self):
        self.legacy([("Kind", "a", "unknown", "test", 1, 0, None)])
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_native_session_and_wal(self):
        repo = SQLiteTimelineRepository(self.source)
        runtime = SessionTimelineRuntime(repo, repo)
        with closing(sqlite3.connect(self.source)) as held:
            held.execute("BEGIN")
            held.execute("SELECT * FROM timeline_events").fetchall()
            ConversationTimeline(runtime).record_message(
                {"message_id": "msg", "content": "Привет"}, ["Kind"], actor_id="Kind")
            original = repo.export_session(runtime.timeline.branch.session_id)
            self.assertEqual(self.export(), original)

    def test_multiple_sessions_never_silently_discarded(self):
        repo = SQLiteTimelineRepository(self.source)
        repo.create_session("one", "a")
        repo.create_session("two", "b")
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_explicit_actor_and_metadata(self):
        self.legacy([("Kind", "a", "assistant", "Привет", 0, 0, None),
                     ("Crazy", "a", "user", "Привет", 1, 0, None)])
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("ALTER TABLE history ADD COLUMN speaker TEXT")
            db.execute("ALTER TABLE history ADD COLUMN participants TEXT")
            db.execute("ALTER TABLE history ADD COLUMN structured_data TEXT")
            db.execute("UPDATE history SET speaker=?, participants=?, structured_data=?",
                       ("Kind", '["Kind","Crazy"]', '{"mood":"happy"}'))
            db.commit()
        first, disclosure = self.export().events
        self.assertEqual(first.actor_id, "Kind")
        self.assertEqual(disclosure.observers, {"Crazy"})
        msg = first.payload.to_dict()["message"]
        self.assertEqual(msg["participants"], ["Kind", "Crazy"])
        self.assertEqual(msg["structured_data"], {"mood": "happy"})

    def test_incomplete_bootstrap(self):
        self.legacy([("Kind", "a", "assistant", "Привет", 1, 0, None)])
        repo = SQLiteTimelineRepository(self.source)
        SessionTimelineRuntime(repo, repo)
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_refuse_external_attachment_and_duplicate_view(self):
        self.legacy([("Kind", "a", "user", "text", 1, 0, '{"multimodal_parts":[{}]}')])
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE history SET meta_data=NULL")
            db.execute("INSERT INTO history SELECT NULL,character_id,message_id,role,content,"
                       "is_active,is_deleted,meta_data,timestamp FROM history")
            db.commit()
        with self.assertRaises(ValueError):
            export_history(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_existing_destination(self):
        self.legacy([])
        self.output.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            export_history(self.source, self.output)
        self.assertEqual(self.output.read_bytes(), b"keep")

    def forked(self):
        repo = SQLiteTimelineRepository(self.source)
        runtime = SessionTimelineRuntime(repo, repo)
        checkpoint = runtime.timeline.checkpoint({"world": {"lives": 3}}, key="save")
        runtime.restore(checkpoint.event_id)
        return runtime, self.export().to_document().to_dict()

    def test_persisted_selection_and_return_to_root(self):
        runtime, doc = self.forked()
        child = runtime.selection.branch_id
        root = doc["root_branch_id"]
        self.assertNotEqual(child, root)
        for value in (child, root, doc["session_id"]):
            self.assertRegex(value, "^[0-9a-f]{32}$")
        runtime.repository.select("other", root, expected=None)
        doc["branches"].reverse()
        self.assertEqual(selected_branch(self.source, doc), child)
        runtime.activate(root)
        self.assertEqual(selected_branch(self.source, doc), root)

    def test_invalid_selection(self):
        _, doc = self.forked()
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("UPDATE timeline_workspace SET branch_id='unknown'")
            db.commit()
            with self.assertRaisesRegex(ValueError, "invalid_desktop_selection"):
                selected_branch(self.source, doc)
            db.execute("DELETE FROM timeline_workspace")
            db.commit()
            with self.assertRaisesRegex(ValueError, "ambiguous_desktop_selection"):
                selected_branch(self.source, doc)
            db.execute("DROP TABLE timeline_workspace")
            db.commit()
            with self.assertRaisesRegex(ValueError, "missing_branch_selection"):
                selected_branch(self.source, doc)

    def test_pending_switch(self):
        _, doc = self.forked()
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("CREATE TABLE timeline_pending_restores(workspace TEXT)")
            db.execute("INSERT INTO timeline_pending_restores VALUES ('desktop')")
            db.commit()
            with self.assertRaisesRegex(ValueError, "pending_desktop_restore"):
                selected_branch(self.source, doc)
            db.execute("DELETE FROM timeline_pending_restores")
            db.execute("CREATE TABLE timeline_unity_operations(workspace TEXT, pending INTEGER)")
            db.execute("INSERT INTO timeline_unity_operations VALUES ('desktop', 1)")
            db.commit()
            with self.assertRaisesRegex(ValueError, "pending_unity_transition"):
                selected_branch(self.source, doc)

    def test_mismatched_archive(self):
        runtime, doc = self.forked()
        doc["branches"].append(doc["branches"][0])
        with self.assertRaisesRegex(ValueError, "duplicate_archive_branch"):
            selected_branch(self.source, doc)
        doc["branches"].pop()
        runtime.timeline.checkpoint({"world": {}}, key="later")
        with self.assertRaisesRegex(ValueError, "archive_branch_mismatch"):
            selected_branch(self.source, doc)

    def multiple(self):
        repo = SQLiteTimelineRepository(self.source)
        repo.create_session("../archived", "old")
        repo.select("desktop", "old", expected=None)
        runtime = SessionTimelineRuntime(repo, repo)
        for label in ("past", "current"):
            if label == "current":
                runtime.start_session(session_id="world", branch_id="main")
            ConversationTimeline(runtime).record_message(
                {"message_id": "same", "content": label}, ["Kind"], actor_id="Kind")
            knowledge = {"characters": {"Kind": {"variables": {"name": label},
                                                 "memories": [{"content": label}]}}}
            checkpoint = runtime.timeline.checkpoint({
                "participants": {"character_store": {"version": 1, "state": knowledge}}
            }, key="save")
        repo.create_session("empty", "empty-root")
        repo.select("other", "empty-root", expected=None)
        return runtime, checkpoint.event_id

    def test_all_sessions_and_active_fork(self):
        runtime, checkpoint = self.multiple()
        runtime.restore(checkpoint)
        before = self.source.read_bytes()
        directory = self.root / "transfer"
        primary, branch, others = export_sessions(self.source, directory)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(branch, runtime.selection.branch_id)
        self.assertEqual(len(others), 2)
        self.assertEqual(set(directory.iterdir()), {primary, *others})
        self.assertEqual(json.loads(primary.read_bytes())["session_id"], "world")
        restored = SQLiteTimelineRepository(self.root / "restored.db")
        for path, session in zip([primary, *others], ["world", "../archived", "empty"], strict=True):
            document = JsonDocument.parse(path.read_text("utf-8"))
            self.assertEqual(document, runtime.repository.export_session(session).to_document())
            restored.import_session(SessionArchive.from_document(document))
            self.assertEqual(restored.export_session(session).to_document(), document)
        self.assertNotIn("past", primary.read_text("utf-8"))
        self.assertNotIn("current", others[0].read_text("utf-8"))

    def test_active_single_branch_among_sessions(self):
        runtime, _ = self.multiple()
        runtime.activate("old")
        primary, branch, others = export_sessions(self.source, self.root / "transfer")
        self.assertIsNone(branch)
        self.assertEqual(json.loads(primary.read_bytes())["session_id"], "../archived")
        self.assertEqual(len(others), 2)

    def test_missing_multi_session_selection(self):
        self.multiple()
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("DELETE FROM timeline_workspace WHERE workspace='desktop'")
            db.commit()
        with self.assertRaisesRegex(ValueError, "ambiguous_desktop_selection"):
            export_sessions(self.source, self.root / "transfer")
        self.assertFalse((self.root / "transfer").exists())

    def test_partial_exports_removed_on_collision(self):
        self.multiple()
        directory = self.root / "transfer"
        directory.mkdir()
        existing = directory / "session-0002.json"
        existing.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            export_sessions(self.source, directory)
        self.assertEqual(list(directory.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_sessions_legacy_compatibility(self):
        self.legacy([("Kind", "a", "assistant", "Привет", 1, 0, None)])
        original = self.export()
        primary, branch, others = export_sessions(self.source, self.root / "transfer")
        self.assertEqual((branch, others), (None, []))
        self.assertEqual(original.to_document(), JsonDocument.parse(primary.read_text("utf-8")))
