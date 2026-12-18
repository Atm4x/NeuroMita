from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.state_barrier import StateUnavailable
from domain.timeline import EventKind, InvalidTimelineOperation
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services.conversation_timeline import ConversationTimeline
from services.contracts import GameLinkService
from services.session_timeline import SessionTimeline
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import UnitySessions


@pytest.fixture
def sessions(tmp_path):
    database = tmp_path / "timeline.sqlite"
    repository = SQLiteTimelineRepository(database)
    runtime = SessionTimelineRuntime(repository, repository)
    store = SQLiteUnitySessions(lambda: sqlite3.connect(database))
    return UnitySessions(SimpleNamespace(runtime=runtime), store)


@pytest.fixture(scope="session")
def qt_app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def publish(runtime, text):
    ConversationTimeline(runtime).record_message(
        {"message_id": "same-id", "content": text}, ("Kind",), actor_id="Player", player=True,
    )


def transition(sessions, target, *, state="complete", suffix=""):
    source = sessions.runtime.timeline.branch
    sessions.store.put_operation({
        "operation_id": f"{source.branch_id}:{target.branch_id}:{suffix}",
        "workspace": sessions.runtime.workspace_name,
        "state": state,
        "source_branch_id": source.branch_id,
        "target_branch_id": target.branch_id,
    })
    sessions.runtime.activate(target.branch_id)


def hardcore(sessions):
    result = SessionTimeline.create(sessions.runtime.repository)
    sessions.store.register_hardcore(result.branch.session_id, sessions.runtime.workspace_name)
    return result


def content(sessions, scope):
    with sessions.desktop_sandbox_access(scope) as timeline:
        return timeline.repository.find_message(timeline.branch_id, "same-id").payload.to_dict()["content"]


def test_offline_hardcore_keeps_distinct_regular_history_and_does_not_move_runtime(sessions):
    runtime = sessions.runtime
    regular = runtime.timeline
    publish(runtime, "ordinary Sandbox")
    before_switch = sessions.desktop_sandbox_scope("Kind")
    run = hardcore(sessions)
    transition(sessions, run)
    publish(runtime, "private Hardcore")
    authoritative = runtime.selection
    reopened = UnitySessions(SimpleNamespace(runtime=runtime), sessions.store)
    after_switch = reopened.desktop_sandbox_scope("Kind")
    assert content(reopened, after_switch) == "ordinary Sandbox"
    assert after_switch.session_id == regular.branch.session_id
    assert runtime.selection == authoritative
    with pytest.raises(StateUnavailable):
        content(reopened, before_switch)
    assert runtime.timeline.repository.find_message(run.branch_id, "same-id").payload.to_dict()["content"] == "private Hardcore"
    transition(sessions, regular)
    assert content(sessions, sessions.desktop_sandbox_scope("Kind")) == "ordinary Sandbox"
    with pytest.raises(StateUnavailable):
        content(sessions, after_switch)


def test_offline_state_inspector_reads_saved_sandbox_variables_only(sessions, monkeypatch, qt_app):
    from unittest.mock import Mock
    from controllers.gui import character_state_view_model as state_vm
    from services import desktop_access
    from ui.widgets.character_state_panel import CharacterStatePanel
    from ui.widgets.character_state_presentation import SelectCharacterStateSource

    def save(variables, key):
        timeline = sessions.runtime.timeline
        checkpoint = timeline.checkpoint({"participants": {"character_store": {"state": {
            "characters": {"Kind": {"variables": variables}}
        }}}}, key=key)
        sessions.store.put_checkpoint({"checkpoint_id": checkpoint.event_id,
                                       "branch_id": timeline.branch_id, "sequence": checkpoint.sequence})

    save({"attitude": 72, "stress": 13, "marker": "Sandbox"}, "sandbox-state")
    transition(sessions, hardcore(sessions))
    save({"attitude": 1, "stress": 99, "marker": "Hardcore"}, "hardcore-state")
    connected = False
    link = SimpleNamespace(is_connected=lambda: connected)
    binding = SimpleNamespace(get_optional=lambda cls: {UnitySessions: sessions, GameLinkService: link}.get(cls))
    monkeypatch.setattr(desktop_access, "services", lambda: binding)
    monkeypatch.setattr(state_vm, "services", lambda: binding)
    ambient = Mock(side_effect=AssertionError("Ambient character must not be loaded"))
    vm = state_vm.CharacterStateViewModel(current_character=ambient)
    vm.run_coalesced = lambda _, worker, apply, error: apply(worker())
    panel = CharacterStatePanel(vm)
    try:
        panel.show()
        selection = sessions.runtime.selection
        vm.dispatch(SelectCharacterStateSource(True, "Kind", selection))
        assert vm.state.saved_source and vm.state.checkpoint_time
        assert vm.state.attitude.value == 72 and vm.state.stress.value == 13
        assert "Sandbox" in vm.state.all_variables_text and "Hardcore" not in vm.state.all_variables_text
        assert panel._source_notice.isVisible() and panel._core_card.isVisible()
        assert "72" in panel._attitude_bar._value_label.text()
        assert sessions.runtime.selection == selection
        vm.dispatch(SelectCharacterStateSource(True, "Crazy", selection))
        assert vm.state.saved_source and not vm.state.character_id
        assert panel._source_notice.isVisible() and not panel._core_card.isVisible()
        connected = True
        vm.dispatch(SelectCharacterStateSource(True, "Kind", selection))
        assert vm.state.saved_source and vm.state.attitude.value == 72
        vm.dispatch(SelectCharacterStateSource(True, "", selection))
        assert vm.state.requires_character and not vm.state.character_id
        assert not panel._core_card.isVisible()
        ambient.assert_not_called()
    finally:
        panel.close()
        vm.close()


