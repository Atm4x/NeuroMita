"""Unity DesktopDialogueSession wire contract, with in-memory connections only."""
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.events import Events
from core.services import services
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import UnitySessions
from game_connections.handlers.actions import create_task, desktop_state, get_task_status
from game_connections.server import ChatServerNew
from managers.task_manager import TaskManager, TaskStatus
from services.contracts import CharacterRegistry, DesktopWatchService, TaskService


class Writer:
    def __init__(self):
        self.packets = []

    def write(self, payload):
        if payload.strip():
            self.packets.append(json.loads(payload))

    async def drain(self):
        pass


@pytest.fixture
def server(monkeypatch, tmp_path):
    db = tmp_path / "overlay.sqlite"
    repo = SQLiteTimelineRepository(db)
    runtime = SessionTimelineRuntime(repo, repo)
    sessions = UnitySessions(SimpleNamespace(runtime=runtime), SQLiteUnitySessions(lambda: sqlite3.connect(db)))
    server = ChatServerNew()
    server.event_bus = Mock()
    server.tasks = TaskManager()
    server.watch = Mock()
    server.watch.is_watching.return_value = True
    registry = Mock()
    registry.get_optional.side_effect = {DesktopWatchService: server.watch, UnitySessions: sessions}.get
    server.sessions = sessions
    lookup = {CharacterRegistry: Mock(), TaskService: server.tasks}
    for module in (create_task, get_task_status):
        monkeypatch.setattr(module, "use", lookup.__getitem__)
    for module in (create_task, desktop_state):
        monkeypatch.setattr(module, "services", lambda: registry)
    for client in ("game", "a", "b"):
        server.active_connections[client] = Writer()
        server.client_tasks[client] = set()
    send(server, "game", action="hello", client_role="game")
    registration = services().register_owned(UnitySessions, sessions, replace=True)
    try:
        yield server
    finally:
        registration.close()


def send(server, client, **packet):
    packets = server.active_connections[client].packets
    before = len(packets)
    asyncio.run(server.process_request(packet, client))
    assert len(packets) == before + 1
    return packets[-1]


def connect(server, client, character):
    ack = send(server, client, action="hello", client_role="desktop", character=character)
    assert ack["type"] == "hello_ack" and ack["owns_player_input"] is False
    route = dict(character=character, session_id=client, client_role="desktop")
    assert route.items() <= ack.items()
    return route


def turn(route, proactive=False):
    return dict(**route, action="create_task", type="answer", sender="Player",
                participants=["Player", route["character"]], req_id="same-request",
                data={"message": "" if proactive else "Hello"},
                context={"desktop_mode": True, "desktop_proactive": proactive})


@pytest.mark.parametrize("character", ["Kind", "Crazy", "Cappie", "Mila", "ShortHair", "Sleepy"])
@pytest.mark.parametrize("proactive", [False, True])
def test_desktop_turn_and_reply(server, character, proactive, tmp_path):
    route = connect(server, "a", character)
    before = list(server.active_connections["game"].packets)
    packet = turn(route, proactive)
    update = send(server, "a", **packet)
    assert update["status"] == "PENDING"
    assert route.items() <= update.items()
    data = update["body"]["data"]
    assert route.items() <= data.items()
    assert data["req_id"] == packet["req_id"]
    assert data["sender"] == "Player" and data["participants"] == ["Player", character]
    events = [call.args for call in server.event_bus.emit.call_args_list]
    if not proactive:
        echo, payload = events.pop(0)
        assert echo == Events.Server.ECHO_CHAT_MESSAGE_REQUESTED and payload["character_id"] == character
        assert data["player_message_source"] == "application"
    assert [name for name, _ in events] == [Events.Chat.SEND_MESSAGE]
    chat = events[0][1]
    assert chat["character_id"] == character and chat["task_uid"] == update["uid"]
    assert chat["user_input"] == packet["data"]["message"]
    assert chat["overlay_timeline_turn"].character_id == character
    if not proactive:
        assert payload["presentation_message_id"] == "in:" + chat["req_id"]
    assert chat["game_state"]["_desktop_character"] == character
    audio = tmp_path / (character + ".wav")
    audio.write_bytes(b"synthetic test artifact")
    result = {"response": character, "voiceover_path": str(audio)}
    task = server.tasks.update_task_status(update["uid"], TaskStatus.SUCCESS, result=result)
    assert asyncio.run(server.send_task_update("a", task))
    assert server.active_connections["a"].packets[-1]["body"]["result"] == result
    assert server.active_connections["game"].packets == before
    assert server.primary_client_id() == "game"


@pytest.mark.parametrize("bad", ["GameMaster", "TwoD", "Ghost", "kind", "", None, 1, []])
def test_desktop_invalid_hello_never_defaults_to_kind(server, bad):
    assert send(server, "a", action="hello", client_role="desktop", character=bad)["type"] == "error"
    assert "a" not in server.desktop_sessions


@pytest.mark.parametrize("change", [
    {"type": "react"}, {"character": "Kind"}, {"character_id": "Kind"}, {"session_id": "b"},
    {"client_role": "game"}, {"sender": "Crazy"}, {"participants": ["Player", "Kind"]},
    {"data": {"message": "Hi", "sender": "Kind"}}, {"context": {"dialogue": {"speaker_actor_id": "Kind"}}},
    {"req_id": ""}, {"context": {"desktop_proactive": True}}, {"origin_message_id": "foreign"},
    {"action": "timeline"}, {"action": "get_task_status"}, {"action": "action_receipt"},
    {"action": "asr_ptt_state", "active": True, "generation": 1},
])
def test_desktop_rejects_spoofing_and_game_actions(server, change):
    route = connect(server, "a", "Mila")
    response = send(server, "a", **(turn(route) | change))
    assert response.get("status") == "ABORTED" or response["type"] == "error"
    server.event_bus.emit.assert_not_called()
    assert not server.client_tasks["a"]
    assert server.primary_client_id() == "game"


