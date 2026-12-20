"""Game request admission on isolated loopback connections."""
import asyncio
import json
import threading

from test_desktop_tcp import backend, listening
from core.events import Events
from managers.task_manager import TaskStatus
from managers.unity_retry_store import UnityRetryStore
from services.unity_sessions import HardcoreActorMemory
import test_hardcore_dialogue_wire as wire


def dispatched(server):
    return [call.args[1] for call in server.event_bus.emit.call_args_list
            if call.args[0] == Events.Chat.SEND_MESSAGE]


def test_only_owner_can_dispatch_poll_and_receive(backend):
    async def scenario():
        server = backend.server
        async with listening(server) as connect, connect() as old:
            origin = await old.hello()
            started = await old.turn("owner-test")
            uid = started["uid"]
            async with connect() as watcher, connect() as current:
                ack = await watcher.request(action="hello", client_role="observer")
                assert not ack["owns_player_input"]
                await current.hello()
                for peer in (old, watcher):
                    assert (await peer.turn("forbidden"))["status"] == "ABORTED"
                    assert (await peer.request(action="get_task_status", task_uid=uid))["type"] == "error"
                    assert (await peer.request(action="action_receipt", data={}))["type"] == "error"
                assert (await current.request(action="get_task_status", task_uid=uid))["type"] == "error"
                assert not await server.send_task_update(origin, backend.tasks.get_task(uid))
                assert (await current.turn("forbidden"))["status"] == "PENDING"
                assert len(dispatched(server)) == 2
            assert server.primary_client_id() == origin
            assert (await old.turn("owner-test"))["uid"] == uid
    asyncio.run(scenario())


def test_legacy_single_client_without_hello_or_request_id(backend):
    async def scenario():
        async with listening(backend.server) as connect, connect() as legacy:
            packet = dict(action="create_task", character="Kind", type="answer", data={"message": "legacy"})
            first = await legacy.request(**packet)
            second = await legacy.request(**packet)
            assert first["status"] == second["status"] == "PENDING"
            assert first["uid"] != second["uid"]
            async with connect() as other:
                assert (await other.request(**packet))["status"] == "ABORTED"
                assert (await legacy.request(**packet))["status"] == "ABORTED"
            assert len(dispatched(backend.server)) == 2
    asyncio.run(scenario())


def test_reconnect_pending_then_completed_and_conflicting_replays(backend):
    async def scenario():
        server = backend.server
        async with listening(server) as connect:
            async with connect() as original:
                origin = await original.hello()
                started = await original.turn("replay")
                uid = started["uid"]
                assert (await original.turn("replay"))["uid"] == uid
                assert (await original.turn("replay", context={"runtime_events": ["changed"]}))["status"] == "ABORTED"
            async with connect() as resumed:
                current = await resumed.hello()
                assert current != origin
                assert (await resumed.turn("replay", character="Crazy"))["status"] == "ABORTED"
                assert (await resumed.turn("replay", message="different"))["status"] == "ABORTED"
                assert (await resumed.turn("replay"))["uid"] == uid
                assert (await resumed.request(action="get_task_status", task_uid=uid))["uid"] == uid
                done = backend.tasks.update_task_status(uid, TaskStatus.SUCCESS, {"response": "original"})
                assert await server.send_task_update(origin, done)
                received = await resumed.read()
                assert received["body"]["data"]["client_id"] == current
                assert received["body"]["result"]["response"] == "original"
                assert done.data["client_id"] == origin
            async with connect() as last:
                await last.hello()
                replay = await last.turn("replay")
                assert replay["uid"] == uid and replay["status"] == "SUCCESS"
                assert replay["body"]["result"] == received["body"]["result"]
                assert len(dispatched(server)) == 1
    asyncio.run(scenario())


def test_disconnected_delivery_clears_only_the_matching_outbox_record(backend):
    async def scenario():
        server = backend.server
        async with listening(server) as connect:
            async with connect() as old:
                origin = await old.hello()
                uid = (await old.turn("outbox"))["uid"]
            task = backend.tasks.update_task_status(uid, TaskStatus.SUCCESS, {"response": "saved"})
            message_id = task.data["unity_retry_message_id"]
            assert UnityRetryStore.transition("Kind", message_id, expected_statuses={"generating"},
                                              status="generated_pending_delivery", expected_task_uid=uid,
                                              result=task.result)
            assert not await server.send_task_update(origin, task)
            async with connect() as current:
                await current.hello()
                assert (await current.turn("outbox", message="different"))["status"] == "ABORTED"
                assert UnityRetryStore.get("Kind", message_id)["active_task_uid"] == uid
                replay = await current.turn("outbox")
                assert replay["uid"] == uid and replay["body"]["result"] == task.result
                # A subsequent packet also waits for post-delivery outbox cleanup.
                assert (await current.turn("outbox"))["uid"] == uid
                assert UnityRetryStore.get("Kind", message_id) is None
                assert len(dispatched(server)) == 1
    asyncio.run(scenario())