def test_state_inspector_reads_exact_hardcore_actor_epoch(sessions, monkeypatch, qt_app, tmp_path):
    from unittest.mock import Mock
    from controllers.gui import character_state_view_model as state_vm
    from services import desktop_access
    from ui.widgets.character_state_presentation import SelectCharacterStateSource

    run = hardcore(sessions)
    transition(sessions, run)
    first = sessions.bind_actor_memory(run.branch.session_id, run.branch_id, "first", "Kind")
    second = sessions.bind_actor_memory(run.branch.session_id, run.branch_id, "second", "Kind")
    with sqlite3.connect(tmp_path / "timeline.sqlite") as connection:
        connection.execute("CREATE TABLE variables (character_id TEXT, key TEXT, value TEXT)")
        connection.executemany("INSERT INTO variables VALUES (?, 'attitude', ?)",
                               [(first.owner_id, "12"), (second.owner_id, "81"), ("Kind", "99")])
        connection.execute("CREATE TABLE memories (character_id TEXT, is_deleted INTEGER, is_forgotten INTEGER)")
        connection.executemany("INSERT INTO memories VALUES (?, 0, ?)", [(first.owner_id, 0), (second.owner_id, 1)])
    binding = SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None)
    monkeypatch.setattr(desktop_access, "services", lambda: binding)
    monkeypatch.setattr(state_vm, "services", lambda: binding)
    ambient = Mock(side_effect=AssertionError("Ambient character must not be loaded"))
    vm = state_vm.CharacterStateViewModel(current_character=ambient)
    vm.run_coalesced = lambda _, worker, apply, error: apply(worker())
    try:
        selection = sessions.runtime.selection
        for actor, expected in ((first, 12), (second, 81)):
            vm.dispatch(SelectCharacterStateSource(True, None, selection, actor.owner_id, run.branch_id))
            assert vm.state.hardcore_source and vm.state.character_id == actor.owner_id
            assert vm.state.attitude.value == expected
        assert sessions.desktop_hardcore_memory_summary(run.branch_id, first.owner_id)["memories_active"] == 1
        assert sessions.desktop_hardcore_memory_summary(run.branch_id, second.owner_id)["memories_forgotten"] == 1
        vm.dispatch(SelectCharacterStateSource(True, None, selection, "", run.branch_id))
        assert vm.state.hardcore_source and not vm.state.character_id
        vm.dispatch(SelectCharacterStateSource(True, None, selection, first.owner_id, "wrong-branch"))
        assert not vm.state.character_id
        ambient.assert_not_called()
        assert sessions.runtime.selection == selection
    finally:
        vm.close()


def test_latest_regular_source_survives_completed_hardcore_chain(sessions):
    runtime = sessions.runtime
    regular_first = runtime.timeline
    publish(runtime, "first Sandbox")
    regular_second = SessionTimeline.create(runtime.repository)
    transition(sessions, regular_second)
    publish(runtime, "second Sandbox")
    run = hardcore(sessions)
    transition(sessions, run)
    transition(sessions, run, suffix="checkpoint")
    sessions.store.close_hardcore(run.branch.session_id, runtime.workspace_name, "ended")
    later_run = hardcore(sessions)
    transition(sessions, later_run)
    assert content(sessions, sessions.desktop_sandbox_scope("Kind")) == "second Sandbox"
    assert sessions.desktop_sandbox_scope("Kind").branch_id != regular_first.branch_id


def test_no_fallback_to_unproved_world_or_pending_transition(sessions):
    runtime = sessions.runtime
    run = hardcore(sessions)
    transition(sessions, run, state="aborted")
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_scope("Kind")
    unproved_other = SessionTimeline.create(runtime.repository)
    transition(sessions, unproved_other, state="prepared")
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_scope("Kind")


def test_actor_epoch_invalidates_queued_desktop_access(sessions):
    runtime = sessions.runtime
    old = sessions.desktop_sandbox_scope("Kind")
    runtime.timeline.publish(EventKind.CONTEXT_RESET, observers=("Kind",), key="reset-Kind")
    with pytest.raises(StateUnavailable):
        content(sessions, old)
    current = sessions.desktop_sandbox_scope("Kind")
    assert current.context_epoch == old.context_epoch + 1
    with pytest.raises(InvalidTimelineOperation):
        sessions.desktop_sandbox_scope("hc_actor_opaque")


def test_native_conversation_turn_uses_same_runtime_api_without_switching_unity(sessions):
    runtime = sessions.runtime
    regular = runtime.timeline
    publish(runtime, "ordinary before turn")
    run = hardcore(sessions)
    transition(sessions, run)
    publish(runtime, "Hardcore fact")
    guard = sessions.desktop_sandbox_scope("Kind")
    sandbox = sessions.desktop_sandbox_runtime(guard)
    conversation = ConversationTimeline(runtime)
    message = {"message_id": "desktop-in", "content": "sandbox action", "speaker": "Player"}
    with conversation.use_runtime(sandbox):
        assert conversation.messages("Kind")[0]["content"] == "ordinary before turn"
        assert runtime.selection.branch_id == run.branch_id
        pending = sandbox.capture(character_id="Kind")
        with sandbox.turn_scope(pending):
            turn = conversation.begin_turn(character_id="Kind", recipients=("Kind",), incoming=message,
                                           actor_id="Player", player=True, origin_message_id=None,
                                           event_type="chat", instruction="", operation_id="desktop-in")
            with sandbox.turn_scope(turn):
                conversation.complete_turn(message, {"message_id": "desktop-out", "content": "private Sandbox reply",
                                                       "speaker": "Kind"}, ("Kind",), player=True, origin_message_id=None)
    assert conversation.messages("Kind")[0]["content"] == "Hardcore fact"
    assert runtime.repository.find_message(regular.branch_id, "desktop-out")
    transition(sessions, regular)
    with pytest.raises(StateUnavailable), sandbox.turn_scope(pending):
        pytest.fail("A queued turn cannot finish after selection moves")


def test_scoped_writer_never_calls_legacy_cache_but_ordinary_writer_still_does(sessions):
    from unittest.mock import Mock
    from managers.conversation_event_writer import ConversationEventWriter

    conversation = ConversationTimeline(sessions.runtime)
    character = SimpleNamespace(char_id="Kind", add_messages_to_history=Mock(return_value=[1, 2]))
    writer = ConversationEventWriter(lambda _: character, conversation)
    args = dict(responder_character_id="Kind", sender="Player", participants=(), user_input="native user",
                image_data=[], origin_message_id=None, assistant_text="native assistant",
                assistant_target="Player", event_type="chat", task_uid=None)
    result = writer.write_turn(req_id="unscoped", **args)
    assert result.history_committed
    character.add_messages_to_history.assert_called_once()
    character.add_messages_to_history.reset_mock(side_effect=True, return_value=True)
    character.add_messages_to_history.side_effect = AssertionError("cache/RAG/character mutation")
    run = hardcore(sessions)
    transition(sessions, run)
    scope = sessions.desktop_sandbox_scope("Kind")
    with conversation.use_runtime(sessions.desktop_sandbox_runtime(scope)):
        result = writer.write_turn(req_id="scoped", **args)
        assert result.history_committed
        assert len(conversation.messages("Kind")) == 4
    character.add_messages_to_history.assert_not_called()
    assert not conversation.messages("Kind")


