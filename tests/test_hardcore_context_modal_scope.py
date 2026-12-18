from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import QApplication, QDialog

from controllers.gui import chat_panel_view_model as panel_vm
from domain.timeline import CausalLink, CausalRelation, EventKind
from handlers.chat_handler import _save_last_request_context
from services.unity_sessions import UnitySessions
from ui.dialogs.context_viewer_dialog import ContextViewerDialog
from ui.widgets.chat_panel import ChatPanel
from ui.widgets.chat_panel_presentation import (
    ChatHardcorePerspectiveSelected, ChatHistorySelected, ChatPanelActions, ChatPanelState,
)

class ProjectedViewModel(QObject):
    """Synchronous workers, actual production scope/read/renderer."""
    state_changed = pyqtSignal(object)
    effect_emitted = pyqtSignal(object)

    _set_history_view = panel_vm.ChatPanelViewModel._set_history_view
    _refresh_hardcore_view = panel_vm.ChatPanelViewModel._refresh_hardcore_view
    _open_hardcore_reply_context = panel_vm.ChatPanelViewModel._open_hardcore_reply_context
    dispatch = panel_vm.ChatPanelViewModel.dispatch

    def __init__(self):
        super().__init__()
        self.state = ChatPanelState(hardcore_active=True)
        self._hardcore_revision = None

    def update_state(self, **kw):
        self.state = replace(self.state, **kw)
        self.state_changed.emit(self.state)

    def run_coalesced(self, _key, worker, applied):
        applied(worker())

    def run_latest(self, _key, worker, applied, _error):
        applied(worker())

    def emit_effect(self, effect):
        self.effect_emitted.emit(effect)

    def close(self):
        pass


@pytest.mark.parametrize(("change", "stays_open"), [
    ("reset_exact_owner", False),
    ("reset_different_same_template_actor", True),
    ("refresh_history_only", True),
    ("leave_read_only_projection", False),
    ("change_actor_perspective", False),
])
def test_open_hardcore_modal_tracks_existing_exact_chat_projection(change, stays_open, monkeypatch):
    from test_unity_sessions import UnitySessionTests

    fixture = UnitySessionTests()
    fixture.setUp()
    app = QApplication.instance() or QApplication([])
    panel = None
    try:
        fixture.prepare_hardcore("iron-start")
        run = fixture.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = fixture.service.bind_actor_memory(session, branch, "kind_a", "Kind")
        b = fixture.service.bind_actor_memory(session, branch, "kind_b", "Kind")
        timeline = fixture.runtime.timeline
        cause = timeline.publish(
            EventKind.UNITY_EVENT, {"description": "Witness proof"}, observers=(a.owner_id,), key="seen-old-a",
        )
        monkeypatch.setenv("NEUROMITA_BASE_DIR", fixture.temp.name)
        snapshot = "hc_ctx_" + "a" * 32
        with patch("handlers.chat_handler._compute_token_usage", return_value={"available": True}):
            _save_last_request_context(SimpleNamespace(
                messages=[{"role": "system", "content": "Scoped test only for A"}],
                extra={"context_snapshot_id": snapshot, "hardcore_context_scope": (session, branch, a.owner_id)},
            ), character_name="Kind")
        reply = timeline.publish(
            EventKind.CHARACTER_MESSAGE,
            {"content": "Scoped answer only for A", "message": {"context_snapshot_id": snapshot}},
            actor_id=a.owner_id, observers=(a.owner_id,),
            links=(CausalLink(CausalRelation.REACT_TO, cause.event_id),), key="reply-a",
        )
        registry = SimpleNamespace(get_optional=lambda cls: fixture.service if cls is UnitySessions else None)
        monkeypatch.setattr(panel_vm, "desktop_history_only", fixture.service.active_requires_exact_actor_memory)
        monkeypatch.setattr(panel_vm, "desktop_hardcore_selected", fixture.service.active_requires_exact_actor_memory)
        with patch.object(panel_vm, "services", return_value=registry):
            vm = ProjectedViewModel()
            panel = ChatPanel(None, vm, ChatPanelActions(*(Mock() for _ in range(7))))
            panel.show()
            vm._refresh_hardcore_view()
            ref = next(row.reply for row in vm.state.hardcore_transcript
                       if row.reply and row.reply.event_id == reply.event_id)
            assert fixture.service.desktop_hardcore_reply_details(ref, transcript=True)["messages"]
            before = list(vm.state.hardcore_roster)
            assert a.owner_id in dict(before) and b.owner_id in dict(before)
            observations = []
            errors = []
            opened = []

            def change_scope_inside_modal():
                try:
                    dialogs = [w for w in app.topLevelWidgets() if isinstance(w, ContextViewerDialog) and w.isVisible()]
                    assert len(dialogs) == 1
                    dialog = dialogs[0]
                    opened.append(dialog)
                    if change == "leave_read_only_projection":
                        vm.dispatch(ChatHistorySelected(False))
                        assert vm.state.read_only and vm.state.show_scoped_sandbox
                    elif change == "change_actor_perspective":
                        vm.dispatch(ChatHardcorePerspectiveSelected(b.owner_id))
                        assert vm.state.hardcore_owner == b.owner_id
                    else:
                        if change == "refresh_history_only":
                            timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": "A later ordinary message"},
                                             actor_id=b.owner_id, observers=(b.owner_id,), key="reply-b")
                        else:
                            retiring = a if change == "reset_exact_owner" else b
                            fixture.service.reset_actor_memory(session, branch, retiring.actor_id, "death", "Kind")
                        vm._refresh_hardcore_view()
                        assert (a.owner_id in dict(vm.state.hardcore_roster)) is (change != "reset_exact_owner")
                    observations.append(dialog.isVisible())
                except Exception as exc:
                    errors.append(exc)
                finally:
                    for widget in app.topLevelWidgets():
                        if isinstance(widget, QDialog) and widget.isVisible():
                            widget.reject()

            timer = QTimer(panel)
            timer.setSingleShot(True)
            timer.timeout.connect(change_scope_inside_modal)
            timer.start(0)
            vm._open_hardcore_reply_context(ref)
            timer.stop()
            if errors:
                raise errors[0]
            assert observations == [stays_open]  # baseline keeps an obsolete modal visible
            assert len(opened) == 1 and sip.isdeleted(opened[0])
            assert panel._open_hardcore_context is None
    finally:
        if panel is not None:
            panel.close()
        fixture.doCleanups()
