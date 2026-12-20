"""T6 / A9. No application profile, camera, model or Unity process."""
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from test_desktop_sandbox_scope import hardcore, publish, qt_app, sessions, transition
from controllers.gui import app_shell_controller as shell, chat_panel_view_model as panel_vm
from controllers.gui import character_settings_logic as settings
from core.state_barrier import StateUnavailable
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services import desktop_access
from services.contracts import CharacterRegistry, GameLinkService
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import UnitySessions


@pytest.fixture
def bound(monkeypatch, tmp_path, sessions):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEUROMITA_HISTORIES_DIR", str(tmp_path / "synthetic"))
    registry = SimpleNamespace(current_id=lambda: "Kind", all_ids=lambda: ["Kind", "Crazy"])
    config = Mock()
    config.get.side_effect = lambda key, default=None: True if key == "AUTO_ATTACH_IMAGES" else default
    objects = {UnitySessions: sessions, CharacterRegistry: registry,
               GameLinkService: SimpleNamespace(is_connected=lambda: True)}
    provider = SimpleNamespace(get_optional=objects.get)
    for module in (desktop_access, panel_vm, shell):
        monkeypatch.setattr(module, "services", lambda: provider)
    monkeypatch.setattr(panel_vm, "use", lambda cls: objects.get(cls, config))
    monkeypatch.setattr(shell, "use", lambda cls: config)
    return objects


def clone(tmp_path):
    """Simulate two opened profiles with identical timeline and generation IDs."""
    target = tmp_path / "second.sqlite"
    with closing(sqlite3.connect(tmp_path / "timeline.sqlite")) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    repo = SQLiteTimelineRepository(target)
    runtime = SessionTimelineRuntime(repo, repo)
    return UnitySessions(SimpleNamespace(runtime=runtime), SQLiteUnitySessions(lambda: sqlite3.connect(target)))


def test_same_ids_do_not_transfer_history_or_edit_authority(bound, sessions, tmp_path):
    publish(sessions.runtime, "profile A")
    one = sessions.desktop_sandbox_scope("Kind")
    all_mitas = sessions.desktop_sandbox_all_scope(["Kind", "Crazy"])
    assert desktop_access.desktop_sandbox_scope_current(one)
    assert desktop_access.desktop_sandbox_scope_current(all_mitas)
    second = bound[UnitySessions] = clone(tmp_path)
    assert second.runtime.selection == sessions.runtime.selection
    assert not desktop_access.desktop_sandbox_scope_current(one)
    assert not desktop_access.desktop_sandbox_scope_current(all_mitas)
    with pytest.raises(StateUnavailable):
        second.desktop_sandbox_runtime(one, desktop_write=True)
    assert desktop_access.desktop_sandbox_scope_current(second.desktop_sandbox_scope("Kind"))


@pytest.mark.parametrize("change", ["profile", "roundtrip", "detach", "character"])
def test_late_capture_without_a_qt_refresh_is_discarded(bound, sessions, tmp_path, change):
    view = SimpleNamespace(chat_history_guard=(123, 0, False), chat_history_only=False,
                           user_input_text=lambda: "draft", staged_images_snapshot=lambda: [])
    controller = shell.AppShellController.__new__(shell.AppShellController)
    controller._view = view
    controller._closed = False
    controller._main_controller = object()
    controller.current_character_id = Mock(return_value="Kind")
    controller.capture_frames = Mock()
    controller._finish_send_message = Mock()
    assert controller.send_message()
    callback = controller.capture_frames.call_args.kwargs["on_ready"]
    if change == "profile":
        bound[UnitySessions] = clone(tmp_path)
    elif change == "roundtrip":
        regular = sessions.runtime.timeline
        transition(sessions, hardcore(sessions))
        transition(sessions, regular)
    elif change == "detach":
        controller._main_controller = object()
    else:
        controller.current_character_id.return_value = "Crazy"
    callback(([b"old"], []))
    controller._finish_send_message.assert_not_called()
    assert controller.send_message()
    controller.capture_frames.call_args.kwargs["on_ready"](([], []))
    controller._finish_send_message.assert_called_once()