def test_original_history_controller_serves_only_proved_sandbox_rows(sessions, monkeypatch):
    from unittest.mock import Mock

    from controllers import model_controller as model
    from core.events import Event, Events
    from managers.history_ui_projector import HistoryUiProjector
    from services.unity_sessions import UnitySessions

    runtime = sessions.runtime
    publish(runtime, "ordinary message")
    ConversationTimeline(runtime).record_message(
        {"message_id": "later", "content": "ordinary second page"}, ("Kind",), actor_id="Player", player=True)
    run = hardcore(sessions)
    transition(sessions, run)
    publish(runtime, "never project this Hardcore marker")
    conversation = ConversationTimeline(runtime)
    registry = SimpleNamespace(get_optional=lambda kind: {
        UnitySessions: sessions, ConversationTimeline: conversation,
    }.get(kind))
    monkeypatch.setattr(model, "services", lambda: registry)

    model_obj = object.__new__(model.ModelController)
    model_obj._get_character_ref = lambda _: SimpleNamespace(char_id="Kind")
    model_obj.event_bus = Mock()
    model_obj.ui_projector = HistoryUiProjector()
    model_obj.lazy_load_batch_size = 1
    old_guard = (123, 1, True)
    guard = (123, 3, True)

    def request_history(ticket):
        model_obj._on_load_history(Event(Events.Model.LOAD_HISTORY,
                                        {"request_id": "r", "character_id": "Kind", "history_guard": ticket}))
        return model_obj.event_bus.emit.call_args.args[1]

    refused = request_history((123, 0, False))
    assert refused["messages"] == [] and refused["sandbox_unavailable"]
    response = request_history(guard)
    assert response["sandbox_scoped"] and len(response["messages"]) == 1
    assert "ordinary second page" == response["messages"][0]["content"]
    emit_count = model_obj.event_bus.emit.call_count
    model_obj._on_load_more_history(Event(Events.Model.LOAD_MORE_HISTORY,
                                         {"character_id": "Kind", "history_guard": old_guard}))
    assert model_obj.event_bus.emit.call_count == emit_count
    model_obj._on_load_more_history(Event(Events.Model.LOAD_MORE_HISTORY,
                                         {"character_id": "Kind", "history_guard": guard}))
    assert model_obj.event_bus.emit.call_args.args[1]["messages"][0]["content"] == "ordinary message"


def test_sandbox_all_mitas_pages_by_event_order_without_hardcore_or_duplicates(sessions, monkeypatch):
    from unittest.mock import Mock

    from controllers import model_controller as model
    from core.events import Event, Events
    from managers.history_ui_projector import HistoryUiProjector
    from services.contracts import CharacterRegistry

    runtime = sessions.runtime
    conversation = ConversationTimeline(runtime)
    conversation.record_message({"message_id": "shared", "content": "Shared question"},
                                ("Kind", "Crazy"), actor_id="Player", player=True)
    conversation.record_message({"message_id": "kind", "content": "Same words"}, ("Kind",), actor_id="Kind")
    conversation.record_message({"message_id": "crazy", "content": "Same words"}, ("Crazy",), actor_id="Crazy")
    registry = SimpleNamespace(all_ids=lambda: ("Kind", "Crazy"))
    bindings = {UnitySessions: sessions, ConversationTimeline: conversation, CharacterRegistry: registry}
    monkeypatch.setattr(model, "services", lambda: SimpleNamespace(get_optional=bindings.get))
    controller = object.__new__(model.ModelController)
    controller.ui_projector = HistoryUiProjector()
    controller.event_bus = Mock()
    controller.lazy_load_batch_size = 2
    guard = (123, 1, True)

    def request_history():
        controller._on_load_history(Event(Events.Model.LOAD_HISTORY,
                                         {"character_id": "", "history_guard": guard}))
        return controller.event_bus.emit.call_args.args[1]

    def ids(result):
        return [row["message_id"] for row in result["messages"]]

    ordinary = runtime.timeline
    response = request_history()
    assert response["total_messages"] == 3 and ids(response) == ["kind", "crazy"]
    scope = response["desktop_sandbox_scope"]
    conversation.record_message({"message_id": "new", "content": "Arrived during paging"},
                                ("Kind",), actor_id="Kind")
    _, pinned_page = sessions.desktop_sandbox_history(scope, limit=2, offset=2)
    assert [row["message_id"] for row in pinned_page] == ["shared"]
    run = hardcore(sessions)
    transition(sessions, run)
    conversation.record_message({"message_id": "private", "content": "Hardcore only"},
                                ("Kind", "Crazy"), actor_id="Player", player=True)
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_history(scope, limit=2)

    response = request_history()
    assert response["total_messages"] == 4 and ids(response) == ["crazy", "new"]
    scope = response["desktop_sandbox_scope"]
    assert scope.branch_id == ordinary.branch_id
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_runtime(scope, desktop_write=True)
    controller._on_load_more_history(Event(Events.Model.LOAD_MORE_HISTORY,
                                          {"character_id": "", "history_guard": guard}))
    older = controller.event_bus.emit.call_args.args[1]
    assert ids(older) == ["shared", "kind"] and older["loaded_offset"] == 4
    assert runtime.selection.branch_id == run.branch_id


def test_hardcore_blocks_submission_and_stale_sandbox_history(monkeypatch, sessions):
    from ui.windows.app_window_base import AppWindowBase
    from ui.widgets.chat_panel_presentation import ChatPanelState

    assert ChatPanelState(backend_ready=True, can_send=True).can_submit
    active = ChatPanelState(hardcore_active=True, backend_ready=True, can_send=True)
    assert active.read_only and not active.can_submit

    scoped = ChatPanelState(hardcore_active=True, hardcore_selected=False, can_send=True)
    assert scoped.show_scoped_sandbox and scoped.read_only and not scoped.can_submit
    approve = AppWindowBase._history_payload_allowed
    view = SimpleNamespace(chat_history_only=True, chat_history_guard=(123, 2, False),
                           chat_scoped_sandbox_visible=False)
    assert not approve(view, {"history_guard": view.chat_history_guard})
    view.chat_history_only = False
    view.chat_history_guard = (123, 3)
    assert not approve(view, {"history_guard": (123, 1)})
    assert not approve(view, {"history_guard": view.chat_history_guard, "sandbox_scoped": True})
    assert approve(view, {"history_guard": view.chat_history_guard})

    from services import desktop_access

    regular = sessions.runtime.timeline
    transition(sessions, hardcore(sessions))
    monkeypatch.setattr(desktop_access, "services", lambda: SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None))
    view.chat_history_only = True
    view.chat_scoped_sandbox_visible = True
    view._shell_actions = SimpleNamespace(sandbox_scope_current=desktop_access.desktop_sandbox_scope_current)
    view.chat_history_guard = (123, 4, True)
    scoped_payload = {"history_guard": view.chat_history_guard, "sandbox_scoped": True,
                      "desktop_sandbox_scope": sessions.desktop_sandbox_scope("Kind")}
    assert approve(view, scoped_payload)
    assert not approve(view, {"history_guard": view.chat_history_guard})
    transition(sessions, regular)
    assert not approve(view, scoped_payload)

