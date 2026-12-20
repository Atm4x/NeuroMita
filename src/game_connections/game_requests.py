"""GameLink request identities live on the server loop, across socket reconnects."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from time import monotonic

from core.services import use
from core.state_barrier import StateLease
from managers.task_manager import TaskStatus
from managers.unity_retry_store import UnityRetryStore
from services.contracts import TaskService


@dataclass
class GameRequest:
    digest: bytes
    client: str
    lease: StateLease | None = field(default_factory=StateLease.capture)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    created: float = field(default_factory=monotonic)
    uid: str | None = None


class GameRequests:
    def __init__(self):
        self._entries: OrderedDict[str, GameRequest] = OrderedDict()

    def _expire(self):
        cutoff = monotonic() - UnityRetryStore.MAX_AGE_SECONDS
        while self._entries:
            oldest = next(iter(self._entries.values()))
            if oldest.created >= cutoff or not oldest.ready.is_set():
                break
            self._entries.popitem(last=False)

    async def dispatch(self, request, ctx, handler):
        key = request.get("req_id")

        async def reject(reason):
            await ctx.server._send_aborted_update(
                ctx.client_id, request.get("type", "answer"), request.get("character", ""),
                reason=reason, req_id=key if isinstance(key, (str, int)) else None)

        if not ctx.server.owns_player_input(ctx.client_id):
            return await reject("Only the current game input owner can create tasks")
        if key is None or key == "":
            return await handler.handle(request, ctx)
        if type(key) not in (str, int):
            return await reject("Invalid game request ID")

        # Transport fields change on reconnect. Nested session and actor stamps are semantic.
        packet = {k: v for k, v in request.items() if k not in ("client_role", "session_id")}
        digest = sha256(json.dumps(packet, sort_keys=True, separators=(",", ":")).encode()).digest()
        self._expire()
        identity = str(key)
        entry = self._entries.get(identity)
        if entry is None:
            entry = self._entries[identity] = GameRequest(digest, ctx.client_id)
            ctx.game_request = entry
            try:
                await handler.handle(request, ctx)
            finally:
                if entry.uid is None:
                    self._entries.pop(identity)
                entry.ready.set()
            return

        if entry.digest != digest:
            return await reject("Game request ID reused with different content")
        await entry.ready.wait()
        if (not entry.uid or not ctx.server.owns_player_input(ctx.client_id)
                or (entry.lease is not None and not entry.lease.current)):
            return await reject("Game request is no longer available")
        task = use(TaskService).get_task(entry.uid)
        if task is None or ("hardcore_actor_memory" in task.data and ctx.client_role != "game"):
            return await reject("Game task is unavailable")

        entry.client = ctx.client_id
        ctx.server.client_tasks[ctx.client_id].add(task.uid)
        sent = await ctx.server.send_task_update(ctx.client_id, task)
        retry = task.data.get("unity_retry_message_id")
        if sent and retry and task.status == TaskStatus.SUCCESS:
            character = task.data["character"]
            await asyncio.to_thread(self._complete_retry, character, retry, task.uid)

    @staticmethod
    def _complete_retry(character, message_id, uid):
        record = UnityRetryStore.get(character, message_id)
        if record and record.get("active_task_uid") == uid and record.get("status") == "generated_pending_delivery":
            UnityRetryStore.complete_delivery(character, message_id, uid)

    def routed(self, task):
        """Route only the admitted UID. Keep the original task and its actor stamp intact."""
        entry = self._entries.get(str(task.data.get("req_id")))
        if entry is None or entry.uid != task.uid or entry.client == task.data.get("client_id"):
            return task
        return replace(task, data={**task.data, "client_id": entry.client})
