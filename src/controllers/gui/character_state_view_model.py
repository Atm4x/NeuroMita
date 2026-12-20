from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from controllers.gui.intent_view_model import IntentViewModel
from core.events import Events, get_event_bus
from core.services import services
from core.state_barrier import StateUnavailable
from domain.timeline.errors import TimelineError
from services.desktop_access import desktop_hardcore_selected, desktop_revision, desktop_sandbox_scope_current
from services.unity_sessions import HardcoreActorMemory, UnitySessions
from ui.widgets.character_state_presentation import (
    CharacterParamState,
    CharacterStatePanelState,
    CharacterStatState,
    RefreshCharacterState,
    SelectCharacterStateSource,
)


class CharacterStateViewModel(IntentViewModel[CharacterStatePanelState]):
    def __init__(self, *, current_character, parent=None) -> None:
        super().__init__(CharacterStatePanelState(), parent)
        self._current_character = current_character
        self._source = SelectCharacterStateSource(True)
        self._source_revision = 0
        self._rebuild_requested = True
        bus = get_event_bus()
        for event_name in (
            Events.Character.CURRENT_CHANGED,
            Events.Character.DATA_RELOADED,
            Events.Character.HISTORY_CLEARED,
            Events.Model.ON_SUCCESSFUL_RESPONSE,
        ):
            self.track_subscription(
                bus.subscribe(event_name, self._on_refresh_event, weak=False)
            )

    def dispatch(self, intent: Any) -> None:
        if isinstance(intent, RefreshCharacterState):
            self.refresh(rebuild=bool(intent.rebuild))
        elif isinstance(intent, SelectCharacterStateSource) and intent != self._source:
            self._source = intent
            self._source_revision += 1
            self.set_state(self._empty_snapshot(intent))
            self.refresh(rebuild=True)

    def refresh(self, *, rebuild: bool = False) -> None:
        source = self._source
        revision = self._source_revision
        origin = desktop_revision()
        if not source.enabled or (source.profile_id and (not origin or origin[:2] != (source.profile_id, source.selection))):
            return
        self._rebuild_requested = self._rebuild_requested or bool(rebuild)
        if not self.state.loading:
            self.update_state(loading=True)
        self.run_coalesced(
            "character-state-refresh",
            lambda: self._build_source_snapshot(source),
            lambda result: self._apply_source_snapshot(revision, result) if origin == desktop_revision() else None,
            lambda _error: self.update_state(loading=False) if revision == self._source_revision else None,
        )

    def _build_source_snapshot(self, source):
        if source.hardcore_owner is not None:
            sessions = services().get_optional(UnitySessions)
            unavailable = self._empty_snapshot(source)
            if sessions is None or not source.hardcore_owner:
                return None, unavailable
            try:
                scope = sessions.desktop_hardcore_actor_scope(source.hardcore_branch_id, source.hardcore_owner)
                if scope is None:
                    return None, unavailable
                variables = sessions.desktop_hardcore_actor_variables(scope)
            except (TimelineError, StateUnavailable):
                return None, unavailable
            return scope, self._snapshot_from_variables(unavailable, scope.owner_id, variables)
        if source.sandbox_character_id is None:
            return None, self._build_snapshot() if not desktop_hardcore_selected() else CharacterStatePanelState()
        unavailable = self._empty_snapshot(source)
        sessions = services().get_optional(UnitySessions)
        if sessions is None or not source.sandbox_character_id:
            return None, unavailable
        try:
            scope = sessions.desktop_sandbox_scope(source.sandbox_character_id)
            if source.selection is not None and scope.observed_selection != source.selection:
                return None, unavailable
            saved = sessions.desktop_sandbox_saved_variables(scope)
        except (TimelineError, StateUnavailable):
            return None, unavailable
        if saved is None:
            return scope, unavailable
        checkpoint_time, variables = saved
        return scope, self._snapshot_from_variables(replace(unavailable, checkpoint_time=checkpoint_time), scope.character_id, variables)

    @staticmethod
    def _empty_snapshot(source):
        return CharacterStatePanelState(saved_source=source.sandbox_character_id is not None,
                                        hardcore_source=source.hardcore_owner is not None,
                                        requires_character=source.sandbox_character_id == "" or source.hardcore_owner == "")

    def _snapshot_from_variables(self, state, character_id, variables):
        if not variables:
            return state
        return replace(state, character_id=character_id,
            attitude=self._stat(variables.get, "attitude"), boredom=self._stat(variables.get, "boredom"),
            stress=self._stat(variables.get, "stress"), secret_exposed=bool(variables.get("secretExposed", False)),
            all_variables_text=self._all_variables_text(variables),
        )

    def _apply_source_snapshot(self, revision, result):
        if revision != self._source_revision:
            return
        scope, state = result
        if isinstance(scope, HardcoreActorMemory):
            sessions = services().get_optional(UnitySessions)
            if sessions is None or scope != sessions.desktop_hardcore_actor_scope(scope.branch_id, scope.owner_id):
                state = self._empty_snapshot(self._source)
        elif (scope is not None and not desktop_sandbox_scope_current(scope)
              or not state.saved_source and not state.hardcore_source and desktop_hardcore_selected()):
            state = self._empty_snapshot(self._source)
        self._apply_snapshot(replace(state, revision=self.state.revision + 1))

    def _on_refresh_event(self, event: Any) -> None:
        rebuild = getattr(event, "name", "") in {
            Events.Character.CURRENT_CHANGED,
            Events.Character.DATA_RELOADED,
            Events.Character.HISTORY_CLEARED,
        }
        self._post_ui(lambda: self.refresh(rebuild=rebuild))

    def _build_snapshot(self) -> CharacterStatePanelState:
        character = self._current_character()
        if character is None:
            return CharacterStatePanelState(loading=False)
        variables = dict(getattr(character, "variables", {}) or {})
        character_id = str(getattr(character, "char_id", "") or "")
        custom = tuple(
            item
            for item in (
                self._custom_param_state(param, character, variables)
                for param in list(getattr(character, "custom_params", []) or [])
            )
            if item is not None
        )
        return CharacterStatePanelState(
            character_id=character_id,
            attitude=self._stat(character.get_variable, "attitude"),
            boredom=self._stat(character.get_variable, "boredom"),
            stress=self._stat(character.get_variable, "stress"),
            secret_exposed=bool(variables.get("secretExposed", False)),
            custom_params=custom,
            all_variables_text=self._all_variables_text(variables),
            loading=False,
            revision=self.state.revision + 1,
        )

    def _apply_snapshot(self, state: CharacterStatePanelState) -> None:
        self._rebuild_requested = False
        self.set_state(state)

    @staticmethod
    def _stat(get_variable, key: str) -> CharacterStatState:
        try:
            value = float(get_variable(key, 0.0) or 0.0)
            minimum = float(get_variable(f"{key}_min", 0.0))
            maximum = float(get_variable(f"{key}_max", 100.0))
        except Exception:
            value, minimum, maximum = 0.0, 0.0, 100.0
        return CharacterStatState(value=value, minimum=minimum, maximum=maximum)

    @classmethod
    def _custom_param_state(
        cls,
        param: dict[str, Any],
        character: Any,
        variables: dict[str, Any],
    ) -> CharacterParamState | None:
        name = str(param.get("name") or "").strip()
        if not name:
            return None
        kind = str(param.get("type") or "float").lower()
        value = variables.get(name)
        if kind in ("float", "int"):
            minimum, maximum = cls._custom_bounds(param, character, name)
            try:
                value = float(value or 0.0)
            except (TypeError, ValueError):
                value = 0.0
            return CharacterParamState(name, kind, value, minimum, maximum)
        if kind == "bool":
            return CharacterParamState(name, kind, bool(value))
        return None

    @staticmethod
    def _custom_bounds(
        param: dict[str, Any],
        character: Any,
        name: str,
    ) -> tuple[float, float]:
        for key_min, key_max in (("min", "max"), ("value_min", "value_max")):
            if key_min in param or key_max in param:
                try:
                    return float(param.get(key_min, 0.0)), float(param.get(key_max, 100.0))
                except Exception:
                    pass
        formula = str(param.get("formula") or "")
        match = re.search(
            r"max\(\s*(-?\d+(?:\.\d+)?)\s*,\s*min\(.*?,\s*(-?\d+(?:\.\d+)?)\s*\)",
            formula,
        )
        if match:
            return float(match.group(1)), float(match.group(2))
        try:
            current = float(character.get_variable(name, 0.0) or 0.0)
        except Exception:
            current = 0.0
        upper = 100.0 if current <= 0 else max(100.0, ((int(current) // 50) + 1) * 50.0)
        return 0.0, upper

    @staticmethod
    def _all_variables_text(variables: dict[str, Any]) -> str:
        lines: list[str] = []
        for key in sorted(variables, key=str.lower):
            value = variables[key]
            if isinstance(value, bool):
                text = "true" if value else "false"
            elif value is None:
                text = "None"
            elif isinstance(value, float):
                text = f"{value:.3f}".rstrip("0").rstrip(".")
            elif isinstance(value, str):
                text = (
                    f'"{value}"'
                    if value and (" " in value or "\n" in value or value[0] in "{[#")
                    else value
                )
            else:
                text = str(value)
            if len(text) > 300:
                text = text[:297] + "..."
            lines.append(f"{key}: {text}")
        return "\n".join(lines) if lines else "—"