def test_alternate_desktop_edit_callbacks_do_not_touch_active_hardcore(monkeypatch, sessions):
    from unittest.mock import Mock
    from controllers import chat_controller as chat
    from core.events import Event

    transition(sessions, hardcore(sessions))
    monkeypatch.setattr(chat, "services", lambda: SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None))
    fake = SimpleNamespace(_ambient_hardcore_blocks_desktop_edit=chat.ChatController._ambient_hardcore_blocks_desktop_edit,
                           _get_character_ref=Mock(), event_bus=Mock())
    for edit in (chat.ChatController._on_delete_message, chat.ChatController._on_delete_messages_from,
                 chat.ChatController._on_regenerate, chat.ChatController._on_regenerate_from,
                 chat.ChatController._on_retry_last):
        edit(fake, Event("edit", {"character_id": "Kind", "message_id": "same-id"}))
    fake._get_character_ref.assert_not_called()
    fake.event_bus.emit.assert_not_called()


def test_legacy_send_prepared_before_roundtrip_cannot_emit(monkeypatch):
    from unittest.mock import Mock
    from controllers.gui import app_shell_controller as shell

    view = SimpleNamespace(chat_history_guard=(123, 0, False),
                           user_input_text=lambda: "old draft", staged_images_snapshot=lambda: [])
    fake = SimpleNamespace(_view=view, backend_ready=True, _chat_history_only=lambda: False,
                           current_character_id=lambda: "Kind", _handle_stage_command=Mock(return_value=False),
                           _finish_send_message=Mock(), capture_frames=Mock())
    settings = SimpleNamespace(get=lambda key, default=None: key == "AUTO_ATTACH_IMAGES" or default)
    monkeypatch.setattr(shell, "use", lambda _: settings)
    assert shell.AppShellController.send_message(fake)
    finish = fake.capture_frames.call_args.kwargs["on_ready"]
    view.chat_history_guard = (123, 2, False)
    finish(([b"old capture"], []))
    fake._finish_send_message.assert_not_called()
    assert shell.AppShellController.send_message(fake)
    fake.capture_frames.call_args.kwargs["on_ready"](([b"fresh capture"], []))
    fake._finish_send_message.assert_called_once()


def test_shell_blocks_mutations_even_before_qt_observes_hardcore(monkeypatch, sessions):
    from unittest.mock import Mock
    from controllers.gui.app_shell_controller import AppShellController
    from services import desktop_access

    publish(sessions.runtime, "Sandbox marker")
    transition(sessions, hardcore(sessions))
    monkeypatch.setattr(desktop_access, "services", lambda: SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None))
    shell = AppShellController.__new__(AppShellController)
    shell._view = SimpleNamespace(chat_history_only=False, chat_history_guard=(123, 2, True))
    shell._closed = False
    shell._main_controller = object()
    shell._event_bus = Mock()

    assert not shell.send_message()
    shell.clear_chat()
    shell.cancel_active_generations()
    shell.insert_debug_message(text="debug", character_id="Kind", as_user=False)
    shell.save_snapshot("Kind")
    shell.load_snapshot(file_path="snapshot.json", character_id="Kind")
    shell._event_bus.emit.assert_not_called()
    from controllers.chat_controller import ChatController
    from core.events import Event, Events

    handler = SimpleNamespace(_ambient_hardcore_blocks_desktop_edit=lambda: True, _submit_request=Mock())
    ChatController._on_send_message(handler, Event(Events.Chat.SEND_MESSAGE, {
        "character_id": "Kind", "player_message_source": "application", "user_input": "read-only",
        "desktop_sandbox_scope": sessions.desktop_sandbox_scope("Kind"),
        "desktop_chat_guard": (123, 2, True),
    }))
    handler._submit_request.assert_not_called()
    assert content(sessions, sessions.desktop_sandbox_scope("Kind")) == "Sandbox marker"

def test_offline_shell_sends_only_to_proved_sandbox(monkeypatch, sessions):
    from unittest.mock import Mock
    from controllers.gui import app_shell_controller as shell_module
    from core.events import Events
    from services import desktop_access

    publish(sessions.runtime, "Sandbox marker")
    transition(sessions, hardcore(sessions))
    publish(sessions.runtime, "Hardcore marker")
    authoritative = sessions.runtime.selection
    connected = False
    link = SimpleNamespace(is_connected=lambda: connected)
    binding = SimpleNamespace(get_optional=lambda cls: {UnitySessions: sessions, GameLinkService: link}.get(cls))
    monkeypatch.setattr(desktop_access, "services", lambda: binding)
    monkeypatch.setattr(shell_module, "services", lambda: binding)
    monkeypatch.setattr(shell_module, "use", lambda *_: Mock())
    shell = shell_module.AppShellController.__new__(shell_module.AppShellController)
    shell._closed = False
    shell._main_controller = object()
    shell._event_bus = Mock()
    shell.current_character_id = lambda: "Kind"
    shell._view = SimpleNamespace(
        chat_history_only=False, chat_history_guard=(123, 2, True),
        chat_history_character_id="Kind",
        user_input_text=lambda: "Hello Sandbox", staged_images_snapshot=lambda: [],
        start_desktop_sandbox_send=Mock(return_value=True), show_send_error=Mock(),
    )
    assert shell.send_message()
    event, payload = shell._event_bus.emit.call_args.args
    assert event == Events.Chat.SEND_MESSAGE
    assert payload["desktop_sandbox_scope"] == sessions.desktop_sandbox_scope("Kind")
    assert payload["user_input"] == "Hello Sandbox"
    assert sessions.runtime.selection == authoritative
    assert content(sessions, payload["desktop_sandbox_scope"]) == "Sandbox marker"
    connected = True
    assert not shell.send_message()
    shell._event_bus.emit.assert_called_once()