def test_desktop_sessions_do_not_exchange_replies_or_watch_permissions(server):
    a = connect(server, "a", "Cappie")
    b = connect(server, "b", "Sleepy")
    assert send(server, "a", action="hello", client_role="desktop", character="Kind")["type"] == "error"
    assert send(server, "game", action="desktop_state", desktop_state={"watching_screen": True})["type"] == "error"
    assert send(server, "b", **b, action="desktop_state", desktop_state={"character": "Kind"})["type"] == "error"
    server.watch.apply_desktop_state.assert_not_called()
    for route, requested in ((a, True), (b, False)):
        state = {"watching_screen": requested, "last_event": route["character"]}
        ack = send(server, route["session_id"], **route, action="desktop_state", desktop_state=state)
        assert ack["watching"] is True
        assert ack["desktop_state"]["watching_screen"] is requested
    assert server.watch.apply_desktop_state.call_args.args[0]["watching_screen"] is True
    updates = [send(server, role, **turn(route)) for role, route in (("a", a), ("b", b))]
    assert updates[0]["uid"] != updates[1]["uid"]
    ids = {call.args[1]["req_id"] for call in server.event_bus.emit.call_args_list
           if call.args[0] == Events.Chat.SEND_MESSAGE}
    assert len(ids) == 2 and "same-request" not in ids
    states = [call.args[1]["game_state"]["_desktop_state"] for call in server.event_bus.emit.call_args_list
              if call.args[0] == Events.Chat.SEND_MESSAGE]
    assert [(s["last_event"], s["watching_screen"]) for s in states] == [("Cappie", True), ("Sleepy", False)]
    task = server.tasks.update_task_status(updates[0]["uid"], TaskStatus.SUCCESS, result={"response": "A"})
    assert not asyncio.run(server.send_task_update("b", task))
    assert not asyncio.run(server.send_task_update("game", task))
    assert send(server, "game", action="get_task_status", task_uid=task.uid)["type"] == "error"
    from managers.task_manager import Task
    foreign = Task(task.uid, TaskStatus.SUCCESS, "chat", {"client_role": "game"}, 0, 0,
                   result={"response": "foreign"})
    assert not asyncio.run(server.send_task_update("a", foreign))
    task.result["character_id"] = "Sleepy"
    assert not asyncio.run(server.send_task_update("a", task))
    error = server.active_connections["a"].packets[-1]
    assert error["type"] == "error" and "result" not in error
    with patch("core.services.services") as services:
        services.return_value.get_optional.return_value = server.watch
        server._forget_client_state("a")
    assert "a" not in server.desktop_sessions
    assert not asyncio.run(server.send_task_update("a", task))
    server.watch.apply_desktop_state.assert_called_with({"watching_screen": False})


def test_desktop_busy_voice_and_delayed_delivery(server):
    route = connect(server, "a", "Mila")
    first = send(server, "a", **turn(route))
    task = server.tasks.update_task_status(first["uid"], TaskStatus.VOICING, result={"response": "A"})
    assert asyncio.run(server.send_task_update("a", task))
    assert send(server, "a", **(turn(route) | {"req_id": "busy"}))["status"] == "ABORTED"
    done = server.tasks.update_task_status(first["uid"], TaskStatus.FAILED_ON_VOICEOVER, result={"response": "A"})
    assert asyncio.run(server.send_task_update("a", done))
    second = send(server, "a", **(turn(route) | {"req_id": "next"}))
    assert second["status"] == "PENDING" and second["uid"] != first["uid"]
    assert not asyncio.run(server.send_task_update("a", done))


def test_desktop_stale_history_cannot_deliver_text_or_audio(server):
    from services.session_timeline import SessionTimeline
    route = connect(server, "a", "Sleepy")
    pending = send(server, "a", **turn(route))
    task = server.tasks.update_task_status(pending["uid"], TaskStatus.SUCCESS,
                                           result={"response": "old text", "voiceover_path": "old.wav"})
    runtime = server.sessions.runtime
    runtime.activate(SessionTimeline.create(runtime.repository).branch_id)
    assert not asyncio.run(server.send_task_update("a", task))
    error = server.active_connections["a"].packets[-1]
    assert error["type"] == "error" and error["req_id"] == "same-request"
    assert "old" not in str(error)


@pytest.mark.parametrize("reason", ["missing", "hardcore", "transition"])
def test_desktop_ambiguous_context_rejected_before_echo(server, reason):
    route = connect(server, "a", "Crazy")
    sessions = server.sessions
    if reason == "hardcore":
        sessions.store.register_hardcore(sessions.runtime.timeline.branch.session_id, sessions.runtime.workspace_name)
    elif reason == "transition":
        sessions.store.pending = Mock(return_value={"state": "prepared"})
    else:
        create_task.services().get_optional.side_effect = lambda _: None
    assert send(server, "a", **turn(route))["status"] == "ABORTED"
    server.event_bus.emit.assert_not_called()


def test_desktop_fresh_connection_must_negotiate_its_own_route(server):
    old = connect(server, "a", "Cappie")
    assert send(server, "b", **turn(old))["type"] == "error"
    assert send(server, "b", action="hello", client_role="desktop", character="Cappie")["type"] == "error"
    for field in old:
        packet = turn(old)
        del packet[field]
        assert send(server, "a", **packet)["status"] == "ABORTED"
    with patch("core.services.services"):
        server._forget_client_state("a")
    connect(server, "b", "Cappie")
    assert send(server, "b", **turn(old))["status"] == "ABORTED"
    server.event_bus.emit.assert_not_called()
