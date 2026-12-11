from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from PyQt6.QtWidgets import QApplication

from controllers.history_controller import HistoryController
from controllers.prompt_controller import PromptController
from handlers.chat_handler import _save_last_request_context, _save_last_response_context
from handlers.llm_providers.base import LLMRequest
from handlers.llm_providers.common_provider import CommonProvider
from handlers.llm_providers.http_transport import LLMHttpClient
from handlers.llm_providers.message_preprocessor import preprocess_messages_for_provider
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from services.contracts import DialogueParticipant, DialogueTurnContext, PromptBuildRequest, RequestPolicy
from services.conversation_timeline import ConversationTimeline
from services.timeline_runtime import SessionTimelineRuntime
from ui.chat.message_widget import MessageWidget
from ui.chat.structured_panel import StructuredOutputPanel
from ui.dialogs.context_viewer_dialog import ContextViewerDialog


@pytest.fixture(scope="module")
def application():
    return QApplication.instance() or QApplication([])


def test_restored_legacy_reaction_keeps_only_the_perceived_fact(tmp_path):
    repo = SQLiteTimelineRepository(tmp_path / "timeline.db")
    context = ConversationTimeline(SessionTimelineRuntime(repo, repo))
    owner = "hc_actor_test_0"
    context.begin_turn(
        character_id=owner, recipients=[owner], incoming=None, actor_id="Player",
        player=True, origin_message_id=None, event_type="react", operation_id="legacy",
        instruction="Whole world state " * 300 + "\n--- UNITY RUNTIME RULES ---\n"
                    "React naturally to this game event:\nReason type: Impact\nReason: A shelf fell.",
    )
    assert [row["content"] for row in context.context_messages(owner)] == ["[Event] A shelf fell."]
    assert context.context_messages("hc_actor_other_0") == ()


def test_current_and_historical_dialogue_use_visible_names():
    owner = "hc_actor_" + "a" * 64 + "_0"
    char = SimpleNamespace(
        char_id=owner, template_id="Kind", display_name="Kind Mita",
        get_variable=lambda _name, default=None: default,
    )
    history = HistoryController()
    history._get_setting = lambda _name, default=None: default
    history._action_memory_enabled = lambda: False
    rows = history._sanitize_history_for_llm(char, [
        {"role": "assistant", "speaker": owner, "target": "Player", "content": "Hello."},
        {"role": "user", "speaker": "Cappie", "target": owner, "content": "Are you ready?"},
    ])
    assert "Kind Mita" in repr(rows) and owner not in repr(rows)
    builder = PromptController()
    builder._build_system_messages = lambda *_a, **_kw: ([], [], [])
    builder._build_system_state_message = lambda *_a, **_kw: {"role": "system", "content": "[System State]"}
    dialogue = DialogueTurnContext(
        speaker_actor_id="actor-other", responder_actor_id="actor-exact",
        participants=[DialogueParticipant("actor-other", "Cappie", "Cappie"),
                      DialogueParticipant("actor-exact", "Kind", "Kind Mita")],
    )
    with patch.object(builder, "_build_character_environment_message", return_value=None):
        result = builder.build(PromptBuildRequest(
            character=char, event_type="chat", policy=RequestPolicy(use_history_in_prompt=False),
            user_input="Ready?", sender="Cappie", dialogue=dialogue,
        ))
    turn = next(m["content"] for m in result.messages if str(m["content"]).startswith("[Current Dialogue Turn]"))
    assert "Responding character: Kind Mita" in turn
    assert "Latest speaker: Cappie" in turn
    assert "Message recipient: Kind Mita" in turn
    assert owner not in repr([m["content"] for m in result.messages])


@pytest.mark.parametrize("hardcore", [False, True])
def test_reply_button_opens_common_viewer_with_wire_json_and_raw_response(application, tmp_path, monkeypatch, hardcore):
    monkeypatch.setenv("NEUROMITA_BASE_DIR", str(tmp_path))
    response_text = '{"segments":[{"text":"I heard it."}]}'
    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": response_text}, "finish_reason": "stop"}],
        })

    transport = LLMHttpClient(client_factory=lambda *_: httpx.Client(transport=httpx.MockTransport(respond)))
    prefix = "hc_ctx_" if hardcore else "ctx_"
    snapshot_id = prefix + "a" * 32
    request = LLMRequest(model="offline-test", api_url="https://example.test/v1/chat/completions", messages=[
        {"role": "event", "content": "[Event] A shelf fell."},
        {"role": "assistant", "content": "[WORKING STATE]\nFocus: fix the shelf."},
        {"role": "system", "content": "[Active Cognitive Effects]\nMita feels calm."},
        {"role": "user", "content": "What happened?"},
    ], extra={"context_snapshot_id": snapshot_id})
    if hardcore:
        request.extra["hardcore_context_scope"] = ("run", "branch", "owner")
    _save_last_request_context(request, character_name="Kind Mita")
    provider = CommonProvider(http_transport=transport)
    try:
        preprocess_messages_for_provider(request, provider)
        result = provider.generate(request)
        _save_last_response_context(request, result, raw_response_text=response_text)
    finally:
        transport.close()

    from core.app_paths import request_context_snapshot_path

    path = request_context_snapshot_path(snapshot_id, hardcore=hardcore)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["provider_request_body"] == bodies[0]
    assert "[RUNTIME EVENT]" in bodies[0]["messages"][0]["content"]

    opened = []

    def show_response():
        opened.append(ContextViewerDialog(data, initial_tab="response"))

    bubble = MessageWidget(
        speaker_name="Kind Mita", content_text="I heard it.", show_avatar=False,
        read_only=hardcore, read_only_response_context=show_response if hardcore else None,
    )
    if not hardcore:
        assert bubble._response_context_btn.isHidden()
        bubble.set_context_snapshot_id(snapshot_id)
        bubble.view_response_context_requested.connect(
            lambda reply_id: show_response() if reply_id == snapshot_id else None
        )
    assert not bubble._response_context_btn.isHidden()
    bubble._response_context_btn.click()
    viewer, = opened
    assert viewer._tabs.currentIndex() == 1
    assert viewer._group_key(0) == "history"
    assert viewer._group_key(1) == viewer._group_key(2) == "context"
    assert response_text in viewer._response_viewer.toPlainText()
    viewer._copy_response()
    copied = json.loads(application.clipboard().text())
    assert copied["response_raw"] == response_text
    assert json.loads(copied["response"])["segments"][0]["text"] == "I heard it."
    viewer._copy_json()
    assert json.loads(application.clipboard().text())["provider_request_body"] == bodies[0]

    if not hardcore:
        panel = StructuredOutputPanel(json.loads(response_text), start_expanded=False)
        panel.set_response_context_action(show_response)
        panel._response_context_button.click()
        assert len(opened) == 2 and opened[1]._tabs.currentIndex() == 1
        panel.close()

    for dialog in opened:
        dialog.close()
    bubble.close()
