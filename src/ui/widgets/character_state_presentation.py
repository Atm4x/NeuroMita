from __future__ import annotations

from dataclasses import dataclass

from domain.timeline.models import TimelineSelection
from ui.mvvm import UiIntent


@dataclass(frozen=True, slots=True)
class CharacterStatState:
    value: float = 0.0
    minimum: float = 0.0
    maximum: float = 100.0


@dataclass(frozen=True, slots=True)
class CharacterParamState:
    name: str
    kind: str
    value: float | bool | str | None
    minimum: float = 0.0
    maximum: float = 100.0


@dataclass(frozen=True, slots=True)
class CharacterStatePanelState:
    character_id: str = ""
    attitude: CharacterStatState = CharacterStatState()
    boredom: CharacterStatState = CharacterStatState()
    stress: CharacterStatState = CharacterStatState()
    secret_exposed: bool = False
    custom_params: tuple[CharacterParamState, ...] = ()
    all_variables_text: str = "—"
    loading: bool = False
    revision: int = 0
    saved_source: bool = False
    checkpoint_time: str = ""
    hardcore_source: bool = False
    requires_character: bool = False


@dataclass(frozen=True, slots=True)
class RefreshCharacterState(UiIntent):
    rebuild: bool = False


@dataclass(frozen=True, slots=True)
class SelectCharacterStateSource(UiIntent):
    enabled: bool
    sandbox_character_id: str | None = None
    selection: TimelineSelection | None = None
    hardcore_owner: str | None = None
    hardcore_branch_id: str = ""
    profile_id: str = ""
