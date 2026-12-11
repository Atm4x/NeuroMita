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
    from services.unity_sessions import UnitySessions

    runtime = sessions.runtime
    publish(runtime, "ordinary message")
    ConversationTimeline(runtime).record_message(
        {"message_id": "later", "content": "ordinary second page"}, ("Kind",), actor_id="Player", player=True)
    run = hardcore(sessions)
    transition(sessions, run)
    publish(runtime, "never project this Hardcore marker")
    registry = SimpleNamespace(get_optional=lambda kind: sessions if kind is UnitySessions else None)
    monkeypatch.setattr(model, "services", lambda: registry)

    model_obj = object.__new__(model.ModelController)
    model_obj._get_character_ref = lambda _: SimpleNamespace(char_id="Kind")
    model_obj.event_bus = Mock()
    model_obj.ui_projector = SimpleNamespace(project_for_ui=list)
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


def test_mode_switch_projection_accepts_only_current_sandbox_listener():
    from ui.windows.app_window_base import AppWindowBase
    from ui.widgets.chat_panel_presentation import ChatPanelState

    normal = ChatPanelState(backend_ready=True, can_send=True)
    assert normal.can_submit
    active = ChatPanelState(hardcore_active=True, backend_ready=True, can_send=True)
    assert active.read_only
    sandbox = ChatPanelState(hardcore_active=True, sandbox_selected=True, backend_ready=True, can_send=True)
    assert not sandbox.read_only and sandbox.can_submit and sandbox.composer_locked
    strict = ChatPanelState(hardcore_active=False, hardcore_selected=True, backend_ready=True, can_send=True)
    assert strict.read_only and not strict.can_submit

    approve = AppWindowBase._history_payload_allowed
    view = SimpleNamespace(chat_history_only=True, chat_history_guard=(123, 2, False))
    assert not approve(view, {"history_guard": (123, 2, False)})
    view.chat_history_only = False
    view.chat_history_guard = (123, 3, True)
    assert not approve(view, {"history_guard": (123, 1, True), "sandbox_scoped": True})
    assert not approve(view, {"history_guard": view.chat_history_guard})
    assert approve(view, {"history_guard": view.chat_history_guard, "sandbox_scoped": True})


def test_alternate_desktop_edit_callbacks_do_not_touch_active_hardcore(monkeypatch, sessions):
    from unittest.mock import Mock
    from controllers import chat_controller as chat
    from core.events import Event

    transition(sessions, hardcore(sessions))
    monkeypatch.setattr(chat, "services", lambda: SimpleNamespace(get_optional=lambda _: sessions))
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


def test_shell_sends_through_original_event_for_verified_sandbox_only(monkeypatch, sessions):
    from unittest.mock import Mock
    from controllers.gui import app_shell_controller as shell
    from core.events import Events

    publish(sessions.runtime, "Sandbox marker")
    transition(sessions, hardcore(sessions))
    view = SimpleNamespace(chat_history_guard=(123, 1, False), chat_history_only=True,
                           user_input_text=lambda: "my message", staged_images_snapshot=lambda: [],
                           show_send_error=Mock(), start_desktop_sandbox_send=Mock(return_value=True))
    fake = SimpleNamespace(_view=view, backend_ready=True, _chat_history_only=lambda: True,
                           current_character_id=lambda: "Kind", _event_bus=Mock(),
                           _STAGE_COMMAND_RE=shell.AppShellController._STAGE_COMMAND_RE)
    monkeypatch.setattr(shell, "use", lambda _: SimpleNamespace(get=lambda _, default=None: default))
    monkeypatch.setattr(shell, "services", lambda: SimpleNamespace(get_optional=lambda _: sessions))
    assert not shell.AppShellController.send_message(fake)
    fake._event_bus.emit.assert_not_called()
    view.chat_history_guard = (123, 2, True)
    view.chat_history_only = False
    assert not shell.AppShellController.send_message(fake, image_data=[b"not a text message"])
    assert shell.AppShellController.send_message(fake)
    event, data = fake._event_bus.emit.call_args.args
    assert event == Events.Chat.SEND_MESSAGE and data["user_input"] == "my message"
    assert content(sessions, data["desktop_sandbox_scope"]) == "Sandbox marker"
    assert data["desktop_chat_guard"] == view.chat_history_guard
    assert "task_uid" not in data and "image_data" not in data


def test_legacy_generation_queue_rejection_finishes_only_the_scoped_route(monkeypatch, sessions):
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