def test_legacy_generation_queue_rejection_finishes_only_the_scoped_route(monkeypatch, sessions):
    from services import desktop_access
    monkeypatch.setattr(desktop_access, "services", lambda: SimpleNamespace(get_optional=lambda cls:
                        SimpleNamespace(is_connected=lambda: False) if cls is GameLinkService else None))
    from concurrent.futures import Future
    from unittest.mock import Mock

    from controllers import chat_controller as chat
    from core.events import Events

    publish(sessions.runtime, "Sandbox marker")
    transition(sessions, hardcore(sessions))
    guard = sessions.desktop_sandbox_scope("Kind")
    future = Future()
    executor = Mock()
    executor.try_submit.return_value = future
    monkeypatch.setattr(chat, "executors", lambda: executor)
    monkeypatch.setattr(chat, "services", lambda: SimpleNamespace(get_optional=lambda cls:
                        sessions if cls is UnitySessions else None))
    controller = SimpleNamespace(event_bus=Mock(), _run_request=Mock(),
                                 _register_generation=Mock(), _finish_generation=Mock())
    ui_guard = (123, 7, True)
    chat.ChatController._submit_request(
        controller, desktop_sandbox_scope=guard, desktop_chat_guard=ui_guard,
        user_input="text sent to Sandbox", character_id="Kind", req_id="desktop-queued")
    worker = executor.try_submit.call_args.kwargs
    assert worker["timeline_turn"].selection.branch_id == guard.branch_id
    assert "desktop_chat_guard" not in worker
    future.set_exception(StateUnavailable("State changed in the generation queue"))
    controller._finish_generation.assert_called_once()
    name, payload = controller.event_bus.emit.call_args.args
    assert name == Events.History.MESSAGES_COMMITTED
    assert payload["desktop_chat_guard"] == ui_guard and payload["desktop_error"]


def test_late_scoped_result_cannot_change_the_current_desktop_view():
    from unittest.mock import Mock
    from ui.windows.app_window_base import AppWindowBase

    view = SimpleNamespace(_chat_panel_view=None, _desktop_sandbox_pending=None,
                           load_chat_history=Mock(), _ambient_chat_events_allowed=Mock())
    AppWindowBase._on_history_messages_committed(view, {
        "desktop_chat_guard": (123, 5, True), "desktop_request_id": "req1",
        "desktop_input": "same text", "character_id": "Kind",
    })
    view._ambient_chat_events_allowed.assert_not_called()
    view.load_chat_history.assert_not_called()


def test_clear_chat_display_never_calls_shell_commands():
    from unittest.mock import Mock
    from ui.windows.app_window_base import AppWindowBase

    view = SimpleNamespace(render_chat_cleared=Mock(), _shell_actions=Mock())
    AppWindowBase.clear_chat_display(view)
    view.render_chat_cleared.assert_called_once_with()
    assert not view._shell_actions.mock_calls

def test_hardcore_transcript_callback_is_rejected_after_view_roundtrip(monkeypatch):
    from dataclasses import replace
    from unittest.mock import Mock
    from controllers.gui import chat_panel_view_model as panel_vm
    monkeypatch.setattr(panel_vm, "desktop_history_only", lambda: True)
    monkeypatch.setattr(panel_vm, "desktop_hardcore_selected", lambda: True)
    from domain.hardcore_chat import HardcoreTranscriptPage
    from ui.widgets.chat_panel_presentation import ChatPanelState

    pending = []
    model = SimpleNamespace(
        state=ChatPanelState(hardcore_active=True, mode_revision=4),
        _hardcore_revision=None, _set_history_view=Mock(), update_state=Mock(),
        run_coalesced=lambda _, worker, apply: pending.append(apply),
    )
    panel_vm.ChatPanelViewModel._refresh_hardcore_view(model)
    model.state = replace(model.state, mode_revision=6)
    pending[0]((True, ("old-world",), HardcoreTranscriptPage(), ()))
    model._set_history_view.assert_not_called()
    model.update_state.assert_not_called()


def test_hardcore_projection_revision_rejects_stale_branch_head(sessions):
    run = hardcore(sessions)
    transition(sessions, run)
    _, revision, _, _ = sessions.desktop_hardcore_view(transcript=True)
    assert sessions.desktop_hardcore_revision_current(revision, transcript=True)
    publish(sessions.runtime, "a different world head")
    assert not sessions.desktop_hardcore_revision_current(revision, transcript=True)


