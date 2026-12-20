from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Protocol

from core.events import EventBus
from game_connections.game_requests import GameRequest


@dataclass
class RequestContext:
    server: Any
    client_id: str
    writer: Any
    event_bus: EventBus
    client_role: str = ""
    game_request: GameRequest | None = None

    def track_task(self, uid: str) -> None:
        self.server.client_tasks[self.client_id].add(uid)
        if self.game_request is not None:
            self.game_request.uid = uid


class IActionHandler(Protocol):
    async def handle(self, request: Dict[str, Any], ctx: RequestContext) -> None: ...


class ActionRegistry:
    def __init__(self):
        self._handlers: dict[str, IActionHandler] = {}

    def register(self, action: str, handler: IActionHandler) -> None:
        self._handlers[str(action)] = handler

    def get(self, action: str) -> IActionHandler | None:
        return self._handlers.get(str(action))