def test_replay_cannot_revive_a_previous_world(backend):
    async def scenario():
        async with listening(backend.server) as connect, connect() as game:
            await game.hello()
            started = await game.turn("previous")
            backend.tasks.update_task_status(started["uid"], TaskStatus.SUCCESS, {"response": "private"})
            with backend.sessions.runtime.state.exclusive(invalidate=True):
                pass
            replay = await game.turn("previous")
            assert replay["status"] == "ABORTED" and not replay["body"]["result"]
            assert len(dispatched(backend.server)) == 1
    asyncio.run(scenario())


def test_hardcore_disconnect_before_pending_and_replay_after_death(backend, monkeypatch):
    async def scenario():
        server = backend.server
        async with listening(server) as connect:
            async with connect() as old:
                await old.hello()

                async def timeline(command, **fields):
                    frame = await old.request(action="timeline", command=command, protocol_version=1, **fields)
                    assert frame["ok"], frame
                    return frame["body"]

                await timeline("prepare", operation_id="new", kind="hardcore_new",
                               expected_branch_id=backend.sessions.runtime.selection.branch_id,
                               snapshot=dict(snapshot_id="sandbox", sha256="a" * 64, version=1, scene="KindHouse"),
                               initial_world=dict(snapshot_id="world", sha256="b" * 64, version=1, scene="KindHouse"))
                run = await timeline("commit", operation_id="new")
                await timeline("ack", operation_id="new")
                actor = dict(session_id=run["target_session_id"], expected_branch_id=run["target_branch_id"],
                             actor_id="kind-a", template_id="Kind")
                bound = await timeline("hardcore_actor_bind", **actor)
                scope = HardcoreActorMemory(bound["session_id"], bound["branch_id"], "kind-a", "Kind", bound["epoch"])
                packet = wire.HardcoreDialogueWireTests.turn_request(scope, "exact-retry")

                async def lose_socket(client, writer, task):
                    writer.close()
                    return False

                with monkeypatch.context() as patch:
                    patch.setattr(server, "_send_hardcore_task_update", lose_socket)
                    old.writer.write((json.dumps(packet) + "\n").encode())
                    await old.writer.drain()
                    assert await asyncio.wait_for(old.reader.readline(), 5) == b""
                assert not dispatched(server)
            async with connect() as game:
                await game.hello()
                first = await game.request(**packet)
                assert first["status"] == "PENDING" and len(dispatched(server)) == 1
                backend.tasks.update_task_status(first["uid"], TaskStatus.SUCCESS, {"response": "private"})
                death = await game.request(action="timeline", command="hardcore_actor_death", protocol_version=1,
                                           operation_id="death", **actor)
                assert death["ok"]
                stale = await game.request(**packet)
                assert stale["status"] in ("CANCELLED", "ABORTED") and not stale["body"]["result"]
                assert "private" not in str(stale)
                assert len(dispatched(server)) == 1
    asyncio.run(scenario())


def test_replay_during_admission_waits_for_one_task(backend, monkeypatch):
    async def scenario():
        server = backend.server
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        retry_entered = asyncio.Event()
        dispatch = server.game_requests.dispatch

        async def watch_dispatch(request, ctx, handler):
            if entered.is_set():
                retry_entered.set()
            await dispatch(request, ctx, handler)

        monkeypatch.setattr(server.game_requests, "dispatch", watch_dispatch)

        def blocked_add(*args):
            loop.call_soon_threadsafe(entered.set)
            return release.wait(5)

        monkeypatch.setattr(UnityRetryStore, "add", blocked_add)
        async with listening(server) as connect, connect() as old:
            await old.hello()
            old.writer.write(b'{"action":"create_task","type":"answer","character":"Kind","sender":"Player",'
                             b'"participants":["Player","Kind"],"data":{"message":"race"},"req_id":"race","context":{}}\n')
            await old.writer.drain()
            await asyncio.wait_for(entered.wait(), 5)
            async with connect() as new:
                await new.hello()
                pending = asyncio.create_task(new.turn("race", message="race"))
                try:
                    await asyncio.wait_for(retry_entered.wait(), 5)
                finally:
                    release.set()
                replay = await pending
                assert replay["status"] == "PENDING"
                calls = dispatched(server)
                assert [chat["task_uid"] for chat in calls] == [replay["uid"]]
    asyncio.run(scenario())
