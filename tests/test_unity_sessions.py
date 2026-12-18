from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.app_paths import request_context_snapshot_path
from core.state_barrier import StateUnavailable
from domain.timeline import CausalLink, CausalRelation, EventKind, JsonDocument, TimelineConflict, InvalidTimelineOperation
from services.session_timeline import SessionTimeline
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.restoration import SQLiteRestorationJournal
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services.timeline_runtime import SessionTimelineRuntime
from services.session_restoration import SessionRestoration
from services.unity_sessions import UnitySessions


class Cell:
    key, version = "state", 1
    value = "original"
    def paused(self): return nullcontext()
    def capture(self): return JsonDocument({"value": self.value})
    def initial_state(self): return JsonDocument({"value": "pristine"})
    def validate(self, state):
        if set(state.to_dict()) != {"value"}: raise ValueError("Invalid cell")
    def apply(self, state, *, branch_id):
        self.value = state.to_dict()["value"]
        if self.value in getattr(self, "fail_values", set()):
            raise RuntimeError("Injected participant failure")


class UnitySessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "world.db"
        self.cell = Cell()
        self.restart()

    def restart(self):
        repo = SQLiteTimelineRepository(self.path)
        self.runtime = SessionTimelineRuntime(repo, repo)
        restoration = SessionRestoration(self.runtime, (self.cell,),
            SQLiteRestorationJournal(lambda: sqlite3.connect(self.path)))
        restoration.recover()
        self.store = SQLiteUnitySessions(lambda: sqlite3.connect(self.path))
        self.service = UnitySessions(restoration, self.store)

    def call(self, command, **values):
        with self.runtime.state.bind(self.runtime.state.current_ticket()):
            return self.service.handle(dict(protocol_version=1, command=command, **values))

    def prepare(self, identity, kind="checkpoint", **values):
        snapshot = values.pop("snapshot", dict(
            snapshot_id="world_" + identity, sha256="a" * 64, version=1, scene="CappieHouse"))
        return self.call("prepare", operation_id=identity, kind=kind, snapshot=snapshot,
                         expected_branch_id=self.runtime.selection.branch_id, **values)

    def finish(self, identity):
        operation = self.call("commit", operation_id=identity)
        self.call("ack", operation_id=identity)
        return operation

    def prepare_hardcore(self, identity, **values):
        return self.prepare(identity, "hardcore_new", **values, initial_world={
            "snapshot_id": "initial_" + identity,
            "sha256": sha256(("pristine:" + identity).encode()).hexdigest(),
            "version": 1, "scene": "CappieHouse",
        })

    def menu_source(self, operation_id, snapshot=None):
        branch = self.runtime.timeline.branch
        if snapshot is None:
            snapshot = self.store.checkpoints(branch.branch_id)[0]["snapshot"]
        return dict(snapshot=snapshot, source_kind="confirmed_menu_archive",
                    source_operation_id=operation_id, expected_source_session_id=branch.session_id)

    def test_confirmed_menu_archive_reuses_ack_without_appending_to_source(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "Sandbox data on disk"
        self.prepare("save-from-game")
        self.finish("save-from-game")
        archived = self.store.checkpoints(sandbox.branch_id)[0]
        head = self.runtime.repository.get_branch(sandbox.branch_id).head_sequence
        request = self.menu_source("save-from-game")
        first = self.prepare_hardcore("iron-menu", **request)
        self.assertEqual(first["source"], archived)
        self.assertEqual(first["state"], "prepared")
        self.assertEqual(self.runtime.timeline.branch.head_sequence, head)
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.restart()
        self.assertEqual(self.prepare_hardcore("iron-menu", **request), first)
        hardcore = self.finish("iron-menu")
        self.assertEqual(self.cell.value, "pristine")
        self.assertEqual(self.runtime.repository.get_branch(sandbox.branch_id).head_sequence, head)
        self.assertEqual(self.store.checkpoints(sandbox.branch_id), [archived])
        self.assertEqual(self.runtime.selection.branch_id, hardcore["target_branch_id"])

        # A newly-created run only embeds the descriptor in the ACK; the
        # validated checkpoint must derive from that same operation.
        self.prepare("leave-from-menu", "resume", target_branch_id=sandbox.branch_id,
                     **self.menu_source("iron-menu"))
        self.finish("leave-from-menu")
        self.assertEqual(self.cell.value, "Sandbox data on disk")

    def test_confirmed_menu_archive_rejects_stale_unacked_and_wrong_identity(self):
        self.prepare("first")
        self.finish("first")
        old = self.store.checkpoints(self.runtime.selection.branch_id)[0]["snapshot"]
        self.prepare("second")
        self.finish("second")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("stale", **self.menu_source("first", old))
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("wrong-ack", **self.menu_source("first"))
        wrong_run = dict(self.menu_source("second"), expected_source_session_id="another-session")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("wrong-run", **wrong_run)
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("legacy-import", legacy_save_id="default", **self.menu_source("second"))
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("event-injection", runtime_events={"Kind": ["Injected"]}, **self.menu_source("second"))

        self.prepare("yet-unacked")
        self.call("commit", operation_id="yet-unacked")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("unack", **self.menu_source("yet-unacked"))
        self.call("ack", operation_id="yet-unacked")
        self.assertEqual(self.prepare_hardcore("after-ack", **self.menu_source("yet-unacked"))["state"], "prepared")

    def test_confirmed_menu_archive_preserves_later_events_and_python_only_changes(self):
        self.prepare("checkpoint")
        self.finish("checkpoint")
        request = self.menu_source("checkpoint")
        self.cell.value = "unsaved Python participant"
        with self.assertRaisesRegex(InvalidTimelineOperation, "differs from current Python state"):
            self.prepare_hardcore("changed-participant", **request)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)
        self.assertEqual(self.cell.value, "unsaved Python participant")
        self.cell.value = "original"
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "later fact"}, key="later-fact")
        with self.assertRaisesRegex(InvalidTimelineOperation, "precedes later source events"):
            self.prepare_hardcore("newer-event", **request)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)

    def test_unopened_sandbox_menu_is_a_marker_preserving_python_source(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "Existing Python-only Sandbox data"
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "Python-only fact"}, key="before")
        marker = {"snapshot_id": "unopened", "sha256": sha256(b"unopened sandbox marker").hexdigest(),
                  "version": 1, "scene": "SceneMenu"}
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("untyped-menu", snapshot=marker)
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("unknown-session", snapshot=marker, source_kind="unopened_sandbox")
        self.prepare_hardcore("from-unopened", snapshot=marker, source_kind="unopened_sandbox",
                              expected_source_session_id=sandbox.session_id)
        self.assertEqual(self.store.checkpoints(sandbox.branch_id)[0]["snapshot"], marker)
        self.assertIsNone(self.store.legacy_save_id_for_branch(sandbox.branch_id))
        self.finish("from-unopened")
        self.assertEqual(self.cell.value, "pristine")
        to_menu = self.prepare("back-from-hc", "resume", target_branch_id=sandbox.branch_id,
                               **self.menu_source("from-unopened"))
        self.assertEqual(to_menu["target"]["snapshot"]["scene"], "SceneMenu")
        self.finish("back-from-hc")
        self.assertEqual(self.cell.value, "Existing Python-only Sandbox data")
        self.assertEqual(self.runtime.selection.branch_id, sandbox.branch_id)
        self.assertTrue(any(event.kind is EventKind.SESSION_NOTE for event in self.runtime.timeline.events()))

    def test_unopened_marker_cannot_replace_any_legacy_binding_or_joint_artifact(self):
        branch = self.runtime.selection.branch_id
        marker = {"snapshot_id": "unopened", "sha256": "a" * 64, "version": 1, "scene": "SceneMenu"}
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("wrong-scene", snapshot=dict(marker, scene="KindHouse"), source_kind="unopened_sandbox")
        self.store.bind_legacy("non-default-legacy", branch)
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("legacy-already-bound", snapshot=marker, source_kind="unopened_sandbox")
        self.assertIsNone(self.store.pending("desktop"))

    def test_ironman_initializes_from_pristine_state_and_preserves_sandbox_across_roundtrip(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "private sandbox only"
        operation = self.prepare_hardcore("iron-start")
        self.assertNotEqual(operation["target"]["snapshot"], operation["source_snapshot"])
        self.assertEqual(self.cell.value, "private sandbox only", "Preparing must not clear current state")
        self.restart()
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        self.assertEqual(self.cell.value, "pristine")
        self.assertNotEqual(hardcore, sandbox)
        self.assertEqual(self.store.open_hardcore("desktop"), run["target_session_id"])
        catalog = {row["branch_id"]: row for row in self.call("catalog")["branches"]}
        self.assertEqual(catalog[sandbox]["game_mode"], "sandbox")
        self.assertEqual(catalog[hardcore]["game_mode"], "hardcore")

        self.cell.value = "private ironman only"
        self.prepare("iron-exit", "resume", target_branch_id=sandbox)
        self.finish("iron-exit")
        self.assertEqual(self.cell.value, "private sandbox only")
        self.cell.value = "sandbox progressed"
        self.prepare("iron-back", "resume", target_branch_id=hardcore)
        self.finish("iron-back")
        self.assertEqual(self.cell.value, "private ironman only")
        self.assertEqual(self.runtime.selection.branch_id, hardcore)

    def test_sandbox_selection_activates_existing_branch_at_later_head_and_preserves_progress(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "sandbox saved"
        self.prepare("sandbox-save")
        self.finish("sandbox-save")
        self.prepare_hardcore("iron-start", **self.menu_source("sandbox-save"))
        hardcore = self.finish("iron-start")["target_branch_id"]

        later = SessionTimeline(self.runtime.repository, sandbox.branch_id).publish(
            EventKind.SESSION_NOTE, {"content": "later Sandbox history"}, key="desktop-later",
        )
        self.cell.value = "hardcore saved"
        self.prepare("hardcore-save")
        self.finish("hardcore-save")
        hardcore_head = self.runtime.repository.get_branch(hardcore).head_sequence

        selected = self.prepare("select-sandbox", "select_branch", target_branch_id=sandbox.branch_id,
                                expected_target_session_id=sandbox.session_id, **self.menu_source("hardcore-save"))
        self.assertEqual(selected["selection_style"], "existing_branch")
        self.assertEqual(selected["unity_world"], "preserve")
        self.assertEqual(self.runtime.selection.branch_id, hardcore)
        self.assertEqual(self.cell.value, "hardcore saved")
        self.finish("select-sandbox")
        self.assertEqual(self.runtime.selection.branch_id, sandbox.branch_id)
        self.assertEqual(self.cell.value, "sandbox saved")
        self.assertEqual(self.runtime.timeline.branch.head_sequence, later.sequence)
        self.assertEqual(self.runtime.repository.get_branch(hardcore).head_sequence, hardcore_head)

        self.cell.value = "sandbox progressed again"
        self.prepare("sandbox-progress")
        self.finish("sandbox-progress")
        self.prepare("return-hardcore", "resume", target_branch_id=hardcore)
        self.finish("return-hardcore")
        self.assertEqual(self.cell.value, "hardcore saved")
        self.assertEqual(self.runtime.selection.branch_id, hardcore)

        self.prepare("select-progressed-sandbox", "select_branch", target_branch_id=sandbox.branch_id,
                     expected_target_session_id=sandbox.session_id, **self.menu_source("return-hardcore"))
        self.finish("select-progressed-sandbox")
        self.assertEqual(self.cell.value, "sandbox progressed again")
        self.assertEqual(self.runtime.selection.branch_id, sandbox.branch_id)

    def test_legacy_confirmed_menu_resume_to_sandbox_is_upgraded_to_branch_selection(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "sandbox state"
        self.prepare("sandbox-save")
        self.finish("sandbox-save")
        self.prepare_hardcore("iron-start", **self.menu_source("sandbox-save"))
        self.finish("iron-start")
        self.cell.value = "hardcore state"
        self.prepare("hardcore-save")
        self.finish("hardcore-save")
        later = SessionTimeline(self.runtime.repository, sandbox.branch_id).publish(
            EventKind.SESSION_NOTE, {"content": "history after old checkpoint"}, key="desktop-legacy",
        )
        legacy = self.prepare("legacy-to-sandbox", "resume", target_branch_id=sandbox.branch_id,
                              **self.menu_source("hardcore-save"))
        self.assertEqual(legacy["kind"], "resume")
        self.assertNotIn("selection_style", legacy)

        self.restart()
        committed = self.finish("legacy-to-sandbox")
        self.assertEqual(committed["selection_style"], "existing_branch")
        self.assertEqual(committed["unity_world"], "preserve")
        self.assertEqual(self.runtime.selection.branch_id, sandbox.branch_id)
        self.assertEqual(self.cell.value, "sandbox state")
        self.assertEqual(self.runtime.timeline.branch.head_sequence, later.sequence)

    def test_sandbox_selection_keeps_later_presence_changes(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "sandbox state"
        self.prepare("sandbox-save")
        self.finish("sandbox-save")
        self.prepare_hardcore("iron-start", **self.menu_source("sandbox-save"))
        hardcore = self.finish("iron-start")["target_branch_id"]
        self.cell.value = "hardcore state"
        self.prepare("hardcore-save")
        self.finish("hardcore-save")
        SessionTimeline(self.runtime.repository, sandbox.branch_id).join("A", key="later-join")

        self.prepare("select-current", "select_branch", target_branch_id=sandbox.branch_id,
                     expected_target_session_id=sandbox.session_id, **self.menu_source("hardcore-save"))
        self.finish("select-current")
        self.assertIn("A", self.runtime.timeline.present())
        self.assertEqual(self.cell.value, "sandbox state")
        self.assertNotEqual(self.runtime.selection.branch_id, hardcore)

    def test_sandbox_selection_preserves_exact_hardcore_actors_and_later_overlays(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "sandbox state"
        self.prepare("sandbox-save")
        self.finish("sandbox-save")
        self.prepare_hardcore("iron-start", **self.menu_source("sandbox-save"))
        run = self.finish("iron-start")
        hardcore, session = run["target_branch_id"], run["target_session_id"]
        self.cell.value = "hardcore state"
        self.prepare("hardcore-save")
        self.finish("hardcore-save")
        actor = self.service.bind_actor_memory(session, hardcore, "exact_a", "Kind")
        exact = self.runtime.timeline.publish(
            EventKind.CHARACTER_MESSAGE, {"content": "later exact memory"}, actor_id=actor.owner_id,
            observers=(actor.owner_id,), key="exact-later-memory",
        )
        hardcore_head = self.runtime.timeline.branch.head_sequence

        self.prepare("select-sandbox", "select_branch", target_branch_id=sandbox,
                     expected_target_session_id=self.runtime.repository.get_branch(sandbox).session_id,
                     **self.menu_source("hardcore-save"))
        self.finish("select-sandbox")
        self.assertEqual(self.cell.value, "sandbox state")
        self.assertEqual(self.store.actor_memory(session, "exact_a")["epoch"], actor.epoch)
        self.assertEqual(self.runtime.repository.get_event(hardcore, exact.event_id).sequence, exact.sequence)

        self.prepare("return-hardcore", "resume", target_branch_id=hardcore)
        self.finish("return-hardcore")
        self.assertEqual(self.runtime.selection.branch_id, hardcore)
        self.assertEqual(self.cell.value, "hardcore state")
        self.assertEqual(self.runtime.timeline.branch.head_sequence, hardcore_head)
        self.assertEqual(self.service.bind_actor_memory(session, hardcore, "exact_a", "Kind"), actor)
        self.assertEqual(self.runtime.repository.get_event(hardcore, exact.event_id), exact)

    def test_ironman_rejects_fork_old_reconnect_and_direct_restore_paths(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        first = self.store.checkpoints(hardcore)[0]
        self.prepare("iron-latest")
        self.finish("iron-latest")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("fork-no", "fork")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("inherit-no", "new_session")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="old-no", expected_branch_id=hardcore,
                      kind="resume", snapshot=first["snapshot"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.restore(first["checkpoint_id"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.restoration.resume_branch(hardcore, first["checkpoint_id"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.start_session(inherit_current=True)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)
        self.assertEqual(self.runtime.selection.branch_id, hardcore)

    def test_ironman_requires_distinct_clean_snapshot_and_one_unfinished_run(self):
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("missing", "hardcore_new")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("not-pristine", "hardcore_new", initial_world={
                "snapshot_id": "world_not-pristine", "sha256": "a" * 64, "version": 1, "scene": "CappieHouse",
            })
        original = self.runtime.selection.branch_id
        self.prepare_hardcore("iron-first")
        keep = self.finish("iron-first")
        self.prepare("iron-switch-out", "resume", target_branch_id=original)
        self.finish("iron-switch-out")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("iron-duplicate")
        self.assertEqual(self.store.open_hardcore("desktop"), keep["target_session_id"])

    def test_failed_ironman_initialization_can_abort_without_reusing_identity(self):
        self.cell.value = "private sandbox"
        self.cell.fail_values = {"pristine"}
        bad = self.prepare_hardcore("iron-failed")
        with self.assertRaises(RuntimeError):
            self.call("commit", operation_id="iron-failed")
        self.assertIsNotNone(self.store.hardcore_policy(bad["target_session_id"]))
        self.call("abort", operation_id="iron-failed")
        self.assertIsNone(self.store.open_hardcore("desktop"))
        self.assertEqual(self.cell.value, "private sandbox")
        self.assertEqual(self.store.hardcore_policy(bad["target_session_id"])["ended_event_id"], "aborted:iron-failed")
        self.cell.fail_values = set()
        self.prepare_hardcore("iron-next")
        good = self.finish("iron-next")
        self.assertNotEqual(good["target_session_id"], bad["target_session_id"])

    def test_final_ironman_death_is_durable_and_new_run_has_new_identity(self):
        original = self.runtime.selection.branch_id
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        old_session = run["target_session_id"]
        def end(identity):
            return self.call("hardcore_end", operation_id=identity, expected_branch_id=hardcore, session_id=old_session)
        receipt = end("death-one")
        self.assertEqual(self.store.hardcore_policy(old_session)["ended_event_id"], "death-one")
        self.assertIsNone(self.store.open_hardcore("desktop"))
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.restart()
        scope = self.service.desktop_sandbox_scope("Kind")
        desktop = self.service.desktop_sandbox_runtime(scope)
        self.assertEqual(desktop.capture(character_id="Kind").selection.branch_id, original)
        with desktop.writing() as timeline:
            self.assertEqual(timeline.branch_id, original)
        self.assertEqual(end("death-one"), receipt)
        with self.assertRaises(TimelineConflict):
            end("other-death")
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("resave-dead")
        archive = self.store.checkpoints(hardcore)[0]
        archived_head = self.runtime.timeline.branch.head_sequence
        with self.assertRaises(TimelineConflict):
            self.prepare("made-up-dead-source", "resume", target_branch_id=original)
        self.prepare("iron-exit", "resume", target_branch_id=original, snapshot=archive["snapshot"])
        self.assertEqual(self.store.pending("desktop")["terminal_archive"], archive)
        self.assertEqual(self.runtime.timeline.branch.head_sequence, archived_head)
        self.call("abort", operation_id="iron-exit")
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.prepare_hardcore("iron-second", snapshot=archive["snapshot"])
        new_run = self.finish("iron-second")
        self.assertEqual(self.runtime.repository.get_branch(hardcore).head_sequence, archived_head)
        self.assertEqual(self.store.checkpoints(hardcore)[0], archive)
        self.assertNotEqual(new_run["target_session_id"], old_session)
        self.assertEqual(self.cell.value, "pristine")
        self.runtime.capture()
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("reload-ended", "resume", target_branch_id=hardcore)
        self.assertEqual(end("death-one"), receipt, "Delayed resend must not affect the new game")

    def test_reset_active_hardcore_allows_new_pristine_run_with_direct_preview(self):
        self.service.direct_text_preview = True
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        branch = run["target_branch_id"]
        old_session = run["target_session_id"]
        archive = self.store.checkpoints(branch)[0]
        self.cell.value = "private old state"
        reset = dict(operation_id="hardcore-reset-first", expected_branch_id=branch, session_id=old_session)
        with self.assertRaises(InvalidTimelineOperation):
            self.call("hardcore_reset", **dict(reset, session_id="wrong-session"))
        receipt = self.call("hardcore_reset", **reset)
        catalog = self.call("catalog")
        row = next(row for row in catalog["branches"] if row["branch_id"] == branch)
        self.assertEqual(row["hardcore_reset_id"], receipt["ended_event_id"])
        self.assertTrue(row["game_over"])
        self.assertEqual(self.call("hardcore_readiness")["memory_state"], "ready")
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.prepare_hardcore("iron-next", snapshot=archive["snapshot"])
        new_run = self.finish("iron-next")
        self.assertNotEqual(new_run["target_session_id"], old_session)
        self.assertEqual(self.cell.value, "pristine")
        self.assertEqual(self.call("hardcore_reset", **reset), receipt)
        self.assertEqual(self.store.open_hardcore("desktop"), new_run["target_session_id"])

    def test_reset_inactive_hardcore_preserves_active_sandbox(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "keep this Sandbox"
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        self.prepare("back-to-sandbox", "resume", target_branch_id=sandbox)
        self.finish("back-to-sandbox")
        self.call("hardcore_reset", operation_id="hardcore-reset-inactive",
                  expected_branch_id=run["target_branch_id"], session_id=run["target_session_id"])
        self.assertIsNone(self.store.open_hardcore("desktop"))
        self.assertEqual(self.runtime.selection.branch_id, sandbox)
        self.assertEqual(self.cell.value, "keep this Sandbox")
        self.runtime.capture()
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("resume-reset", "resume", target_branch_id=run["target_branch_id"])

    def test_inactive_hardcore_accepts_exact_death_receipt_without_invalidating_sandbox(self):
        sandbox = self.runtime.selection.branch_id
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        self.prepare("back-to-sandbox", "resume", target_branch_id=sandbox)
        self.finish("back-to-sandbox")
        ticket = self.runtime.state.current_ticket()
        end = dict(operation_id="offline-death", expected_branch_id=run["target_branch_id"],
                   session_id=run["target_session_id"])
        with self.assertRaises(InvalidTimelineOperation):
            self.call("hardcore_end", **dict(end, expected_branch_id=sandbox))
        receipt = self.call("hardcore_end", **end)
        self.assertTrue(self.runtime.state.is_current(ticket))
        self.restart()
        self.assertEqual(self.call("hardcore_end", **end), receipt)
        self.assertIsNone(self.store.open_hardcore("desktop"))
        self.assertEqual(self.runtime.capture().selection.branch_id, sandbox)

    def test_closed_ironman_can_switch_to_sandbox_without_copying_any_closed_state(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "sandbox data"
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        closed = run["target_branch_id"]
        self.cell.value = "private ironman data"
        self.call("hardcore_end", operation_id="death-one", expected_branch_id=closed,
                  session_id=run["target_session_id"])
        archive = self.store.checkpoints(closed)[0]
        archived_head = self.runtime.repository.get_branch(closed).head_sequence

        self.prepare("back-to-sandbox", "resume", target_branch_id=sandbox, snapshot=archive["snapshot"])
        self.restart()
        self.finish("back-to-sandbox")

        self.assertEqual(self.runtime.selection.branch_id, sandbox)
        self.assertEqual(self.cell.value, "sandbox data")
        self.assertEqual(self.runtime.repository.get_branch(closed).head_sequence, archived_head)
        self.assertEqual(self.store.checkpoints(closed), [archive])

    def test_ironman_actor_memory_rotates_exactly_one_of_two_same_template_actors(self):
        sandbox = self.runtime.timeline.branch
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "sandbox private"},
                                      observers=("Kind",), key="sandbox-private")
        with self.assertRaises(InvalidTimelineOperation):
            self.service.bind_actor_memory(sandbox.session_id, sandbox.branch_id, "instance_a", "Kind")
        self.prepare_hardcore("own-ironman")
        run = self.finish("own-ironman")
        session, branch = run["target_session_id"], run["target_branch_id"]
        self.assertEqual(self.call("catalog")["hardcore_actor_identity_version"], 1)
        expected = {"session_id": session, "expected_branch_id": branch, "template_id": "Kind"}
        first = self.call("hardcore_actor_bind", **expected, actor_id="instance_a")
        second = self.call("hardcore_actor_bind", **expected, actor_id="instance_b")
        self.assertEqual(first, {"session_id": session, "branch_id": branch, "template_id": "Kind",
                                 "actor_id": "instance_a", "epoch": 0})
        self.assertEqual(second["actor_id"], "instance_b")
        a = self.service.bind_actor_memory(session, branch, "instance_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "instance_b", "Kind")
        self.assertNotEqual(a.owner_id, b.owner_id)
        self.assertNotIn("Kind", (a.owner_id, b.owner_id))
        with self.assertRaises(TimelineConflict):
            self.service.bind_actor_memory(session, branch, "instance_a", "Cappie")
        with self.assertRaises(TimelineConflict):
            self.service.reset_actor_memory(session, branch, "unknown_actor", "death-unknown")

        shared = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "joint fact"},
                                               observers=(a.owner_id, b.owner_id), key="observed-shared")
        private_a = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "actor a private"},
                                                  observers=(a.owner_id,), key="observed-private-a")
        private_b = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "actor b private"},
                                                  observers=(b.owner_id,), key="observed-private-b")
        old_response = self.runtime.capture(character_id=a.owner_id)
        other_response = self.runtime.capture(character_id=b.owner_id)
        before = self.runtime.repository.context_epoch(branch, a.owner_id)
        receipt = self.service.reset_actor_memory(session, branch, "instance_a", "death-a")
        self.assertEqual(receipt["previous_epoch"], 0)
        self.assertEqual(receipt["epoch"], 1)
        self.assertGreater(self.runtime.repository.context_epoch(branch, a.owner_id), before)
        replacement = self.service.bind_actor_memory(session, branch, "instance_a", "Kind")
        self.assertNotEqual(replacement.owner_id, a.owner_id)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "instance_b", "Kind"), b)

        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(a)
        with self.assertRaises(TimelineConflict), self.runtime.turn_scope(old_response):
            self.fail("A response that captured the old owner must not get to deliver or record")
        self.service.assert_actor_memory(b)
        with self.runtime.turn_scope(other_response):
            self.assertTrue(self.runtime.timeline.knows(b.owner_id, shared.event_id))
            self.assertTrue(self.runtime.timeline.knows(b.owner_id, private_b.event_id))
            self.assertFalse(self.runtime.timeline.knows(b.owner_id, private_a.event_id))

        self.assertFalse(self.runtime.timeline.knows(a.owner_id, shared.event_id))
        self.assertFalse(self.runtime.timeline.knows(replacement.owner_id, shared.event_id))
        self.assertFalse(self.runtime.timeline.knows(replacement.owner_id, private_a.event_id))
        original = SessionTimeline(self.runtime.repository, sandbox.branch_id)
        self.assertEqual([x.event.payload.to_dict()["content"] for x in original.character_view("Kind")],
                         ["sandbox private"])
        self.assertEqual(receipt, self.service.reset_actor_memory(session, branch, "instance_a", "death-a"))
        with self.assertRaises(TimelineConflict):
            self.service.reset_actor_memory(session, branch, "instance_b", "death-a")

    def test_ironman_exact_actor_memory_crash_resume_and_never_switches_a_sandbox_owner(self):
        sandbox = self.runtime.timeline.branch
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        with patch.object(self.store, "complete_actor_death", side_effect=RuntimeError("crash after timeline write")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.service.reset_actor_memory(session, branch, "exact_a", "death-a")
        reset_event = self.runtime.timeline.event(self.runtime.timeline.event_id("ironman-death:death-a"))
        self.restart()
        with self.assertRaises(TimelineConflict):
            self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        self.service.assert_actor_memory(b)
        ack = self.service.reset_actor_memory(session, branch, "exact_a", "death-a")
        self.assertEqual(ack["reset_event_id"], reset_event.event_id)
        self.assertEqual(ack, self.service.reset_actor_memory(session, branch, "exact_a", "death-a"))
        new_a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")

        self.prepare("go-sandbox", "resume", target_branch_id=sandbox.branch_id)
        self.finish("go-sandbox")
        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(new_a)
        with self.assertRaises(InvalidTimelineOperation):
            self.service.reset_actor_memory(sandbox.session_id, sandbox.branch_id, "exact_a", "forged")
        self.assertEqual(ack, self.service.reset_actor_memory(session, branch, "exact_a", "death-a"))
        self.prepare("go-ironman", "resume", target_branch_id=branch)
        self.finish("go-ironman")
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_a", "Kind"), new_a)
        self.assertNotEqual(a.owner_id, new_a.owner_id)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_b", "Kind"), b)

    def test_game_death_wire_acknowledges_exact_unspoken_actor_and_deduplicates_before_revive(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        preexisting = self.service.bind_actor_memory(session, branch, "other_kind", "Kind")
        args = dict(operation_id="actor-death", session_id=session, expected_branch_id=branch,
                    actor_id="never_spoken_kind", template_id="Kind")
        receipt = self.call("hardcore_actor_death", **args)
        self.assertEqual(self.call("catalog")["hardcore_actor_reset_version"], 1)
        self.assertEqual(receipt["session_id"], session)
        self.assertEqual(receipt["branch_id"], branch)
        self.assertEqual(receipt["actor_id"], "never_spoken_kind")
        self.assertEqual(receipt["template_id"], "Kind")
        self.assertEqual(receipt["death_id"], "actor-death")
        self.assertEqual((receipt["previous_epoch"], receipt["epoch"]), (0, 1))
        self.service.assert_actor_memory(preexisting)
        self.restart()
        self.assertEqual(self.call("hardcore_actor_death", **args), receipt)
        with self.assertRaises(TimelineConflict):
            self.call("hardcore_actor_death", **dict(args, actor_id="other_kind"))
        with self.assertRaises(TimelineConflict):
            self.call("hardcore_actor_death", **dict(args, template_id="Crazy"))
        self.assertEqual(self.service.bind_actor_memory(session, branch, "never_spoken_kind", "Kind").epoch, 1)
        self.service.assert_actor_memory(preexisting)

    def test_reconnect_after_exact_pending_death_does_not_restore_its_old_epoch(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        snapshot = self.store.checkpoints(branch)[0]["snapshot"]
        old = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        args = dict(operation_id="actor-death", session_id=session, expected_branch_id=branch,
                    actor_id="exact_a", template_id="Kind")
        with patch.object(self.store, "complete_actor_death", side_effect=RuntimeError("crash after reset event")):
            with self.assertRaises(RuntimeError):
                self.call("hardcore_actor_death", **args)
        self.restart()
        self.call("reconnect", operation_id="reconnect-actor-death", expected_branch_id=branch,
                  kind="resume", snapshot=snapshot)
        self.finish("reconnect-actor-death")
        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(old)
        receipt = self.call("hardcore_actor_death", **args)
        self.assertEqual(receipt["epoch"], 1)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_a", "Kind").epoch, 1)

        self.runtime.timeline.publish(EventKind.CONTEXT_RESET, observers=("Kind",), key="unrelated-reset")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="unproven", expected_branch_id=branch,
                      kind="resume", snapshot=snapshot)

    def test_reconnect_keeps_later_exact_dialogue_and_rejects_an_unbound_recipient(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        snapshot = self.store.checkpoints(branch)[0]["snapshot"]
        actor = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        message = self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": "Persisted reply"},
                                                actor_id=actor.owner_id, observers=(actor.owner_id,), key="exact-reply")
        self.restart()
        self.call("reconnect", operation_id="resume-exact-dialogue", expected_branch_id=branch,
                  kind="resume", snapshot=snapshot)
        self.finish("resume-exact-dialogue")
        self.assertEqual(self.runtime.timeline.event(message.event_id), message)
        self.service.assert_actor_memory(actor)

        active, revision, transcript, roster = self.service.desktop_hardcore_view()
        self.assertTrue(active)
        self.assertEqual((transcript.rows[0].speaker, transcript.rows[0].content), ("Kind", "Persisted reply"))
        self.assertEqual(roster, ((actor.owner_id, "Kind"),))
        self.assertEqual(self.service.desktop_hardcore_view(known_revision=revision), (True, revision, None, roster))

        other = "hc_actor_" + "a" * 64 + "_0"
        self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": "Wrong actor"},
                                      actor_id=other, observers=(other,), key="unknown-owner")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="unproven-actor", expected_branch_id=branch,
                      kind="resume", snapshot=snapshot)

    def test_reconnect_keeps_exact_private_react_prompt_but_rejects_world_events(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        snapshot = self.store.checkpoints(branch)[0]["snapshot"]
        actor = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        timeline = self.runtime.timeline
        payload = {"name": "react", "description": "Private conversation trigger"}
        prompt = timeline.publish(EventKind.UNITY_EVENT, payload,
                                  observers=(actor.owner_id,), key="trigger:reaction")
        self.restart()
        self.call("reconnect", operation_id="resume-exact-react", expected_branch_id=branch,
                  kind="resume", snapshot=snapshot)
        self.finish("resume-exact-react")
        self.assertEqual(self.runtime.timeline.event(prompt.event_id), prompt)

        timeline = self.runtime.timeline
        actual_world = timeline.publish(EventKind.UNITY_EVENT, payload,
                                         observers=(actor.owner_id,), key="world:event:0")
        self.assertFalse(self.service._is_exact_actor_overlay(timeline, actual_world))
        unbound = "hc_actor_" + "a" * 64 + "_0"
        wrong_actor = timeline.publish(EventKind.UNITY_EVENT, payload,
                                        observers=(unbound,), key="trigger:unbound")
        self.assertFalse(self.service._is_exact_actor_overlay(timeline, wrong_actor))
        invalid = timeline.publish(EventKind.UNITY_EVENT, dict(payload, data={"world": True}),
                                   observers=(actor.owner_id,), key="trigger:wrong-shape")
        self.assertFalse(self.service._is_exact_actor_overlay(timeline, invalid))
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="must-not-ignore-world", expected_branch_id=branch,
                      kind="resume", snapshot=snapshot)

    def test_read_only_desktop_perspective_filters_exact_actor_even_for_same_character(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        for actor, content in ((a, "Only A"), (b, "Only B")):
            self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": content},
                                          actor_id=actor.owner_id, observers=(actor.owner_id,), key=content)
        self.runtime.timeline.publish(EventKind.PLAYER_MESSAGE, {"content": "Shared player line"},
                                      actor_id="Player", observers=(a.owner_id, b.owner_id), key="shared-player")

        active, rev, lines, roster = self.service.desktop_hardcore_view(actor_owner=a.owner_id)
        self.assertTrue(active)
        self.assertEqual([x.content for x in lines.rows], ["Only A", "Shared player line"])
        self.assertEqual(roster, ((a.owner_id, "Kind"), (b.owner_id, "Kind")))
        self.assertEqual([x.content for x in self.service.desktop_hardcore_view(
            known_revision=rev, actor_owner=b.owner_id,
        )[2].rows], ["Only B", "Shared player line"])
        self.assertEqual(self.service.desktop_hardcore_view(actor_owner="unknown-exact-owner")[2].rows, ())
        self.assertEqual([x.content for x in self.service.desktop_hardcore_view()[2].rows],
                         ["Only A", "Only B", "Shared player line"])

    def test_desktop_paging_keeps_cursors_exact_and_checks_current_visibility(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        timeline = self.runtime.timeline

        def spoken(actor, text):
            timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": text},
                             actor_id=actor.owner_id, observers=(actor.owner_id,), key=text)

        spoken(a, "A1")
        spoken(b, "B1")
        shared = timeline.publish(EventKind.PLAYER_MESSAGE, {"content": "Shared"},
                                  actor_id="Player", observers=(a.owner_id, b.owner_id), key="shared")
        spoken(a, "A2")
        spoken(b, "B2")
        with patch.object(self.runtime.history_queries, "messages",
                          side_effect=AssertionError("Paging must not materialize the full transcript")):
            def page(cursor=None, owner=""):
                return self.service.desktop_hardcore_view(cursor=cursor, actor_owner=owner, page_size=2)[2]

            def text(result):
                return [row.content for row in result.rows]

            newest = page()
            self.assertEqual(text(newest), ["A2", "B2"])
            older = page(newest.older)
            self.assertEqual(text(older), ["B1", "Shared"])
            self.assertEqual(text(page(older.older)), ["A1"])
            self.assertIsNone(page(older.older).older)

            spoken(a, "A3")
            self.assertEqual(text(page(newest.older)), ["B1", "Shared"])
            timeline.publish(EventKind.MESSAGE_HIDDEN, {"event_ids": [shared.event_id]},
                             observers=(a.owner_id, b.owner_id), key="hide-shared")
            self.assertEqual(text(page(newest.older)), ["A1", "B1"])
            exact_b = page(newest.older, b.owner_id)
            self.assertEqual(text(exact_b), ["B1", "B2"])
            self.assertIsNone(exact_b.cursor)
            wrong_session = page(replace(newest.older, session_id="elsewhere"))
            self.assertEqual(text(wrong_session), ["B2", "A3"])
            self.assertIsNone(wrong_session.cursor)

            self.service.reset_actor_memory(session, branch, "exact_b", "expire-b", "Kind")
            after_reset = page(newest.older)
            self.assertEqual(text(after_reset), ["A2", "A3"])
            self.assertIsNone(after_reset.cursor)
            self.assertEqual(text(page(owner=b.owner_id)), [])

    def test_desktop_reply_details_use_only_the_exact_saved_turn(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        timeline = self.runtime.timeline
        player = timeline.publish(
            EventKind.PLAYER_MESSAGE, {"content": [{"type": "meta", "text": "PRIVATE"},
                                                    {"type": "text", "text": "Exact player line"}]},
            actor_id="Player", observers=(a.owner_id,), key="exact-input",
        )
        reaction = timeline.publish(
            EventKind.UNITY_EVENT, {"description": "PRIVATE raw preview"},
            observers=(a.owner_id,), key="exact-react",
        )
        def add_reply(actor, key, trigger=None, relation=CausalRelation.REPLY_TO, structured=None):
            content = f"Reply {key}"
            message = {"context_world": {"branch_id": branch, "through": timeline.branch.head_sequence},
                       "thinking": "PRIVATE reasoning", "context_snapshot_id": "PRIVATE dump"}
            if structured is not None:
                message["structured_data"] = structured
            return timeline.publish(
                EventKind.CHARACTER_MESSAGE, {"content": content, "message": message},
                actor_id=actor.owner_id, observers=(actor.owner_id,),
                links=(CausalLink(relation, trigger.event_id),) if trigger else (),
                key=key,
            )
        a_reply = add_reply(a, "one", player)
        b_reply = add_reply(b, "two")
        reacted = add_reply(a, "reacted", reaction, CausalRelation.REACT_TO, {
            "_raw_json": "PRIVATE raw structured", "segments": [{"intents": [
                {"type": "actor.reload", "payload": {"hidden": "PRIVATE arguments"}}
            ]}],
        })
        lines = self.service.desktop_hardcore_view()[2].rows
        refs = {row.reply.event_id: row.reply for row in lines if row.reply}
        player_row = next(row for row in lines if row.speaker == "Player")
        self.assertIsNone(player_row.reply)
        self.assertEqual(player_row.content, "Exact player line")
        a_ref = refs[a_reply.event_id]
        b_ref = refs[b_reply.event_id]
        result = self.service.desktop_hardcore_reply_details(a_ref)
        self.assertEqual(result["response"], "Reply one")
        self.assertEqual(result["player_message"], "Exact player line")
        self.assertNotIn("PRIVATE", str(result))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(b_ref))
        reaction_result = self.service.desktop_hardcore_reply_details(refs[reacted.event_id])
        self.assertEqual(reaction_result["player_message"], "")
        self.assertEqual(reaction_result["game_intents"], ("actor.reload",))
        self.assertNotIn("PRIVATE", str(reaction_result))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(replace(a_ref, event_id=b_ref.event_id)))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(replace(a_ref, owner_id=b.owner_id)))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(replace(a_ref, session_id="different")))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(replace(a_ref, branch_id="different")))
        self.assertIsNone(self.service.desktop_hardcore_reply_details(a_ref, actor_owner=b.owner_id))
        timeline.publish(EventKind.MESSAGE_HIDDEN, {"event_ids": [player.event_id]},
                         observers=(a.owner_id,), key="hide-exact-input")
        self.assertIsNone(self.service.desktop_hardcore_reply_details(a_ref))
        self.assertIsNotNone(self.service.desktop_hardcore_reply_details(refs[reacted.event_id]))
        self.service.reset_actor_memory(session, branch, "exact_a", "replace-a", "Kind")
        self.assertIsNone(self.service.desktop_hardcore_reply_details(refs[reacted.event_id]))

    def test_desktop_reply_snapshot_is_scoped_to_the_current_memory_owner(self):
        from handlers.chat_handler import _save_last_request_context
        from types import SimpleNamespace

        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        snapshot_id = "hc_ctx_" + "a" * 32
        timeline = self.runtime.timeline
        reply = timeline.publish(
            EventKind.CHARACTER_MESSAGE,
            {"content": "Answer", "message": {"context_snapshot_id": snapshot_id}},
            actor_id=a.owner_id, observers=(a.owner_id,), key="reply-with-context",
        )
        ref = next(row.reply for row in self.service.desktop_hardcore_view()[2].rows
                   if row.reply and row.reply.event_id == reply.event_id)
        with patch.dict("os.environ", {"NEUROMITA_BASE_DIR": self.temp.name}):
            fallback = Path(self.temp.name) / "SavedMessages" / "last_request_context.json"
            fallback.parent.mkdir()
            fallback.write_text("sandbox", encoding="utf-8")
            messages = [{"role": "user", "content": "Exact input"}]
            request = SimpleNamespace(messages=messages, extra={
                "context_snapshot_id": snapshot_id,
                "hardcore_context_scope": (session, branch, a.owner_id),
            })
            _save_last_request_context(request, character_name="Kind")
            result = self.service.desktop_hardcore_reply_details(ref)
            self.assertEqual(result["messages"], messages)
            self.assertEqual(fallback.read_text(encoding="utf-8"), "sandbox")
            path = request_context_snapshot_path(snapshot_id, hardcore=True)
            data = json.loads(path.read_text(encoding="utf-8"))
            data["hardcore_scope"] = [session, branch, b.owner_id]
            path.write_text(json.dumps(data), encoding="utf-8")
            self.assertNotIn("messages", self.service.desktop_hardcore_reply_details(ref))
            _save_last_request_context(request)
            self.service.reset_actor_memory(session, branch, "exact_a", "replace-a", "Kind")
            self.assertIsNone(self.service.desktop_hardcore_reply_details(ref))

    def test_retired_react_epoch_cannot_open_an_already_loaded_context(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from controllers.gui import chat_panel_view_model as panel_vm
        from handlers.chat_handler import _save_last_request_context
        from ui.widgets.chat_panel_presentation import ChatHardcoreReplyContextLoaded, ChatPanelState

        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "kind_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "kind_b", "Kind")
        timeline = self.runtime.timeline

        def publish_reaction(actor, key, character):
            cause = timeline.publish(
                EventKind.UNITY_EVENT, {"description": f"Scoped witness {key}"},
                observers=(actor.owner_id,), key=f"{key}-react",
            )
            snapshot_id = "hc_ctx_" + character * 32
            marker = f"Model context only for {key}"
            request = SimpleNamespace(messages=[{"role": "system", "content": marker}], extra={
                "context_snapshot_id": snapshot_id,
                "hardcore_context_scope": (session, branch, actor.owner_id),
            })
            with patch("handlers.chat_handler._compute_token_usage", return_value={}):
                _save_last_request_context(request, character_name="Kind")
            reply = timeline.publish(
                EventKind.CHARACTER_MESSAGE,
                {"content": f"Scoped answer {key}", "message": {"context_snapshot_id": snapshot_id}},
                actor_id=actor.owner_id, observers=(actor.owner_id,),
                links=(CausalLink(CausalRelation.REACT_TO, cause.event_id),), key=f"{key}-reply",
            )
            return reply.event_id, marker

        with patch.dict("os.environ", {"NEUROMITA_BASE_DIR": self.temp.name}):
            a_reply, a_marker = publish_reaction(a, "old-a", "a")
            b_reply, b_marker = publish_reaction(b, "peer-b", "b")
            rows = self.service.desktop_hardcore_view(transcript=True)[2].rows
            refs = {row.reply.event_id: row.reply for row in rows if row.reply}
            jobs = []
            model = SimpleNamespace(
                state=ChatPanelState(hardcore_active=True,
                                     hardcore_transcript=rows),
                run_latest=lambda _name, worker, apply, _error: jobs.append((worker, apply)),
                emit_effect=Mock(),
            )
            registry = SimpleNamespace(get_optional=lambda cls: self.service if cls is UnitySessions else None)
            with (patch.object(panel_vm, "services", return_value=registry),
                  patch.object(panel_vm, "desktop_hardcore_selected", return_value=True)):
                panel_vm.ChatPanelViewModel._open_hardcore_reply_context(model, refs[a_reply])
                worker, apply = jobs.pop()
                read = worker()
                self.assertIn(a_marker, str(read["messages"]))
                self.assertNotIn(b_marker, str(read))

                # Pause the worker-to-UI callback here, before the next panel
                # poll. The bubble/reference is still present in the UI cache.
                self.service.reset_actor_memory(session, branch, a.actor_id, "a-death", a.template_id)
                revived = self.service.bind_actor_memory(session, branch, a.actor_id, a.template_id)
                self.assertEqual(revived.epoch, a.epoch + 1)
                self.assertEqual(self.service.bind_actor_memory(session, branch, b.actor_id, b.template_id), b)
                self.assertTrue(any(row.reply == refs[a_reply] for row in model.state.hardcore_transcript))
                self.assertIsNone(self.service.desktop_hardcore_reply_details(refs[a_reply], transcript=True))
                apply(read)
                model.emit_effect.assert_not_called()

                panel_vm.ChatPanelViewModel._open_hardcore_reply_context(model, refs[b_reply])
                worker, apply = jobs.pop()
                apply(worker())
                model.emit_effect.assert_called_once()
                effect = model.emit_effect.call_args.args[0]
                self.assertIsInstance(effect, ChatHardcoreReplyContextLoaded)
                self.assertIn(b_marker, str(effect.data["messages"]))
                self.assertNotIn(a_marker, str(effect.data))


    def test_direct_preview_only_reports_exact_text_and_admits_without_provider_evidence(self):
        normal = self.call("hardcore_readiness")
        self.assertIs(normal["capabilities"]["exact_single_owner_text_preview"], False)
        self.assertEqual(normal["memory_state"], "unknown")
        self.service.direct_text_preview = True
        preview = self.call("hardcore_readiness")
        self.assertIs(preview["capabilities"]["exact_single_owner_text_preview"], True)
        self.assertIs(preview["capabilities"]["exact_player_gameplay"], True)
        for capability in ("exact_dialogue", "exact_rag", "exact_tts"):
            self.assertIs(preview["capabilities"][capability], False)
        self.assertEqual(preview["memory_state"], "ready")
        self.assertEqual(preview["provider"]["state"], "unknown")
        self.prepare_hardcore("without-provider-proof")
        pending = self.call("hardcore_readiness")
        self.assertEqual(pending["memory_state"], "unknown")
        self.assertTrue(pending["critical_pending"])
        run = self.finish("without-provider-proof")
        now = self.call("hardcore_readiness")
        self.assertEqual(now["active_session_id"], run["target_session_id"])
        self.assertEqual(now["memory_state"], "ready")

    def test_readiness_contract_tracks_active_scope_and_unfinished_actor_reset(self):
        initial = self.call("hardcore_readiness")
        self.assertEqual(initial["active_mode"], "sandbox")
        self.assertIs(initial["capabilities"]["exact_dialogue"], False)
        self.assertIs(initial["capabilities"]["exact_rag"], False)
        self.assertIs(initial["capabilities"]["exact_tts"], False)
        self.assertEqual(initial["provider"]["state"], "unknown")
        self.prepare_hardcore("iron-start")
        self.assertTrue(self.call("hardcore_readiness")["critical_pending"])
        run = self.finish("iron-start")
        branch, session = run["target_branch_id"], run["target_session_id"]
        self.assertFalse(self.call("hardcore_readiness")["critical_pending"])
        self.assertEqual(self.call("hardcore_readiness")["active_session_id"], session)
        self.service.bind_actor_memory(session, branch, "kind_a", "Kind")
        self.store.prepare_actor_death(session, "kind_a", "death_id")
        self.restart()
        self.assertTrue(self.call("hardcore_readiness")["critical_pending"])
        self.call("hardcore_actor_death", operation_id="death_id", expected_branch_id=branch,
                  session_id=session, actor_id="kind_a", template_id="Kind")
        recovered = self.call("hardcore_readiness")
        self.assertFalse(recovered["critical_pending"])
        self.assertEqual(recovered["active_branch_id"], branch)
        self.assertEqual(recovered["active_session_id"], session)

    def test_checkpoint_suspends_admission_until_ack(self):
        self.prepare("save", legacy_save_id="default")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("commit", operation_id="save")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("ack", operation_id="save")
        self.runtime.capture()
        self.assertEqual(self.call("catalog")["branches"][0]["session_name"], "Песочница")

    def test_repeated_fork_resume_a_b_a_preserves_branch_identity_and_state(self):
        root = self.runtime.selection.branch_id
        self.prepare("fork", "fork", name="Другой мир")
        child = self.finish("fork")["target_branch_id"]
        self.cell.value = "child"
        self.prepare("to-root", "resume", target_branch_id=root)
        self.finish("to-root")
        self.assertEqual(self.cell.value, "original")
        self.cell.value = "root"
        self.prepare("to-child", "resume", target_branch_id=child)
        self.finish("to-child")
        self.assertEqual(self.cell.value, "child")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_restart_after_prepare_keeps_admission_closed_and_can_abort(self):
        self.prepare("save")
        self.restart()
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("abort", operation_id="save")
        self.runtime.capture()

    def test_restart_after_python_commit_reconciles_without_second_fork(self):
        self.prepare("fork", "fork")
        committed = self.call("commit", operation_id="fork")
        self.restart()
        self.assertEqual(self.call("status", operation_id="fork")["state"], "committed")
        self.assertEqual(self.call("commit", operation_id="fork"), committed)
        self.call("ack", operation_id="fork")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_receipt_rejects_changed_snapshot_and_parallel_operation(self):
        self.prepare("save")
        with self.assertRaises(TimelineConflict): self.prepare("save", label="different")
        with self.assertRaises(TimelineConflict): self.prepare("other")
        self.finish("save")
        self.assertEqual(self.call("commit", operation_id="save")["state"], "complete")

    def test_reject_corruption_and_unknown_target_before_suspending(self):
        with self.assertRaises(InvalidTimelineOperation):
            self.call("prepare", operation_id="bad", kind="checkpoint", expected_branch_id=self.runtime.selection.branch_id,
                      snapshot=dict(snapshot_id="../escape", sha256="x", version=1, scene="test"))
        with self.assertRaises(InvalidTimelineOperation): self.prepare("bad-target", "resume", target_branch_id="missing")
        self.assertFalse(self.runtime.state.poisoned)
        self.assertIsNone(self.store.pending("desktop"))

    def test_new_session_has_independent_identity_and_keeps_original(self):
        initial = self.runtime.timeline.branch.session_id
        self.prepare("new", "new_session", name="История")
        self.finish("new")
        self.assertNotEqual(self.runtime.timeline.branch.session_id, initial)
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_applied_transition_cannot_be_aborted(self):
        self.prepare("fork", "fork")
        self.call("commit", operation_id="fork")
        with self.assertRaises(TimelineConflict): self.call("abort", operation_id="fork")

    def test_hardcore_reconnect_skips_unchanged_python_state_but_restores_changes(self):
        self.prepare_hardcore("iron-start")
        self.finish("iron-start")
        with patch.object(self.cell, "apply", wraps=self.cell.apply) as apply:
            prepared = self.prepare("iron-save")
            self.finish("iron-save")
            values = dict(expected_branch_id=self.runtime.selection.branch_id,
                          snapshot=prepared["target"]["snapshot"])
            self.call("reconnect", operation_id="iron-unchanged", **values)
            self.finish("iron-unchanged")
            apply.assert_not_called()
            self.assertFalse(self.runtime.state.poisoned)

            self.cell.value = "unsaved"
            self.call("reconnect", operation_id="iron-changed", **values)
            self.restart()
            self.finish("iron-changed")
            apply.assert_called_once()
            self.assertEqual(self.cell.value, "pristine")

    def test_reconnect_restores_python_state_with_the_saved_world(self):
        prepared = self.prepare("save")
        self.finish("save")
        self.cell.value = "unsaved"
        self.call("reconnect", operation_id="reload", expected_branch_id=self.runtime.selection.branch_id,
                  snapshot=prepared["target"]["snapshot"])
        self.finish("reload")
        self.assertEqual(self.cell.value, "original")
        self.assertEqual(len(self.runtime.repository.list_branches()), 1)

    def test_reconnect_rejects_old_world_and_allows_explicit_fork_preserving_future(self):
        prepared = self.prepare("save")
        self.finish("save")
        self.runtime.timeline.join("A", key="joined-after-save")
        values = dict(expected_branch_id=self.runtime.selection.branch_id, snapshot=prepared["target"]["snapshot"])
        with self.assertRaises(InvalidTimelineOperation): self.call("reconnect", operation_id="reload", **values)
        self.assertIsNone(self.store.pending("desktop"))
        self.call("reconnect", operation_id="reload-fork", kind="fork", **values)
        self.finish("reload-fork")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_other_application_restore_cannot_bypass_the_joint_transition(self):
        prepared = self.prepare("save")
        with self.assertRaises(StateUnavailable): self.runtime.checkpoint()
        with self.assertRaises(StateUnavailable): self.runtime.restore(prepared["source"]["checkpoint_id"])
        with self.assertRaises(StateUnavailable): self.runtime.start_session(inherit_current=True)
        self.finish("save")

    def test_commit_retains_the_prepared_mutable_state_for_new_sessions_and_checkpoints(self):
        self.prepare("save")
        self.cell.value = "advanced-outside-the-barrier"
        self.finish("save")
        self.assertEqual(self.cell.value, "original")
        self.prepare("new", "new_session")
        self.cell.value = "advanced-again"
        self.finish("new")
        self.assertEqual(self.cell.value, "original")

    def test_new_session_retry_resumes_its_initialized_world_after_journal_admission_failure(self):
        self.prepare("new", "new_session")
        with patch.object(self.service.restoration.journal, "begin", side_effect=RuntimeError("journal unavailable")):
            with self.assertRaises(RuntimeError): self.call("commit", operation_id="new")
        self.assertEqual(self.call("status", operation_id="new")["state"], "prepared")
        self.finish("new")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_compensated_apply_failure_can_be_cancelled_without_unblocking_an_inconsistent_world(self):
        root = self.runtime.selection.branch_id
        self.prepare("fork", "fork")
        child = self.finish("fork")["target_branch_id"]
        self.cell.value = "child"
        self.prepare("to-root", "resume", target_branch_id=root)
        self.finish("to-root")
        self.prepare("to-child", "resume", target_branch_id=child)
        self.cell.fail_values = {"child"}
        with self.assertRaises(RuntimeError): self.call("commit", operation_id="to-child")
        self.assertEqual(self.call("status", operation_id="to-child")["state"], "prepared")
        self.assertEqual(self.cell.value, "original")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("abort", operation_id="to-child")
        self.assertEqual(self.runtime.selection.branch_id, root)
        self.runtime.capture()

    def test_pending_world_events_are_recorded_once_before_the_joint_checkpoint(self):
        operation = self.prepare("events", runtime_events={"A": ["Player opened the door."]})
        source = self.runtime.timeline
        events = tuple(source.events())
        world = [event for event in events if event.kind.value == "UnityEvent"]
        self.assertEqual(len(world), 1)
        self.assertLess(world[0].sequence, operation["source"]["sequence"])
        self.assertEqual(world[0].observers, frozenset({"A"}))
        self.prepare("events", runtime_events={"A": ["Player opened the door."]})
        self.finish("events")
        self.assertEqual(sum(event.kind.value == "UnityEvent" for event in source.events()), 1)




class ActorIdentityWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_game_input_owner_can_enter_binding_handler(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from game_connections.handlers.actions.timeline import TimelineAction

        timeline = Mock()
        timeline.handle.return_value = {"actor_id": "Kind_exact_a", "epoch": 0}
        request = {"req_id": "binding", "command": "hardcore_actor_bind"}
        for role, owns_input, expected in (("desktop", False, False), ("", False, False),
                                            ("game", False, False), ("game", True, True)):
            wire = AsyncMock()
            context = SimpleNamespace(client_role=role, client_id="game-connection", writer=object(),
                server=SimpleNamespace(send_json=wire, owns_player_input=Mock(return_value=owns_input)))
            with patch("game_connections.handlers.actions.timeline.use", return_value=timeline):
                await TimelineAction().handle(request, context)
            response = wire.await_args.args[1]
            self.assertEqual(response["ok"], expected)
            self.assertEqual(response["req_id"], "binding")
        timeline.handle.assert_called_once_with(request)
        timeline.reset_mock()
        request = {"req_id": "reset", "command": "hardcore_actor_death"}
        for role, owns_input, expected in (("desktop", False, False), ("", False, False),
                                            ("game", False, False), ("game", True, True)):
            wire = AsyncMock()
            context = SimpleNamespace(client_role=role, client_id="game-connection", writer=object(),
                server=SimpleNamespace(send_json=wire, owns_player_input=Mock(return_value=owns_input)))
            with patch("game_connections.handlers.actions.timeline.use", return_value=timeline):
                await TimelineAction().handle(request, context)
            self.assertEqual(wire.await_args.args[1]["ok"], expected)
        timeline.handle.assert_called_once_with(request)

    async def test_timeline_mutations_require_owner_and_desktop_can_read(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from game_connections.handlers.actions.timeline import TimelineAction

        timeline = Mock()
        wire = AsyncMock()
        server = SimpleNamespace(send_json=wire, owns_player_input=Mock())
        action = TimelineAction()
        mutations = ("prepare", "commit", "abort", "ack", "reconnect", "rename",
                     "hardcore_end", "hardcore_reset")
        reads = ("catalog", "status", "hardcore_readiness")
        with patch("game_connections.handlers.actions.timeline.use", return_value=timeline):
            for role, owns_input in (("desktop", False), ("game", False), ("game", True)):
                server.owns_player_input.return_value = owns_input
                context = SimpleNamespace(client_role=role, client_id="client", writer=object(), server=server)
                for command in mutations + reads:
                    with self.subTest(role=role, owns_input=owns_input, command=command):
                        timeline.reset_mock()
                        request = {"req_id": "test", "command": command}
                        await action.handle(request, context)
                        admitted = owns_input or command in reads
                        self.assertEqual(wire.await_args.args[1]["ok"], admitted)
                        if admitted:
                            timeline.handle.assert_called_once_with(request)
                        else:
                            timeline.handle.assert_not_called()

    async def test_unscoped_hardcore_task_is_rejected_before_canonical_ingress(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from game_connections.handlers.actions.create_task import CreateTaskAction

        sessions = Mock()
        sessions.active_requires_exact_actor_memory.return_value = True
        server = SimpleNamespace(_send_aborted_update=AsyncMock())
        context = SimpleNamespace(client_id="game-connection", client_role="game", server=server, event_bus=Mock())
        with (patch("game_connections.handlers.actions.create_task.services") as registry,
              patch("game_connections.handlers.actions.create_task.use",
                    side_effect=AssertionError("Canonical ingress was reached"))):
            registry.return_value.get_optional.return_value = sessions
            await CreateTaskAction().handle({"character": "Kind", "req_id": "unscoped"}, context)
        server._send_aborted_update.assert_awaited_once_with("game-connection", "answer", "Kind",
            reason="Missing exact Hardcore actor identity", req_id="unscoped")
        context.event_bus.emit.assert_not_called()



if __name__ == "__main__": unittest.main()
