from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import os

from core.services import services
from core.state_barrier import StateUnavailable
from domain.timeline.errors import InvalidTimelineOperation, TimelineNotFound
from services.unity_sessions import DesktopSandboxAllScope, DesktopSandboxScope, UnitySessions
from services.contracts import GameLinkService


def desktop_revision():
    """Identify a loaded profile even when two databases contain the same branch IDs."""
    return _revision(services().get_optional(UnitySessions))


def _revision(sessions):
    if sessions is None:
        return None
    return sessions.desktop_profile_id, sessions.runtime.selection, sessions.runtime.state.current_ticket()


@dataclass(frozen=True)
class DesktopEdit:
    """A pending editor belongs to one Sandbox selection and one storage directory."""

    revision: tuple | None
    directory: Path
    allowed: bool

    @classmethod
    def capture(cls):
        directory = Path(os.environ.get("NEUROMITA_HISTORIES_DIR") or "Histories").absolute()
        sessions = services().get_optional(UnitySessions)
        revision = _revision(sessions)
        allowed = sessions is None or not (
            sessions.runtime.state.poisoned or sessions.active_requires_exact_actor_memory()
            or sessions.store.pending(sessions.runtime.workspace_name)
        )
        return cls(revision, directory, allowed and revision == _revision(sessions))

    def current(self):
        return self.allowed and self == self.capture()

    def run(self, operation, *args, **kwargs):
        """Recheck after a modal/queue delay and pin the world during the write."""
        sessions = services().get_optional(UnitySessions)
        try:
            with sessions.runtime.state.access() if sessions is not None else nullcontext():
                if sessions is not services().get_optional(UnitySessions) or not self.current():
                    return None
                return operation(*args, **kwargs)
        except StateUnavailable:
            return None


def desktop_hardcore_selected() -> bool:
    sessions = services().get_optional(UnitySessions)
    return sessions is not None and sessions.active_requires_exact_actor_memory()


def desktop_history_only(sessions: UnitySessions | None = None) -> bool:
    """A retained Hardcore branch restricts desktop commands while Unity is connected."""
    if sessions is None:
        sessions = services().get_optional(UnitySessions)
    if sessions is None or not sessions.active_requires_exact_actor_memory():
        return False
    link = services().get_optional(GameLinkService)
    return link is None or link.is_connected()


def desktop_sandbox_scope_current(scope) -> bool:
    sessions = services().get_optional(UnitySessions)
    if sessions is None:
        return False
    try:
        if isinstance(scope, DesktopSandboxAllScope):
            sessions.assert_desktop_sandbox_all_scope(scope)
            return True
        return isinstance(scope, DesktopSandboxScope) and scope == sessions.desktop_sandbox_scope(scope.character_id)
    except (InvalidTimelineOperation, StateUnavailable, TimelineNotFound):
        return False
