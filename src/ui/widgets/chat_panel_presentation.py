from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
from typing import Any

from domain.hardcore_chat import HardcoreReplyRef, HardcoreTranscriptCursor, HardcoreTranscriptRow
from ui.mvvm import UiEffect, UiIntent
from services.contracts import ASRCaptureState, DialogueRuntimeSnapshot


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
    hardcore_selected: bool = False
    hardcore_active: bool = False
    sandbox_selected: bool = False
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
    def read_only(self) -> bool:
        return self.hardcore_selected or (self.hardcore_active and not self.sandbox_selected)

    @property
    def composer_locked(self) -> bool:
        # Until the native request path can pin a Sandbox turn, never send a
        # desktop turn to the ambient game branch.
        return self.read_only or self.hardcore_active

    @property
    def asr_busy(self) -> bool:
        return self.capture.enabled and self.capture.phase == "recognizing"

    @property
    def can_submit(self) -> bool:
        return self.can_send and not self.read_only and not self.asr_busy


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
class ChatModeSelected(UiIntent):
    hardcore: bool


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
    pass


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
