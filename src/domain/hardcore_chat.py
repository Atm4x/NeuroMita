"""Read-only desktop references to exact Hardcore timeline replies."""
from dataclasses import dataclass
from typing import NamedTuple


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