def test_offscreen_chat_restores_the_original_editor_after_leaving_hardcore(monkeypatch, sessions, qt_app):
    from unittest.mock import Mock

    from controllers.gui import chat_panel_view_model as panel_vm
    from services import desktop_access
    from services.contracts import CharacterRegistry
    from ui.widgets.chat_panel import ChatPanel
    from ui.widgets.chat_panel_presentation import ChatPanelActions

    regular = sessions.runtime.timeline
    publish(sessions.runtime, "original Sandbox")
    run = hardcore(sessions)
    settings = Mock()
    settings.get.side_effect = lambda _, default=None: default
    current = "Kind"
    characters = SimpleNamespace(all_ids=lambda: ["Kind", "Crazy"], current_id=lambda: current)
    connected = True
    link = SimpleNamespace(is_connected=lambda: connected)
    binding = SimpleNamespace(get_optional=lambda cls: {
        UnitySessions: sessions, CharacterRegistry: characters, GameLinkService: link,
    }.get(cls))
    monkeypatch.setattr(panel_vm, "use", lambda cls: characters if cls is CharacterRegistry else settings)
    monkeypatch.setattr(panel_vm, "services", lambda: binding)
    monkeypatch.setattr(desktop_access, "services", lambda: binding)
    model = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
    model.run_coalesced = lambda _, worker, apply: apply(worker())
    model.update_state(character_id="Kind", backend_ready=True)
    calls = ChatPanelActions(*(Mock() for _ in range(8)))
    panel = ChatPanel(None, model, calls)
    try:
        panel.show()
        qt_app.processEvents()
        ordinary_entry = panel.user_entry
        ordinary_chat = panel.chat_window
        panel.user_entry.setPlainText("existing draft")
        panel._staged_images.append(b"existing draft attachment")
        transition(sessions, run)
        actor = sessions.bind_actor_memory(run.branch.session_id, run.branch_id, "clear-test", "Kind")
        ConversationTimeline(sessions.runtime).record_message(
            {"message_id": "hardcore-reply", "content": "Keep this reply"}, (), actor_id=actor.owner_id,
        )
        model._refresh_hardcore_view()
        assert panel.read_only and panel._hardcore_chat.isVisible()
        assert panel._sandbox_mode.isVisible() and panel._hardcore_mode.isChecked()
        assert panel._composer.isHidden() and panel.chat_window.isHidden()
        panel.clear_staged_images()
        panel._on_send_button_clicked()
        assert panel.staged_images_snapshot()
        calls.send_message.assert_not_called()
        assert panel._clear_button.isVisible() and panel._hardcore_chat.message_count() == 1
        panel._clear_button.click()
        assert panel._hardcore_chat.message_count() == 0
        model._refresh_hardcore_view()
        assert panel._hardcore_chat.message_count() == 0
        assert sessions.runtime.history_queries.count(run.branch_id, actor.owner_id) == 1
        calls.clear_chat.assert_not_called()
        panel._refresh_history()
        assert panel._hardcore_chat.message_count() == 1

        panel._sandbox_mode.click()
        assert panel.chat_window.isVisible() and panel._hardcore_chat.isHidden()
        assert panel.read_only and panel._composer.isHidden() and panel._clear_button.isVisible()
        assert panel._hardcore_perspective.isVisible()
        panel._hardcore_perspective.setCurrentIndex(panel._hardcore_perspective.findData("Crazy"))
        assert model.state.sandbox_history_character == "Crazy"
        assert characters.current_id() == "Kind"
        panel._on_send_button_clicked()
        panel._clear_button.click()
        assert sessions.runtime.selection.branch_id == run.branch_id
        calls.send_message.assert_not_called()
        calls.clear_chat.assert_called_once()
        assert calls.enter_sandbox_view.call_count == 2

        authoritative = sessions.runtime.selection
        scope = sessions.desktop_sandbox_scope("Kind")
        with pytest.raises(StateUnavailable):
            sessions.assert_desktop_sandbox_write_scope(scope)
        connected = False
        model._refresh_hardcore_view()
        assert not panel.read_only and panel._composer.isVisible()
        assert panel._hardcore_perspective.isVisible()
        assert model.state.sandbox_history_character == "Crazy"
        assert panel.user_entry is ordinary_entry and panel.user_entry.toPlainText() == "existing draft"
        assert model.state.show_scoped_sandbox
        runtime = sessions.desktop_sandbox_runtime(scope, desktop_write=True)
        assert runtime.selection.branch_id == regular.branch_id
        assert sessions.runtime.selection == authoritative
        restarted_model = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
        try:
            restarted_model._refresh_hardcore_view()
            assert not restarted_model.state.read_only
            assert restarted_model.state.sandbox_history_characters == ("Kind", "Crazy")
            assert restarted_model.state.sandbox_history_character == "Kind"
        finally:
            restarted_model.close()
        connected = True
        model._refresh_hardcore_view()
        assert panel.read_only and panel._composer.isHidden()
        with pytest.raises(StateUnavailable):
            runtime.capture(character_id="Kind")
        assert sessions.runtime.selection == authoritative

        panel._hardcore_mode.click()
        assert panel._hardcore_chat.isVisible() and panel.read_only
        assert sessions.runtime.selection.branch_id == run.branch_id
        transition(sessions, regular)
        model._refresh_hardcore_view()
        assert panel.chat_window is ordinary_chat and panel.chat_window.isVisible()
        assert panel.user_entry is ordinary_entry and not panel.user_entry.isReadOnly()
        assert panel.user_entry.toPlainText() == "existing draft"
        panel.clear_staged_images()
        assert not panel.staged_images_snapshot()
        panel.send_button.click()
        calls.send_message.assert_called_once()
        assert calls.enter_sandbox_view.call_count == 5

        calls.send_message.reset_mock()
        panel._hardcore_perspective.setCurrentIndex(panel._hardcore_perspective.findData(""))
        assert model.state.show_sandbox_all and panel.read_only and panel._composer.isHidden()
        assert panel._clear_button.isVisible()
        assert current == "Kind" and sessions.runtime.selection.branch_id == regular.branch_id
        panel._on_send_button_clicked()
        calls.send_message.assert_not_called()
        panel._hardcore_perspective.setCurrentIndex(panel._hardcore_perspective.findData("Crazy"))
        assert model.state.show_sandbox_all and not model.state.can_submit
        current = "Crazy"
        model.refresh()
        assert not panel.read_only and panel._composer.isVisible()
        assert model.state.character_id == "Crazy"
        assert panel.user_entry.toPlainText() == "existing draft"
    finally:
        model.close()
        panel.close()

