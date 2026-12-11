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
    assert not sandbox.read_only and not sandbox.can_submit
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
