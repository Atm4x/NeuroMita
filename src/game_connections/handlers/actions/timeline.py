from __future__ import annotations

import asyncio
import logging

from core.services import use
from services.unity_sessions import UnitySessions
from domain.timeline import InvalidTimelineOperation, TimelineConflict
from core.state_barrier import StateUnavailable


logger = logging.getLogger(__name__)


class TimelineAction:
    _READ_ONLY = ("catalog", "hardcore_readiness", "status")

    def _dispatch(self, request, ctx):
        if request.get("command") not in self._READ_ONLY and (
                ctx.client_role != "game" or not ctx.server.owns_player_input(ctx.client_id)):
            raise InvalidTimelineOperation("Only the current game input owner can modify Unity sessions")
        return use(UnitySessions).handle(request)

    async def handle(self, request, ctx):
        response = {"type": "timeline_result", "req_id": request.get("req_id"), "protocol_version": 1}
        try:
            response["body"] = await asyncio.to_thread(self._dispatch, request, ctx)
            response["ok"] = True
        except Exception as exc:
            if not isinstance(exc, (InvalidTimelineOperation, TimelineConflict, StateUnavailable)):
                logger.exception("Timeline command %s failed (operation=%s, request=%s)",
                                 request.get("command"), request.get("operation_id"), request.get("req_id"))
            message = str(exc) if isinstance(exc, (InvalidTimelineOperation, TimelineConflict, StateUnavailable)) else (
                "Не удалось выполнить операцию истории. Проверьте соединение и незавершённые переходы.")
            response.update(ok=False, error=type(exc).__name__,
                            message=message)
        await ctx.server.send_json(ctx.writer, response)