def test_late_scoped_result_cannot_clear_a_different_or_retyped_draft():
    from unittest.mock import Mock
    from ui.windows.app_window_base import AppWindowBase

    guard = (123, 5, True)
    view = SimpleNamespace(
        _desktop_sandbox_pending=(guard,"req1",3), _user_entry_revision=5,
        user_entry=SimpleNamespace(toPlainText=lambda: "same text", clear=Mock()),
        chat_history_only=False, chat_history_guard=guard,
        _shell_actions=SimpleNamespace(current_character_id=lambda:"Kind"),
        load_chat_history=Mock(), show_send_error=Mock(),
    )
    AppWindowBase._on_history_messages_committed(view, {
        "desktop_chat_guard": guard, "desktop_request_id": "req1", "desktop_input": "same text",
        "character_id": "Kind",
    })
    view.user_entry.clear.assert_not_called()
    view.load_chat_history.assert_called_once()

    view._desktop_sandbox_pending = (guard, "req2", 5)
    view.chat_history_guard = (123, 7, True)
    AppWindowBase._on_history_messages_committed(view, {
        "desktop_chat_guard": guard, "desktop_request_id": "req2", "desktop_input": "same text",
        "character_id": "Kind",
    })
    view.user_entry.clear.assert_not_called()
    view.load_chat_history.assert_called_once()


def test_hardcore_transcript_callback_is_rejected_after_view_roundtrip():
    from dataclasses import replace
    from unittest.mock import Mock
    from controllers.gui.chat_panel_view_model import ChatPanelViewModel
    from domain.hardcore_chat import HardcoreTranscriptPage
    from ui.widgets.chat_panel_presentation import ChatPanelState

    pending = []
    model = SimpleNamespace(
        state=ChatPanelState(hardcore_selected=True, hardcore_active=True, mode_revision=4),
        _hardcore_revision=None, _set_hardcore_view=Mock(),
        run_coalesced=lambda _, worker, apply: pending.append(apply),
    )
    ChatPanelViewModel._refresh_hardcore_view(model)
    model.state = replace(model.state, mode_revision=6)
    pending[0]((True, ("old-world",), HardcoreTranscriptPage(), ()))
    model._set_hardcore_view.assert_not_called()


def test_hardcore_projection_revision_rejects_stale_branch_head(sessions):
    run = hardcore(sessions)
    transition(sessions, run)
    _, revision, _, _ = sessions.desktop_hardcore_view(transcript=True)
    assert sessions.desktop_hardcore_revision_current(revision, transcript=True)
    publish(sessions.runtime, "a different world head")
    assert not sessions.desktop_hardcore_revision_current(revision, transcript=True)


def test_offscreen_stock_editor_clicks_preserve_widget_and_switch_only_the_session(monkeypatch, sessions, qt_app):
    from unittest.mock import Mock

    from controllers.gui import chat_panel_view_model as panel_vm
    from ui.widgets.chat_panel import ChatPanel
    from ui.widgets.chat_panel_presentation import ChatPanelActions

    publish(sessions.runtime, "original Sandbox")
    transition(sessions, hardcore(sessions))
    settings = Mock()
    settings.get.side_effect = lambda _, default=None: default
    services = SimpleNamespace(get_optional=lambda cls: sessions if cls is UnitySessions else None)
    monkeypatch.setattr(panel_vm, "use", lambda *_: settings)
    monkeypatch.setattr(panel_vm, "services", lambda: services)
    model = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
    model.run_coalesced = lambda _, worker, apply: apply(worker())
    model.update_state(character_id="Kind", backend_ready=True)
    calls = ChatPanelActions(*(Mock() for _ in range(8)))
    panel = ChatPanel(None, model, calls)
    try:
        panel.show()
        qt_app.processEvents()
        model._refresh_hardcore_view()
        assert panel.read_only
        assert panel._hardcore_chat.isVisible()
        assert panel._sandbox_mode.isEnabled()
        ordinary_entry = panel.user_entry
        ordinary_chat = panel.chat_window
        panel._staged_images.append(b"previous ordinary draft attachment")
        panel.clear_staged_images()
        assert panel.staged_images_snapshot()
        panel._sandbox_mode.click()
        assert panel.chat_window is ordinary_chat and panel.user_entry is ordinary_entry
        assert panel.chat_window.isVisible()
        assert not panel.user_entry.isReadOnly()
        panel.clear_staged_images()
        assert not panel.staged_images_snapshot()
        panel.user_entry.setPlainText("typed in the original Qt editor")
        panel.send_button.click()
        calls.send_message.assert_called_once()
        panel._hardcore_mode.click()
        assert panel.read_only and panel._hardcore_chat.isVisible()
        panel.send_button.click()
        calls.send_message.assert_called_once()
        panel._sandbox_mode.click()
        assert panel.user_entry is ordinary_entry and panel.chat_window.isVisible()
        calls.enter_sandbox_view.assert_called()
    finally:
        model.close()
        panel.close()


