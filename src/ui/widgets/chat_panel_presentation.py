from __future__ import annotations

from dataclasses import dataclass
from collections import Counter
from collections.abc import Callable
from typing import Any

from domain.hardcore_chat import HardcoreReplyRef, HardcoreTranscriptCursor, HardcoreTranscriptRow
from domain.timeline.models import TimelineSelection
from ui.mvvm import UiEffect, UiIntent
from services.contracts import ASRCaptureState, DialogueRuntimeSnapshot


def sandbox_perspective_items(characters):
    return [("Все Миты", "All Mitas", ""), *characters]


def hardcore_perspective_items(roster):
    counts = Counter(template for _, template in roster)
    display_number: Counter[str] = Counter()
    items = [("Все Миты", "All Mitas", "")]
    for owner_id, template in roster:
        display_number[template] += 1
        label = f"{template} · {display_number[template]}" if counts[template] > 1 else template
        items.append((label, label, owner_id))
    return items


@dataclass(frozen=True, slots=True)
class ChatPanelState:
    character_id: str = ""
    blocked: bool = False
    warning: str = ""
    settings_category: str = "api"
    backend_ready: bool = False
    can_send: bool = False
    active_generation_count: int = 0
    has_text: bool = False
    staged_count: int = 0
    revision: int = 0
    dialogue_snapshot: DialogueRuntimeSnapshot | None = None
    capture: ASRCaptureState = ASRCaptureState()
    capture_owned: bool = False
    hardcore_active: bool = False
    hardcore_live: bool = True
    hardcore_selected: bool | None = None
    sandbox_history_character: str = ""
    sandbox_history_characters: tuple[str, ...] = ()
    sandbox_all: bool = False
    session_selection: TimelineSelection | None = None
    profile_id: str = ""
    mode_revision: int = 0
    hardcore_transcript: tuple[HardcoreTranscriptRow, ...] = ()
    hardcore_roster: tuple[tuple[str, str], ...] = ()
    hardcore_owner: str = ""
    hardcore_cursor: HardcoreTranscriptCursor | None = None
    hardcore_loading_older: bool = False
    hardcore_navigation_revision: int = 0
    hardcore_projection_id: str = ""
    hardcore_older: HardcoreTranscriptCursor | None = None
    chat_font_size: int = 12
    chat_max_bubble_width: int = 600
    show_chat_timestamps: bool = True

    @property
    def show_hardcore(self) -> bool:
        return (self.hardcore_active and self.hardcore_live
                if self.hardcore_selected is None else self.hardcore_selected)

    @property
    def read_only(self) -> bool:
        return (self.hardcore_active and self.hardcore_live) or self.show_hardcore or self.show_sandbox_all

    @property
    def show_sandbox_all(self) -> bool:
        return self.sandbox_all and not self.show_hardcore

    @property
    def show_scoped_sandbox(self) -> bool:
        return not self.show_hardcore and (self.hardcore_active or self.sandbox_all)

    @property
    def asr_busy(self) -> bool:
        return self.capture.enabled and self.capture.phase == "recognizing"

    @property
    def can_submit(self) -> bool:
        return (self.can_send and not self.read_only and not self.asr_busy
                and (not self.show_scoped_sandbox or (self.has_text and not self.staged_count)))


@dataclass(frozen=True, slots=True)
class ChatMicrophoneToggled(UiIntent):
    pass


@dataclass(frozen=True, slots=True)
class ChatPanelActions:
    reload_history: Callable[[], Any]
    clear_chat: Callable[[], Any]
    send_message: Callable[[], Any]
    cancel_active_generations: Callable[[], Any]
    open_settings: Callable[[str], Any]
    show_image: Callable[[bytes], Any]
    surface_ready: Callable[[Any], Any]
    enter_sandbox_view: Callable[[], Any] | None = None


@dataclass(frozen=True, slots=True)
class ChatHistorySelected(UiIntent):
    hardcore: bool


@dataclass(frozen=True, slots=True)
class ChatSandboxPerspectiveSelected(UiIntent):
    character_id: str


@dataclass(frozen=True, slots=True)
class ChatHardcorePerspectiveSelected(UiIntent):
    owner_id: str


@dataclass(frozen=True, slots=True)
class ChatHardcorePageRequested(UiIntent):
    older: bool


@dataclass(frozen=True, slots=True)
class ChatHardcoreReplyContextRequested(UiIntent):
    ref: HardcoreReplyRef


@dataclass(frozen=True, slots=True)
class ChatHardcoreReplyContextLoaded(UiEffect):
    data: dict[str, Any] | None
    ref: HardcoreReplyRef


@dataclass(frozen=True, slots=True)
class ChatRefreshHardcore(UiIntent):
    reload: bool = False


@dataclass(frozen=True, slots=True)
class ChatPanelActivated(UiIntent):
    pass


@dataclass(frozen=True, slots=True)
class ChatInputChanged(UiIntent):
    has_text: bool
    staged_count: int


@dataclass(frozen=True, slots=True)
class ChatOpenHistoryRequested(UiIntent):
    character_id: str = ""


@dataclass(frozen=True, slots=True)
class ChatStageFilesRequested(UiIntent):
    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ChatStageImageRequested(UiIntent):
    image_data: bytes


@dataclass(frozen=True, slots=True)
class ChatClearStagedRequested(UiIntent):
    pass


@dataclass(frozen=True, slots=True)
class ChatCaptureScreenRequested(UiIntent):
    pass


@dataclass(frozen=True, slots=True)
class ChatImagesStaged(UiEffect):
    images: tuple[bytes, ...]


@dataclass(frozen=True, slots=True)
class ChatStagedCleared(UiEffect):
    pass


@dataclass(frozen=True, slots=True)
class ChatShowError(UiEffect):
    title: str
    message: str
