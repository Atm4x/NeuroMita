from __future__ import annotations

from typing import Any, Dict

from core.services import services
from game_connections.handlers.registry import RequestContext
from services.contracts import DesktopWatchService
from services.unity_sessions import UnitySessions


class DesktopStateAction:
    """Состояние desktop-оверлея: позиция окна, активность, включена ли слежка.

    Оверлей присылает его при подключении, при изменениях и раз в несколько
    секунд как heartbeat. Захват требует явного watching_screen и разрешений
    настроек; подключение само по себе его не запускает.
    """

    async def handle(self, request: Dict[str, Any], ctx: RequestContext) -> None:
        server = ctx.server
        session = server.desktop_sessions.get(ctx.client_id)
        state = request.get("desktop_state")
        if (ctx.client_role != "desktop" or session is None or not session.accepts(request)
                or not isinstance(state, dict) or not session.matches(state)
                or type(state.get("watching_screen")) is not bool):
            await server.send_error(ctx.writer, "Invalid Desktop state route")
            return
        session.update_state(state)

        watch = services().get_optional(DesktopWatchService)
        sessions = services().get_optional(UnitySessions)
        requested = session.state["watching_screen"] and session.can_watch(sessions)
        effective = server.set_desktop_watch_request(ctx.client_id, requested)
        if watch is not None:
            watch.apply_desktop_state({**session.state, "watching_screen": effective})
        await server.send_json(ctx.writer, {
            "type": "desktop_state_ack",
            **session.route,
            "desktop_state": session.state,
            "watching": watch is not None and watch.is_watching() is True,
        })