def test_hardcore_workspace_keeps_history_and_diagnostics_with_read_only_handlers(monkeypatch, sessions, qt_app):
    from dataclasses import replace
    from unittest.mock import Mock

    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtWidgets import QPushButton

    from controllers.gui.sandbox_page_view_model import SandboxPageViewModel
    from domain.hardcore_chat import HardcoreTranscriptRow
    from services import desktop_access
    from ui.pages.sandbox_page import SandboxPage
    from ui.pages.sandbox_presentation import (
        SandboxCharacterSelected, SandboxClearHistoryRequested, SandboxModelSelected,
        SandboxOpenHistoryRequested, SandboxPromptSelected, SandboxSettingChanged, SandboxState,
    )
    from ui.widgets.character_state_presentation import CharacterStatePanelState
    from ui.widgets.chat_panel_presentation import ChatPanelActions, ChatPanelState

    class ViewModel(QObject):
        state_changed = pyqtSignal(object)
        effect_emitted = pyqtSignal(object)

        def __init__(self, state):
            super().__init__()
            self.state = state
            self.dispatch = Mock()
            self.close = Mock()
            self.game_link_connected = lambda: True
            self.history_only = desktop_access.desktop_history_only

    monkeypatch.setattr(desktop_access, "services", lambda: SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None))
    regular = sessions.runtime.timeline
    run = hardcore(sessions)
    sandbox_vm = ViewModel(SandboxState(character_items=("Kind",), current_character_id="Kind"))
    chat_vm = ViewModel(ChatPanelState())
    page_actions = Mock()
    page = SandboxPage(
        None, sandbox_vm, character_state_view_model=ViewModel(CharacterStatePanelState()),
        chat_panel_view_model=chat_vm, chat_panel_actions=ChatPanelActions(*(Mock() for _ in range(7))),
        page_actions=page_actions,
    )
    backend_actions = Mock()
    backend_vm = SimpleNamespace(_controller=backend_actions, state=sandbox_vm.state,
                                 history_only=desktop_access.desktop_history_only,
                                 _SESSION_TECHNICAL_SETTINGS=SandboxPageViewModel._SESSION_TECHNICAL_SETTINGS,
                                 _set_setting=Mock())
    try:
        page.show()
        qt_app.processEvents()
        assert page.chat_character_combobox.isVisible()
        page._set_inspector_tab("state")

        transition(sessions, run)
        # Direct commands may arrive before the first Hardcore UI update.
        for intent in (
            SandboxCharacterSelected("Crazy"), SandboxClearHistoryRequested("Kind"),
            SandboxModelSelected(1), SandboxOpenHistoryRequested("Kind"),
            SandboxPromptSelected("other"), SandboxSettingChanged("CHARACTER", "Crazy"),
        ):
            SandboxPageViewModel.dispatch(backend_vm, intent)
        assert not backend_actions.mock_calls
        backend_vm._set_setting.assert_not_called()
        SandboxPageViewModel.dispatch(backend_vm, SandboxSettingChanged("RAG_ENABLED", False))
        backend_vm._set_setting.assert_called_once_with("RAG_ENABLED", False)

        chat_vm.state = replace(
            chat_vm.state, hardcore_active=True, mode_revision=1,
            hardcore_roster=(("actor-a", "Kind"),),
            hardcore_transcript=(HardcoreTranscriptRow(1, "12:00", "Player", "Hello from Unity"),
                                 HardcoreTranscriptRow(2, "12:01", "Kind", "I heard you.")),
        )
        chat_vm.state_changed.emit(chat_vm.state)
        assert page._chat_panel._hardcore_perspective.isVisible()
        assert page._inspector_tab_buttons["state"].isVisible()
        assert page._inspector_tab_buttons["state"].isChecked()
        page._set_inspector_tab("session")
        assert page.chat_character_combobox.isVisible()
        assert page._game_status_row.isVisible() and page._game_status_row._switch.isVisible()

        chat_vm.state = replace(
            chat_vm.state, hardcore_selected=False, mode_revision=2,
            sandbox_history_character="Kind", sandbox_history_characters=("Kind", "Crazy"),
        )
        chat_vm.state_changed.emit(chat_vm.state)
        assert page._chat_panel.chat_window.isVisible()
        assert page._chat_panel._composer.isHidden()
        assert page._chat_panel._hardcore_perspective.isVisible()
        assert page.chat_character_combobox.isVisible()
        assert page._game_status_row._switch.isVisible()

        sandbox_vm.dispatch.reset_mock()
        page._on_reset_character()
        sandbox_vm.dispatch.assert_not_called()
        page._on_game_mute_toggle(False)
        assert [call.args[0] for call in sandbox_vm.dispatch.call_args_list] == [
            SandboxSettingChanged("GAME_BLOCK_LEVEL", "All events"),
            SandboxSettingChanged("IGNORE_GAME_REQUESTS", True),
        ]
        page.show_debug_tab()
        logs = next(button for button in page.findChildren(QPushButton)
                    if button.text() in ("Open logs page", "Открыть страницу логов"))
        assert logs.isVisible()
        logs.click()
        page_actions.switch_page.assert_called_once_with("logs")

        chat_vm.state = replace(chat_vm.state, hardcore_live=False, mode_revision=3)
        chat_vm.state_changed.emit(chat_vm.state)
        page._set_inspector_tab("session")
        assert page._chat_panel._composer.isVisible()
        assert page._chat_panel._hardcore_perspective.isVisible()
        assert page.chat_character_combobox.isVisible()
        assert page._inspector_tab_buttons["state"].isVisible()
        from ui.widgets.chat_panel_presentation import ChatSandboxPerspectiveSelected
        sandbox_vm.dispatch.reset_mock()
        chat_vm.dispatch.reset_mock()
        page._on_chat_character_changed("Crazy")
        chat_vm.dispatch.assert_called_once_with(ChatSandboxPerspectiveSelected("Crazy"))
        sandbox_vm.dispatch.assert_not_called()
        page._set_inspector_tab("state")
        assert page._inspector_tab_buttons["state"].isChecked()
        assert sessions.runtime.selection.branch_id == run.branch_id

        transition(sessions, regular)
        chat_vm.state = replace(chat_vm.state, hardcore_active=False, hardcore_selected=None, mode_revision=4)
        chat_vm.state_changed.emit(chat_vm.state)
        page._set_inspector_tab("session")
        assert page.chat_character_combobox.isVisible()
        assert page._game_status_row._switch.isVisible()
        assert page._inspector_tab_buttons["state"].isVisible()
    finally:
        page.close()


def test_qt_menu_adds_only_scoped_edits_to_sandbox_message_card(qt_app):
    from ui.chat.message_widget import MessageWidget

    ordinary = MessageWidget(role="user", content_text="draft", message_id="visible-message")
    archive = MessageWidget(role="user", content_text="archived", message_id="visible-message", read_only=True)
    scoped = MessageWidget(role="user", content_text="scoped", message_id="visible-message", read_only=True,
                           scoped_edits=True)

    def actions(widget):
        menu = widget._build_context_menu()
        return {action.text() for action in menu.actions() if not action.isSeparator()}

    normal, sealed, permitted = (actions(widget) for widget in (ordinary, archive, scoped))
    assert sealed < permitted < normal
    actions_added = permitted - sealed
    assert actions_added in ({"Edit", "Delete"}, {"Редактировать", "Удалить"})
    assert qt_app is not None


def test_scoped_sandbox_context_is_exact_and_guarded(monkeypatch, sessions, tmp_path):
    import json
    from unittest.mock import Mock

    from controllers.gui.chat_message_actions_view_model import ChatMessageActionsViewModel
    from services import desktop_access
    from ui.windows.app_window_base import AppWindowBase

    sample_id = "ctx_" + "a" * 32
    timeline = ConversationTimeline(sessions.runtime)
    timeline.record_message(
        {"message_id": "reply", "content": "Sandbox reply", "context_snapshot_id": sample_id},
        ("Kind",), actor_id="Kind",
    )
    transition(sessions, hardcore(sessions))
    scope = sessions.desktop_sandbox_scope("Kind")
    monkeypatch.setattr(desktop_access, "services", lambda: SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None))
    guard = (123, 5, True)
    view = SimpleNamespace(
        chat_scoped_sandbox_visible=True, chat_history_only=True, chat_history_guard=guard,
        _visible_sandbox_scope=scope,
        _shell_actions=SimpleNamespace(sandbox_scope_current=desktop_access.desktop_sandbox_scope_current),
    )
    assert AppWindowBase._chat_context_allowed(view, (guard, scope))
    assert not AppWindowBase._chat_context_allowed(view, None)
    assert not AppWindowBase._chat_context_allowed(view, ((123, 3, True), scope))
    monkeypatch.setenv("NEUROMITA_BASE_DIR", str(tmp_path))
    contexts = tmp_path / "SavedMessages" / "request_contexts"
    contexts.mkdir(parents=True)
    (contexts / f"{sample_id}.json").write_text(json.dumps({"messages": ["exact"]}), encoding="utf-8")
    (contexts.parent / "last_request_context.json").write_text(json.dumps({"messages": ["unrelated"]}), encoding="utf-8")
    model = SimpleNamespace(_finetune=Mock())
    assert ChatMessageActionsViewModel._load_context(model, sample_id, exact_only=True) == ({"messages": ["exact"]}, False)
    assert ChatMessageActionsViewModel._load_context(model, "", exact_only=True) == (None, False)
    assert "context" not in sessions.desktop_sandbox_last_reply(scope, include_context=True)
    snapshot = {"context_snapshot_id": sample_id, "messages": ["exact"], "model": "Sandbox model"}
    (contexts / f"{sample_id}.json").write_text(json.dumps(snapshot), encoding="utf-8")
    result = sessions.desktop_sandbox_last_reply(scope, include_context=True)
    assert result["context"] == snapshot and result["model"] == "Sandbox model"
    assert sessions.desktop_sandbox_memory_summary(scope)["history_active"] == 1
    model._finetune.load_samples.assert_not_called()
    view.chat_scoped_sandbox_visible = False
    assert not AppWindowBase._chat_context_allowed(view, (guard, scope))