def test_editor_restores_in_same_profile_only(qt_app, bound, sessions, tmp_path):
    from ui.widgets.chat_panel import ChatPanel
    from ui.widgets.chat_panel_presentation import ChatPanelActions
    from ui.chat.message_renderer import _card_dispatch

    vm = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
    vm.run_coalesced = lambda _, work, apply: apply(work())
    vm._block_reason = lambda _: None
    vm.refresh()
    panel = ChatPanel(None, vm, ChatPanelActions(*(Mock() for _ in range(8))))
    try:
        panel.user_entry.setPlainText("old private draft")
        panel.staged_images.append(b"old")
        actions = Mock(is_closed=False)
        context = SimpleNamespace(chat_message_actions=actions, history_guard=lambda: panel.history_guard,
                                  actions_allowed=lambda: not panel.read_only)
        old_callback = _card_dispatch(context)
        regular = sessions.runtime.timeline
        transition(sessions, hardcore(sessions))
        vm._refresh_hardcore_view()
        assert panel.read_only and panel.user_entry.isReadOnly()
        old_callback("delete")
        transition(sessions, regular)
        vm._refresh_hardcore_view()
        assert not panel.read_only and panel.user_entry.toPlainText() == "old private draft"
        old_callback("edit")
        actions.dispatch.assert_not_called()
        callback = _card_dispatch(context)
        callback("new")
        actions.dispatch.assert_called_once_with("new")
        pending = []
        vm.run_exclusive = lambda key, worker, apply, *args: pending.append(apply)
        vm._stage_files(("never-read.jpg",))
        vm._capture_screen()
        bound[UnitySessions] = clone(tmp_path)
        for apply in pending:
            apply((b"late",))
        assert panel.staged_images == [b"old"]
        vm._refresh_hardcore_view()
        callback("retry")
        assert actions.dispatch.call_count == 1
        assert not panel.staged_images and not panel.user_entry.toPlainText()
        assert vm.state.profile_id == bound[UnitySessions].desktop_profile_id
        assert not panel.read_only
    finally:
        vm.close()
        panel.close()


def test_confirmation_cannot_clear_a_different_profile(bound, sessions, tmp_path, monkeypatch):
    bus = Mock()
    monkeypatch.setattr(settings, "get_event_bus", lambda: bus)
    monkeypatch.setattr(settings, "_selected_character_id", lambda _: "Kind")

    def confirm(*args):
        bound[UnitySessions] = clone(tmp_path)
        return settings.QMessageBox.StandardButton.Yes

    monkeypatch.setattr(settings.QMessageBox, "question", confirm)
    settings.clear_history(object())
    bus.emit.assert_not_called()
    bound[UnitySessions] = sessions
    transition(sessions, hardcore(sessions))
    settings.clear_history_all(object())
    settings.run_history_dedup_all(object())
    settings.import_db_for_all(object())
    bus.emit.assert_not_called()


