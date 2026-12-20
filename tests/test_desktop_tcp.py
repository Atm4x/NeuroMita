"""Exercise the Unity Desktop wire on a private IPv4 loopback port, without a model or screen."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from controllers.desktop_watch_controller import DesktopWatchController
from core import services as registry
from core.events import Events
from core.state_barrier import StateBarrier
from game_connections.server import ChatServerNew
from infrastructure.timeline.restoration import SQLiteRestorationJournal
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from managers.task_manager import TaskManager, TaskStatus
from services.contracts import CharacterRegistry, DesktopWatchService, GameLinkService, SettingsService, TaskService
from services.game_link_service import ServerGameLinkService
from services.session_restoration import SessionRestoration
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import UnitySessions
from test_unity_sessions import Cell


class Frames:
    def __init__(self):
        self.running = False
        self.frames = []

    def start_capture(self, **kwargs):
        self.running = True
        self.frames.append(b"synthetic frame")

    def stop_capture(self):
        self.running = False

    def is_running(self):
        return self.running

    def clear_history(self):
        self.frames.clear()

    def get_recent_frames(self, limit):
        return self.frames[-limit:]


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("BASE", "HISTORIES", "PROMPTS", "CHECKPOINTS"):
        monkeypatch.setenv(f"NEUROMITA_{name}_DIR", str(tmp_path / name))
    services = registry.ServiceRegistry()
    monkeypatch.setattr(registry, "_registry", services)
    db = tmp_path / "test.sqlite"
    repo = SQLiteTimelineRepository(db)
    runtime = SessionTimelineRuntime(repo, repo)
    restoration = SessionRestoration(runtime, (Cell(),), SQLiteRestorationJournal(lambda: sqlite3.connect(db)))
    restoration.recover()
    sessions = UnitySessions(restoration, SQLiteUnitySessions(lambda: sqlite3.connect(db)))
    services.register(StateBarrier, runtime.state)
    services.register(UnitySessions, sessions)
    services.register(CharacterRegistry, Mock(spec=CharacterRegistry))
    tasks = TaskManager()
    services.register(TaskService, Mock(spec=TaskService, wraps=tasks))
    link = ServerGameLinkService()
    services.register(GameLinkService, link)

    values = {"DESKTOP_MODE_ACTIVE": False, "DESKTOP_WATCH_ENABLED": False, "ENABLE_IMAGE_ANALYSIS": False}
    settings = Mock(spec=SettingsService)
    settings.get.side_effect = values.get
    def change(key, value):
        values[key] = value
        watch._on_setting_changed(SimpleNamespace(key=key))
    settings.set.side_effect = change
    services.register(SettingsService, settings)
    frames = Frames()
    monkeypatch.setattr("controllers.desktop_watch_controller.ScreenCapture", lambda: frames)
    watch = DesktopWatchController(settings)
    services.register(DesktopWatchService, watch)
    server = ChatServerNew(host="127.0.0.1", port=0)
    server.event_bus = Mock()
    link.attach_owner_probe(server.primary_client_id)
    link.attach_probe(server.has_game_connection)
    try:
        yield SimpleNamespace(server=server, link=link, tasks=tasks, sessions=sessions,
                              settings=settings, frames=frames, watch=watch)
    finally:
        watch.shutdown()


class Peer:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.route = {}

    async def read(self):
        line = await asyncio.wait_for(self.reader.readline(), 5)
        assert line.endswith(b"\n")
        return json.loads(line.decode("utf-8"))

    async def request(self, **packet):
        self.writer.write((json.dumps(self.route | packet, ensure_ascii=False) + "\n").encode())
        await self.writer.drain()
        return await self.read()

    async def hello(self, character=None):
        self.route = ({"client_role": "desktop", "character": character}
                      if character else {"client_role": "game"})
        ack = await self.request(action="hello")
        assert ack["type"] == "hello_ack" and self.route.items() <= ack.items(), ack
        assert ack["owns_player_input"] is (character is None)
        assert ack["session_id"]
        self.route["session_id"] = ack["session_id"]
        return ack["session_id"]

    async def watch(self, requested):
        ack = await self.request(action="desktop_state", desktop_state={
            "appearance": "full_body", "activity": "idle", "last_event": "",
            "anchor_x": 0.3, "anchor_y": 0.8, "window_width": 400, "window_height": 600,
            "screen_width": 1920, "screen_height": 1080, "seated_on": "", "cursor_follow": True,
            "voice_input": False, "watching_screen": requested,
        })
        assert ack["type"] == "desktop_state_ack" and self.route.items() <= ack.items(), ack
        return ack["watching"]

    async def turn(self, req_id, message="Привет", **overrides):
        character = self.route.get("character", "Kind")
        packet = dict(action="create_task", type="answer", character=character, sender="Player",
                      participants=["Player", character], req_id=req_id, data={"message": message},
                      context={"desktop_mode": True, "desktop_proactive": not message} if "character" in self.route else {})
        return await self.request(**(packet | overrides))


@asynccontextmanager
async def listening(server):
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    server._loop = loop
    runner = asyncio.create_task(server.start_async())
    try:
        async with asyncio.timeout(5):
            while not server.running:
                if runner.done():
                    await runner
                await asyncio.sleep(0.01)
        port = server.server.sockets[0].getsockname()[1]

        @asynccontextmanager
        async def connect():
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            peer = Peer(reader, writer)
            try:
                yield peer
            finally:
                writer.close()
                await writer.wait_closed()
                async with asyncio.timeout(5):
                    while peer.route.get("session_id") in server.active_connections:
                        await asyncio.sleep(0.01)

        yield connect
    finally:
        await server._async_stop()
        await runner


def test_desktop_tcp_handshake_before_settings_and_ownership(backend):
    async def scenario():
        server = backend.server
        def connected(online, client):
            if online:
                server.schedule_send_loaded_settings(client, {"game_only": True})
        server.set_connection_callback(connected)
        async with listening(server) as connect, connect() as desktop:
            async with asyncio.timeout(5):
                while not server.active_connections:
                    await asyncio.sleep(0.01)
            assert not server.primary_client_id()
            await desktop.hello("ShortHair")
            assert await desktop.watch(False) is False
            async with connect() as game:
                owner = await game.hello()
                assert (await game.read())["type"] == "loaded_settings"
                assert backend.link.player_turn_owner() == owner
                assert await desktop.watch(False) is False
            assert not backend.link.player_turn_owner()
            assert await desktop.watch(False) is False
    asyncio.run(scenario())


async def deliver(backend, peer, update, status, **result):
    task = backend.tasks.update_task_status(update["uid"], status, result=result)
    sent = backend.server.schedule_send_task_update(peer.route["session_id"], task)
    assert await asyncio.wrap_future(sent)
    reply = await peer.read()
    assert reply["type"] == "task_update"
    assert reply["uid"] == reply["body"]["uid"] == update["uid"]
    assert reply["status"] == reply["body"]["status"] == status.value
    assert reply["body"]["data"]["req_id"] == update["body"]["data"]["req_id"]
    if peer.route["client_role"] == "desktop":
        assert peer.route.items() <= reply.items()
    return reply["body"]["result"]


def test_desktop_tcp_routes_replays_reconnect_and_hardcore(backend):
    async def scenario():
        server = backend.server
        async with listening(server) as connect, connect() as game:
            owner = await game.hello()
            async with connect() as desktop:
                old = await desktop.hello("Mila")
                assert owner == backend.link.player_turn_owner()
                asr = server.schedule_send_asr_text(client_id=old, text="game only", utterance_id="game-asr")
                assert not await asyncio.wrap_future(asr)
                asr = server.schedule_send_asr_text(client_id=owner, text="game only", utterance_id="game-asr")
                assert await asyncio.wrap_future(asr)
                assert (await game.read())["text"] == "game only"
                async with connect() as other:
                    denied = await other.request(action="hello", client_role="desktop", character="Mila")
                    assert denied["type"] == "error"
                assert (await desktop.request(action="hello", character="Crazy"))["type"] == "error"
                assert (await desktop.request(action="hello", client_role="game"))["type"] == "error"
                assert (await desktop.turn("spoof", character="Kind"))["status"] == "ABORTED"
                assert (await desktop.request(action="timeline", command="status"))["type"] == "error"
                assert (await desktop.request(action="asr_ptt_state", active=True, generation=1,
                                              cancelled=False))["type"] == "error"
                assert (await game.turn("occupied", character="Mila", participants=["Player", "Mila"]))["status"] == "ABORTED"
                server.event_bus.emit.assert_not_called()
                game_task = await game.turn("same")
                first = await desktop.turn("same")
                assert first["status"] == game_task["status"] == "PENDING"
                assert first["uid"] != game_task["uid"]
                assert backend.link.unity_target_character_id() == "Kind"
                count = server.event_bus.emit.call_count
                assert (await desktop.turn("same"))["uid"] == first["uid"]
                assert server.event_bus.emit.call_count == count
                assert (await desktop.turn("busy"))["status"] == "ABORTED"
                await deliver(backend, desktop, first, TaskStatus.VOICING, response="Мила")
                assert (await deliver(backend, game, game_task, TaskStatus.SUCCESS, response="Kind"))["response"] == "Kind"
                result = await deliver(backend, desktop, first, TaskStatus.FAILED_ON_VOICEOVER, response="Мила")
                assert result["response"] == "Мила"
                count = server.event_bus.emit.call_count
                assert (await desktop.turn("same"))["status"] == "ABORTED"
                assert server.event_bus.emit.call_count == count
                abandoned = await desktop.turn("late", "")
                assert abandoned["status"] == "PENDING"
                assert server.event_bus.emit.call_args.args[0] == Events.Chat.SEND_MESSAGE
                assert server.event_bus.emit.call_args.args[1]["user_input"] == ""
            async with connect() as fresh:
                new = await fresh.hello("Crazy")
                assert new != old and backend.link.player_turn_owner() == owner
                assert (await fresh.turn("late", session_id=old))["status"] == "ABORTED"
                late = backend.tasks.update_task_status(abandoned["uid"], TaskStatus.SUCCESS, result={"response": "old"})
                assert not await server.send_task_update(old, late)
                assert not await server.send_task_update(new, late)
                current = await fresh.turn("late")
                assert current["status"] == "PENDING"
                backend.settings.set("ENABLE_IMAGE_ANALYSIS", True)
                backend.settings.set("DESKTOP_WATCH_ENABLED", True)
                assert await fresh.watch(True) is True
                runtime = backend.sessions.runtime
                for command in ("prepare", "commit", "ack"):
                    extra = dict(kind="hardcore_new", expected_branch_id=runtime.selection.branch_id,
                                 snapshot=dict(snapshot_id="sandbox", sha256="a"*64, version=1, scene="KindHouse"),
                                 initial_world=dict(snapshot_id="initial", sha256="b"*64, version=1, scene="KindHouse"))
                    response = await game.request(action="timeline", command=command, protocol_version=1,
                                                  req_id=command, operation_id="hc", **(extra if command == "prepare" else {}))
                    assert response["ok"], response
                assert backend.sessions.active_requires_exact_actor_memory()
                assert not backend.frames.frames and not backend.frames.running
                stale = backend.tasks.update_task_status(current["uid"], TaskStatus.SUCCESS,
                                                         result={"response": "stale Sandbox"})
                assert not await server.send_task_update(new, stale)
                error = await fresh.read()
                assert error["type"] == "error" and error["req_id"] == "late" and "result" not in error
                count = server.event_bus.emit.call_count
                assert (await fresh.turn("hc"))["status"] == "ABORTED"
                assert server.event_bus.emit.call_count == count
                assert await fresh.watch(True) is False
                assert backend.link.player_turn_owner() == owner
    asyncio.run(scenario())


def test_desktop_tcp_watch_consent_and_disconnect(backend):
    async def scenario():
        async with listening(backend.server) as connect, connect() as a:
            await a.hello("Kind")
            assert await a.watch(True) is False
            backend.settings.set("ENABLE_IMAGE_ANALYSIS", True)
            assert await a.watch(True) is False
            backend.settings.set("DESKTOP_WATCH_ENABLED", True)
            assert await a.watch(True) is True
            assert backend.watch.desktop_frames() == [b"synthetic frame"]
            for key in ("ENABLE_IMAGE_ANALYSIS", "DESKTOP_WATCH_ENABLED", "DESKTOP_MODE_ACTIVE"):
                backend.settings.set(key, False)
                assert not backend.frames.frames
                assert await a.watch(True) is False, key
                backend.settings.set(key, True)
                assert await a.watch(True) is True
            async with connect() as b:
                await b.hello("Sleepy")
                assert await b.watch(True) is True
                assert await a.watch(False) is True
                assert await b.watch(False) is False
                assert not backend.frames.frames
                assert await b.watch(True) is True
            assert not backend.frames.frames and not backend.frames.running
            async with connect() as b:
                await b.hello("Sleepy")
                assert await b.watch(False) is False
            assert await a.watch(True) is True
        assert not backend.frames.frames and not backend.frames.running
    asyncio.run(scenario())


def test_desktop_tcp_timeout_does_not_block_the_next_turn(backend, monkeypatch):
    async def scenario():
        async with listening(backend.server) as connect, connect() as desktop:
            client = await desktop.hello("ShortHair")
            now = Mock(return_value=1000.0)
            monkeypatch.setattr("game_connections.desktop_session.monotonic", now)
            old = await desktop.turn("expired")
            now.return_value += 121
            new = await desktop.turn("new")
            assert old["status"] == new["status"] == "PENDING"
            late = backend.tasks.update_task_status(old["uid"], TaskStatus.SUCCESS, result={"response": "old"})
            assert not await backend.server.send_task_update(client, late)
            result = await deliver(backend, desktop, new, TaskStatus.SUCCESS, response="new")
            assert result["response"] == "new"
    asyncio.run(scenario())


def test_desktop_tcp_unavailable_audio_and_oversized_reply(backend, monkeypatch):
    async def scenario():
        async with listening(backend.server) as connect, connect() as desktop:
            client = await desktop.hello("Cappie")
            pending = await desktop.turn("no-audio")
            failed = backend.tasks.update_task_status(pending["uid"], TaskStatus.SUCCESS,
                                                       result={"response": "Текст", "voiceover_path": "missing.wav"})
            assert await backend.server.send_task_update(client, failed)
            reply = await desktop.read()
            assert reply["status"] == reply["body"]["status"] == "FAILED_ON_VOICEOVER"
            assert reply["body"]["result"] == {"response": "Текст"}
            assert failed.result["voiceover_path"] == "missing.wav"
            pending = await desktop.turn("long")
            large = backend.tasks.update_task_status(pending["uid"], TaskStatus.SUCCESS,
                                                      result={"response": "🙂" * 800})
            with monkeypatch.context() as limit:
                limit.setattr("game_connections.server.UNITY_LINE_LIMIT", 1500)
                assert not await backend.server.send_task_update(client, large)
            error = await desktop.read()
            assert error["type"] == "error" and error["req_id"] == "long"
            assert (await desktop.turn("after-error"))["status"] == "PENDING"
    asyncio.run(scenario())