def test_scoped_edit_and_delete_use_the_card_owner_and_never_ambient_hardcore(monkeypatch, sessions):
    from controllers.gui import app_shell_controller as shell

    runtime = sessions.runtime
    regular = runtime.timeline.branch
    conversation = ConversationTimeline(runtime)
    publish(runtime, "ordinary message")
    conversation.record_message({"message_id":"later","content":"ordinary assistant"}, ("Kind",),
                                actor_id="Kind")
    hc = hardcore(sessions)
    transition(sessions, hc)
    publish(runtime, "Hardcore message with the same id")
    scope = sessions.desktop_sandbox_scope("Kind")
    registry = SimpleNamespace(get_optional=lambda cls: {UnitySessions: sessions,
                               ConversationTimeline: conversation}.get(cls))
    monkeypatch.setattr(shell, "services", lambda: registry)
    guard = (123, 10, True)
    view = SimpleNamespace(chat_history_guard=guard, chat_history_only=False)
    fake = SimpleNamespace(_view=view, current_character_id=lambda:"Kind")
    update = shell.AppShellController.update_desktop_sandbox_message
    assert update(fake, scope, (123, 9, True), "same-id", edit=True) == (False, "")
    view.chat_history_only = True
    assert update(fake, scope, guard, "same-id", edit=True) == (False, "")
    view.chat_history_only = False
    assert update(fake, scope, guard, "later", edit=True) == (False, "")
    assert update(fake, scope, guard, "missing", edit=False) == (False, "")
    assert update(fake, scope, guard, "same-id", edit=True) == (True, "ordinary message")
    assert runtime.history_queries.count(regular.branch_id, "Kind") == 0
    assert runtime.history_queries.count(hc.branch_id, "Kind") == 1
    assert conversation.messages("Kind")[0]["content"] == "Hardcore message with the same id"
    with conversation.use_runtime(sessions.desktop_sandbox_runtime(scope)):
        conversation.record_message({"message_id":"new-send","content":"new Sandbox"}, ("Kind",),
                                    actor_id="Player", player=True)
    assert update(fake, scope, guard, "new-send", edit=False) == (True, "")
    assert runtime.history_queries.count(regular.branch_id, "Kind") == 0
    assert runtime.history_queries.count(hc.branch_id, "Kind") == 1
    with sessions.desktop_sandbox_access(scope) as timeline:
        timeline.publish(EventKind.CONTEXT_RESET, observers=("Kind",), key="retire-old-card")
    assert update(fake, scope, guard, "new-send", edit=False) == (False, "")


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


def test_hardcore_lazy_history_reads_exact_bounded_pages_and_rejects_stale_same_owner(monkeypatch, sessions, qt_app):
    from unittest.mock import Mock, patch

    from controllers.gui import chat_panel_view_model as panel_vm
    from domain.hardcore_chat import HARDCORE_CHAT_PAGE_SIZE
    from ui.widgets.chat_panel_presentation import (ChatHardcorePageRequested, ChatHardcorePerspectiveSelected,
                                                     ChatModeSelected, ChatRefreshHardcore)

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
    model = panel_vm.ChatPanelViewModel(host=None, backend_ready=lambda: True)
    model._capture_timer.stop()
    immediate = lambda _, worker, apply: apply(worker())
    model.run_coalesced = immediate
    texts = lambda: [row.content for row in model.state.hardcore_transcript]
    try:
        with patch.object(runtime.history_queries, "messages", side_effect=AssertionError("Unbounded read forbidden")):
            model.dispatch(ChatModeSelected(True))
            model.dispatch(ChatHardcorePerspectiveSelected(a.owner_id))
            assert model.state.read_only and model.state.composer_locked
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

            # A user starts paging, opens Sandbox, and returns to Hardcore.
            model.run_coalesced = lambda _, worker, apply: jobs.append((worker, apply))
            model.dispatch(ChatHardcorePageRequested(older=True))
            late_worker, late_apply = jobs.pop()
            frozen = late_worker()
            model.run_coalesced = immediate
            model.dispatch(ChatModeSelected(False))
            assert not model.state.read_only and not texts()
            assert runtime.selection.branch_id == run.branch_id
            model.dispatch(ChatModeSelected(True))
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
