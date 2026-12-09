"""Read-only desktop references to exact Hardcore timeline replies."""
from dataclasses import dataclass
from typing import NamedTuple


HARDCORE_CHAT_PAGE_SIZE = 50


@dataclass(frozen=True, slots=True)
class HardcoreReplyRef:
    session_id: str
    branch_id: str
    owner_id: str
    event_id: str


class HardcoreTranscriptRow(NamedTuple):
    sequence: int
    time: str
    speaker: str
    content: str
    reply: HardcoreReplyRef | None = None


@dataclass(frozen=True, slots=True)
class HardcoreTranscriptCursor:
    session_id: str
    branch_id: str
    owners: tuple[str, ...]
    before_sequence: int


@dataclass(frozen=True, slots=True)
class HardcoreTranscriptPage:
    rows: tuple[HardcoreTranscriptRow, ...] = ()
    cursor: HardcoreTranscriptCursor | None = None
    older: HardcoreTranscriptCursor | None = None
