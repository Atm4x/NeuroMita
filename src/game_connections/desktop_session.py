from dataclasses import dataclass, field
from uuid import uuid4

from core.desktop_context import normalize_desktop_context
from core.state_barrier import StateUnavailable
from domain.timeline.models import TimelineTurn
from services.unity_sessions import DesktopSandboxScope, UnitySessions


SUPPORTED_CHARACTERS = ("Kind", "Crazy", "Cappie", "Mila", "ShortHair", "Sleepy")


@dataclass(frozen=True)
class DesktopTurn:
    scope: DesktopSandboxScope
    timeline: TimelineTurn
    request_id: str
    history_id: str = field(default_factory=lambda: uuid4().hex)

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
        if (self.pending is not None or not self.accepts(packet) or packet.get("type") != "answer"
                or packet.get("sender") != "Player"
                or packet.get("participants") != ["Player", self.character]
                or "origin_message_id" in packet or packet.get("interim_tool_speech")
                or not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 128
                or not isinstance(data, dict) or set(data) != {"message"}
                or not isinstance(context, dict) or context.keys() - {"desktop_mode", "desktop_proactive"}
                or context.get("desktop_mode") is not True):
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