def test_hardcore_lazy_history_reads_exact_bounded_pages_and_rejects_stale_same_owner(monkeypatch, sessions, qt_app):
    from unittest.mock import Mock, patch

    from controllers.gui import chat_panel_view_model as panel_vm
    from domain.hardcore_chat import HARDCORE_CHAT_PAGE_SIZE
    from ui.widgets.chat_panel_presentation import (ChatHardcorePageRequested, ChatHardcorePerspectiveSelected,
                                                     ChatHistorySelected, ChatRefreshHardcore)

    runtime = sessions.runtime
    regular = runtime.timeline
    publish(runtime, "ordinary Sandbox sentinel")
    run = hardcore(sessions)
    transition(sessions, run)
    a = sessions.bind_actor_memory(run.branch.session_id, run.branch_id, "scope_a", "Kind")
    b = sessions.bind_actor_memory(run.branch.session_id, run.branch_id, "scope_b", "Kind")

    def speak(actor, text):
        runtime.timeline.publish(
            EventKind.CHARACTER_MESSAGE, {"content": text}, actor_id=actor.owner_id,
            observers=(actor.owner_id,), key=text,
        )
    for n in range(107):
        speak(a, f"exact A {n:03}")
    for n in range(5):
        speak(b, f"exact B {n:03}")

    settings = Mock()
    settings.get.side_effect = lambda _, default=None: default
    binding = SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None)
    monkeypatch.setattr(panel_vm, "use", lambda *_: settings)
    monkeypatch.setattr(panel_vm, "services", lambda: binding)
    monkeypatch.setattr(panel_vm, "desktop_history_only", sessions.active_requires_exact_actor_memory)
    monkeypatch.setattr(panel_vm, "desktop_hardcore_selected", sessions.active_requires_exact_actor_memory)
    model = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
    model._capture_timer.stop()
    immediate = lambda _, worker, apply: apply(worker())
    model.run_coalesced = immediate
    texts = lambda: [row.content for row in model.state.hardcore_transcript]
    try:
        with patch.object(runtime.history_queries, "messages", side_effect=AssertionError("Unbounded read forbidden")):
            model.dispatch(ChatRefreshHardcore())
            model.dispatch(ChatHardcorePerspectiveSelected(a.owner_id))
            assert model.state.read_only
            assert texts() == [f"exact A {n:03}" for n in range(57, 107)]
            jobs = []
            model.run_coalesced = lambda _, worker, apply: jobs.append((worker, apply))
            model.dispatch(ChatHardcorePageRequested(older=True))
            model.dispatch(ChatHardcorePageRequested(older=True))
            assert len(jobs) == 1 and model.state.hardcore_loading_older
            assert len(texts()) == HARDCORE_CHAT_PAGE_SIZE  # do not blank the current view
            worker, apply = jobs.pop()
            fetched = worker()
            apply(fetched)
            assert texts() == [f"exact A {n:03}" for n in range(7, 107)]
            apply(fetched)
            assert len(set(texts())) == 2 * HARDCORE_CHAT_PAGE_SIZE
            model.run_coalesced = immediate
            model.dispatch(ChatRefreshHardcore())
            assert texts() == [f"exact A {n:03}" for n in range(7, 107)]
            model.dispatch(ChatHardcorePageRequested(older=True))
            assert texts() == [f"exact A {n:03}" for n in range(100)]
            assert model.state.hardcore_older is None
            model.dispatch(ChatHardcorePageRequested(older=False))
            assert texts() == [f"exact A {n:03}" for n in range(57, 107)]

            # Save a fresh initial callback with cut-through scope A. B and back
            # to equal-valued A used to let such callbacks survive by owner equality.
            model.run_coalesced = lambda _, worker, apply: jobs.append((worker, apply))
            model.dispatch(ChatRefreshHardcore())
            callback = jobs.pop()[1]
            old_result = sessions.desktop_hardcore_view(transcript=True, actor_owner=a.owner_id)
            active, rev, old_page, roster = old_result
            from domain.hardcore_chat import HardcoreTranscriptPage
            old_page = HardcoreTranscriptPage(old_page.rows[:1], old_page.cursor, old_page.older)
            model.run_coalesced = immediate
            model.dispatch(ChatHardcorePerspectiveSelected(b.owner_id))
            assert texts() == [f"exact B {n:03}" for n in range(5)]
            model.dispatch(ChatHardcorePerspectiveSelected(a.owner_id))
            callback((active, rev, old_page, roster))
            assert texts() == [f"exact A {n:03}" for n in range(57, 107)]

            # Changing history twice during a read must discard the old page.
            model.run_coalesced = lambda _, worker, apply: jobs.append((worker, apply))
            model.dispatch(ChatHardcorePageRequested(older=True))
            late_worker, late_apply = jobs.pop()
            frozen = late_worker()
            model.run_coalesced = immediate
            model.dispatch(ChatHistorySelected(False))
            assert model.state.read_only and model.state.show_scoped_sandbox and not texts()
            assert runtime.selection.branch_id == run.branch_id
            model.dispatch(ChatHistorySelected(True))
            assert model.state.read_only
            before = texts()
            late_apply(frozen)
            assert texts() == before and not model.state.hardcore_loading_older

            # A cleared/replaced run gets a new exact owner even for the same
            # template/actor name; prior branch rows must not merge with it.
            sessions.store.close_hardcore(run.branch.session_id, runtime.workspace_name, "test-replace")
            next_run = hardcore(sessions)
            transition(sessions, next_run)
            replacement = sessions.bind_actor_memory(next_run.branch.session_id, next_run.branch_id, "scope_a", "Kind")
            speak(replacement, "new run only")
            model.dispatch(ChatRefreshHardcore())
            late_apply(frozen)
            assert texts() == ["new run only"] and model.state.hardcore_projection_id == next_run.branch_id
            assert runtime.repository.find_message(regular.branch_id, "same-id").payload.to_dict()["content"] == "ordinary Sandbox sentinel"
    finally:
        model.close()
