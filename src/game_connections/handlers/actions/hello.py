from __future__ import annotations

from typing import Any, Dict

from core.services import services
from services.contracts import SettingsService
from game_connections.desktop_session import DesktopSession, SUPPORTED_CHARACTERS
from game_connections.handlers.registry import RequestContext


class HelloAction:
    """Рукопожатие: клиент представляется до того, как участвовать в диалоге.

    Роль решает, кому достаётся голос игрока, а «самое свежее подключение» для
    этого не годится: тестовый клиент или внешняя утилита подключаются последними
    и уводили ход у игры. Роль фиксируется один раз и живёт до разрыва связи.
    """

    async def handle(self, request: Dict[str, Any], ctx: RequestContext) -> None:
        server = ctx.server
        role = server.declare_client_role(ctx.client_id, request.get("client_role"))
        selection = {}
        if role == "desktop":
            character = request.get("character", "Kind")
            session = server.desktop_sessions.get(ctx.client_id)
            if (character not in SUPPORTED_CHARACTERS or request.get("character_id", character) != character
                    or request.get("client_role") != role or request.get("session_id", ctx.client_id) != ctx.client_id
                    or session is not None and session.character != character):
                await server.send_error(ctx.writer, "Invalid Desktop character or session")
                return
            if session is None:
                if any(owner.character == character for owner in server.desktop_sessions.values()):
                    await server.send_error(ctx.writer, "Desktop character already connected")
                    return
                if not server.desktop_sessions:
                    settings = services().get_optional(SettingsService)
                    if settings is not None and not settings.get("DESKTOP_MODE_ACTIVE", False):
                        settings.set("DESKTOP_MODE_ACTIVE", True)
                server.desktop_sessions[ctx.client_id] = DesktopSession(ctx.client_id, character)
            selection["character"] = character
        await server.send_json(ctx.writer, {
            **selection,
            "type": "hello_ack",
            "protocol_version": server.PROTOCOL_VERSION,
            "cartridge_protocol_version": 1,
            "novel_protocol_version": 1,
            "session_id": str(ctx.client_id or ""),
            "client_role": role,
            "owns_player_input": server.owns_player_input(ctx.client_id),
        })