def test_database_viewer_uses_profile_path_and_rechecks_after_modal(qt_app, bound, sessions, tmp_path, monkeypatch):
    from PyQt6.QtSql import QSqlDatabase, QSqlQuery
    from PyQt6.QtWidgets import QInputDialog, QMessageBox, QWidget
    from ui.dialogs.db_viewer import DbViewerDialog, _AdvancedTablePage

    root = tmp_path / "synthetic"
    root.mkdir()
    with closing(sqlite3.connect(root / "world.db")) as db:
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, content TEXT, is_deleted INTEGER)")
        db.execute("INSERT INTO history VALUES(1, 'kept', 0)")
        db.commit()

    def connect():
        owner = QWidget()
        owner._connection_name = uuid4().hex
        owner.edit_access = desktop_access.DesktopEdit.capture()
        db = DbViewerDialog._init_sql_connection(owner)
        assert Path(db.databaseName()) == root / "world.db"
        return owner, db

    monkeypatch.setattr(QMessageBox, "critical", lambda *args: pytest.fail(str(args)))
    owner, db = connect()
    regular = sessions.runtime.timeline
    run = hardcore(sessions)
    page = _AdvancedTablePage(owner, db=db, table_name="history")
    page._selected_row_numbers = lambda: [0]
    index = page.model.index(0, 1)
    assert index.isValid()
    try:
        def change_world(*args, **kwargs):
            transition(sessions, run)
            return "must not commit", True

        monkeypatch.setattr(QInputDialog, "getText", change_world)
        page._batch_edit(index)
        assert desktop_access.desktop_hardcore_selected()
        page._delete_selected_rows()
        assert not page.model.setData(index, "blocked")
        readonly, other = connect()
        assert other.isOpen() and "QSQLITE_OPEN_READONLY" in other.connectOptions()
        query = QSqlQuery(other)
        assert query.exec("SELECT content FROM history") and query.next() and query.value(0) == "kept"
        assert not query.exec("DELETE FROM history")
        del query
        other.close()
        del other
        QSqlDatabase.removeDatabase(readonly._connection_name)
        transition(sessions, regular)
        assert not page.model.setData(index, "stale")
        assert not owner.edit_access.current() and desktop_access.DesktopEdit.capture().current()
        with closing(sqlite3.connect(root / "world.db")) as check:
            assert check.execute("SELECT content FROM history").fetchall() == [("kept",)]
    finally:
        page.close()
        db.close()
        del index, page, db
        owner.close()
        name = owner._connection_name
        del owner
        QSqlDatabase.removeDatabase(name)


def test_all_mitas_clear_and_reopen_preserves_pages_and_head(bound, sessions):
    from services.conversation_timeline import ConversationTimeline
    from ui.windows.app_window_base import AppWindowBase

    conversation = ConversationTimeline(sessions.runtime)
    for cid in ("Kind", "Crazy"):
        conversation.record_message({"message_id": cid, "content": cid}, (cid,), actor_id=cid)
    rows = []
    view = SimpleNamespace(render_chat_cleared=rows.clear, _shell_actions=Mock())

    def reopen():
        scope = sessions.desktop_sandbox_all_scope(("Kind", "Crazy"))
        for offset in (0, 1):
            count, page = sessions.desktop_sandbox_history(scope, limit=1, offset=offset)
            assert count == 2 and len(page) == 1
            rows.append(page[0]["message_id"])
        return scope.through

    head = reopen()
    assert set(rows) == {"Kind", "Crazy"}
    before = rows.copy()
    AppWindowBase.clear_chat_display(view)
    assert not rows and not view._shell_actions.mock_calls
    assert reopen() == head and rows == before


def test_queued_migration_and_completion_belong_to_original_profile(bound, tmp_path, monkeypatch):
    worker, migrate, reload_character = Mock(), Mock(), Mock()
    monkeypatch.setattr(settings, "TaskWorker", worker)
    monkeypatch.setattr(settings, "run_json_migration", migrate)
    monkeypatch.setattr(settings, "_request_character_reload", reload_character)
    monkeypatch.setattr(settings, "QProgressDialog", Mock())
    monkeypatch.setattr(settings, "QTimer", Mock())
    monkeypatch.setattr(settings, "QMessageBox", Mock())
    settings._start_migration_worker(SimpleNamespace(), "Kind")
    run = worker.call_args.args[0]
    complete = worker.return_value.finished_signal.connect.call_args.args[0]
    bound[UnitySessions] = clone(tmp_path)
    run(character_id="Kind")
    complete({})
    migrate.assert_not_called()
    reload_character.assert_not_called()
    settings.QMessageBox.information.assert_not_called()
    settings._start_migration_worker(SimpleNamespace(), "Kind")
    worker.call_args.args[0](character_id="Kind")
    migrate.assert_called_once_with(character_id="Kind")
