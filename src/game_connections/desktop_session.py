from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from uuid import uuid4

from core.desktop_context import normalize_desktop_context
from core.state_barrier import StateUnavailable
from domain.timeline import InvalidTimelineOperation, TimelineConflict, TimelineNotFound
from domain.timeline.models import TimelineTurn
from managers.task_manager import TaskStatus
from services.unity_sessions import DesktopSandboxScope, UnitySessions


UNITY_LINE_LIMIT = 262_144
TURN_TIMEOUT_SECONDS = 120
SUPPORTED_CHARACTERS = ("Kind", "Crazy", "Cappie", "Mila", "ShortHair", "Sleepy")


@dataclass(frozen=True)
class DesktopTurn:
    scope: DesktopSandboxScope
    timeline: TimelineTurn
    request_id: str
    history_id: str = field(default_factory=lambda: uuid4().hex)
    deadline: float = field(default_factory=lambda: monotonic() + TURN_TIMEOUT_SECONDS)

    @classmethod
    def capture(cls, sessions: UnitySessions, character: str, request_id: str):
        if sessions is None or sessions.active_requires_exact_actor_memory():
            raise StateUnavailable("Desktop requires an active Sandbox")
        scope = sessions.desktop_sandbox_scope(character)
        timeline = sessions.runtime.capture(character_id=character)
        if (scope.branch_id != timeline.selection.branch_id or scope.observed_selection != timeline.selection
                or scope.context_epoch != timeline.context_epoch):
            raise StateUnavailable("Desktop history changed")
        return cls(scope, timeline, request_id)


@dataclass
class DesktopSession:
    """Connection-local identity, observation request and outstanding dialogue."""

    session_id: str
    character: str
    state: dict = field(default_factory=dict)
    pending: tuple[str, DesktopTurn] | None = None
    seen: set[str] = field(default_factory=set)

    def bind(self, uid: str, turn: DesktopTurn) -> None:
        self.seen.add(turn.request_id)
        self.pending = (uid, turn)

    @staticmethod
    def _voice_file(value) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            path = Path(value).absolute()
            if path.as_posix().startswith("//") or path.suffix.lower() not in {".wav", ".ogg", ".mp3"}:
                return None
            if path.is_file() and path.stat().st_size:
                return str(path)
        except (OSError, ValueError):
            return None
        return None

    def task_update(self, task) -> dict:
        body = task.to_dict()
        body["data"] = {k: v for k, v in body["data"].items() if k in (
            "client_role", "character", "session_id", "req_id", "sender", "participants", "player_message_source"
        )}
        result = body.get("result")
        if isinstance(result, dict) and "voiceover_path" in result:
            body["result"] = result = dict(result)
            supplied = result.pop("voiceover_path")
            if body["status"] == TaskStatus.SUCCESS.value:
                path = self._voice_file(supplied)
                if path:
                    result["voiceover_path"] = path
                else:
                    body["status"] = TaskStatus.FAILED_ON_VOICEOVER.value
        return dict(self.route, type="task_update", uid=task.uid, status=body["status"], body=body)

    def expire_pending(self) -> None:
        if self.pending is not None and monotonic() >= self.pending[1].deadline:
            self.pending = None

    def can_watch(self, sessions: UnitySessions | None) -> bool:
        try:
            if sessions is None or sessions.active_requires_exact_actor_memory():
                return False
            scope = sessions.desktop_sandbox_scope(self.character)
            return scope.branch_id == scope.observed_selection.branch_id
        except (InvalidTimelineOperation, TimelineConflict, TimelineNotFound, StateUnavailable):
            return False

    @property
    def route(self) -> dict:
        return {"client_role": "desktop", "session_id": self.session_id, "character": self.character}

    def matches(self, packet: dict) -> bool:
        return all(packet.get(key, expected) == expected for key, expected in self.route.items()) and (
            packet.get("character_id", self.character) == self.character
        )

    def accepts(self, packet: dict) -> bool:
        return self.matches(packet) and self.route.keys() <= packet.keys()

    def valid_turn(self, packet: dict) -> bool:
        data = packet.get("data")
        context = packet.get("context", {})
        req_id = packet.get("req_id")
        if (not self.accepts(packet) or packet.get("type") != "answer"
                or packet.get("sender") != "Player"
                or packet.get("participants") != ["Player", self.character]
                or "origin_message_id" in packet or packet.get("interim_tool_speech")
                or not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128
                or not isinstance(data, dict) or set(data) != {"message"}
                or not isinstance(context, dict) or context.keys() - {"desktop_mode", "desktop_proactive"}
                or context.get("desktop_mode") is not True or "desktop_proactive" not in context):
            return False
        message = data["message"]
        proactive = context.get("desktop_proactive", False)
        return isinstance(message, str) and (
            (proactive is True and message == "") or (proactive is False and bool(message.strip()))
        )

    def update_state(self, state: dict) -> None:
        self.state = normalize_desktop_context({**state, "watching_screen": state.get("watching_screen") is True})

    def turn_state(self) -> dict:
        return {"_desktop_character": self.character, "_desktop_state": dict(self.state)}
