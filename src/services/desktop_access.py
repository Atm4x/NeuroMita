from core.services import services
from core.state_barrier import StateUnavailable
from domain.timeline.errors import InvalidTimelineOperation, TimelineNotFound
from services.unity_sessions import DesktopSandboxScope, UnitySessions


def desktop_history_only() -> bool:
    """Resolve desktop command access from the currently selected Unity session."""
    sessions = services().get_optional(UnitySessions)
    return sessions is not None and sessions.active_requires_exact_actor_memory()


def desktop_sandbox_scope_current(scope) -> bool:
    sessions = services().get_optional(UnitySessions)
    if sessions is None or not isinstance(scope, DesktopSandboxScope):
        return False
    try:
        return scope == sessions.desktop_sandbox_scope(scope.character_id)
    except (InvalidTimelineOperation, StateUnavailable, TimelineNotFound):
        return False
