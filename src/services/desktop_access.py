from core.services import services
from core.state_barrier import StateUnavailable
from domain.timeline.errors import InvalidTimelineOperation, TimelineNotFound
from services.unity_sessions import DesktopSandboxAllScope, DesktopSandboxScope, UnitySessions
from services.contracts import GameLinkService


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
