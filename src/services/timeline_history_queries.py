from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import re
from threading import RLock
from typing import Callable, TypeVar

from core.app_paths import request_context_snapshot_path
from domain.timeline import CausalRelation, EventKind, TimelineNotFound
from domain.timeline.models import require_id
from domain.timeline.ports import TimelineRepository
from domain.timeline.projections import CharacterMessageProjection, KnownEvent
from domain.timeline.time import display_timestamp

T = TypeVar("T")


def message_content_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part["text"] for part in value
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""


@dataclass(slots=True)
class _Entry:
    projection: CharacterMessageProjection
    head: int = 0
    lock: RLock = field(default_factory=RLock)


class TimelineHistoryQueries:
    """Bounded disposable projections for live history paging and identity lookup.

    A cache frontier always names a completed branch prefix. Older snapshots are
    reconstructed separately and never borrow mutable current-world state.
    """

    def __init__(
        self, repository: TimelineRepository, *, max_views: int = 32,
        budget_bytes: int = 32 * 1024 * 1024, budget_facts: int = 100000,
    ):
        self.repository = repository
        self.max_views = max_views
        self.budget_bytes = budget_bytes
        self.budget_facts = budget_facts
        self._guard = RLock()
        self._entries = OrderedDict()

    def _advance(self, entry: _Entry, branch_id: str, character_id: str, head: int) -> None:
        cursor = entry.head
        while True:
            events = self.repository.read(branch_id, observer=character_id, after=cursor, through=head)
            if not events:
                break
            for event in events:
                if event.kind is EventKind.EVENT_OBSERVED:
                    target_id = next(link.event_id for link in event.links if link.relation is CausalRelation.OBSERVES)
                    if target_id not in entry.projection.seen:
                        target = self.repository.get_event(branch_id, target_id)
                        entry.projection.observe(KnownEvent(target, event.sequence))
                entry.projection.observe(KnownEvent(event, event.sequence))
            cursor = events[-1].sequence
        entry.head = head

    def _trim(self):
        with self._guard:
            while self._entries and (
                len(self._entries) > self.max_views
                or sum(entry.projection.estimated_bytes for entry in self._entries.values()) > self.budget_bytes
                or sum(len(entry.projection.seen) for entry in self._entries.values()) > self.budget_facts
            ):
                self._entries.popitem(last=False)

    def _query(self, branch_id: str, character_id: str, through: int | None, operation: Callable[[CharacterMessageProjection], T]) -> T:
        require_id(character_id, "character_id")
        branch = self.repository.get_branch(branch_id)
        head = branch.head_sequence if through is None else min(through, branch.head_sequence)
        key = (branch_id, character_id)
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry(CharacterMessageProjection(character_id))
                self._entries[key] = entry
            self._entries.move_to_end(key)
        with entry.lock:
            if head < entry.head:
                entry = _Entry(CharacterMessageProjection(character_id))
            try:
                if head > entry.head:
                    self._advance(entry, branch_id, character_id, head)
                result = operation(entry.projection)
            except BaseException:
                with self._guard:
                    self._entries.pop(key, None)
                raise
        self._trim()
        return result

    def messages(
        self, branch_id: str, character_id: str, *, through: int | None = None,
        message_ids: set[str] | None = None,
    ) -> tuple[dict, ...]:
        return self._query(branch_id, character_id, through,
                           lambda projection: projection.messages(message_ids=message_ids))

    def message_by_event(self, branch_id: str, character_id: str, event_id: str, *,
                         through: int | None = None) -> dict | None:
        return self._query(branch_id, character_id, through,
                           lambda projection: projection.message_by_event(event_id))

    def reply_details(self, branch_id: str, owner_id: str, event_id: str, *,
                      through: int | None = None) -> dict | None:
        """Return response facts and the snapshot reference for an exact visible reply.

        The caller authorizes the branch and memory owner. Never falls back to
        a different message, owner or branch.
        """
        branch = self.repository.get_branch(branch_id)
        head = branch.head_sequence if through is None else min(through, branch.head_sequence)
        try:
            reply = self.repository.get_event(branch_id, event_id)
        except TimelineNotFound:
            return None
        if (reply.kind is not EventKind.CHARACTER_MESSAGE or reply.actor_id != owner_id
                or (reply.session_id, reply.branch_id) != (branch.session_id, branch_id)
                or owner_id not in reply.observers):
            return None

        # Confirm this reply is still visible and has not been replaced by
        # a revised body before opening the dialog.
        visible = self.message_by_event(branch_id, owner_id, event_id, through=head)
        payload = reply.payload.to_dict()
        original = payload.get("message")
        if not isinstance(original, dict):
            return None
        content = payload.get("content")
        if (not visible or not isinstance(content, str) or not content.strip()
                or visible.get("content") != content
                or visible.get("structured_data") != original.get("structured_data")):
            return None

        # The direct reply relation identifies the actual player utterance.
        # Do not expose a UnityEvent's description: it may be a concatenated
        # internal prompt preview, not structured user-facing game data.
        player_message = ""
        snapshot_id = original.get("context_snapshot_id")
        snapshot_path = request_context_snapshot_path(snapshot_id, hardcore=True)
        world = original.get("context_world")
        through = world.get("through") if isinstance(world, dict) else None
        from_branch = world.get("branch_id") if isinstance(world, dict) else None
        link = next((link for link in reply.links if link.relation is CausalRelation.REPLY_TO), None)
        if link is not None:
            snapshot_for_reply = snapshot_path
            snapshot_path = None
            if from_branch == branch_id and type(through) is int and 0 <= through < reply.sequence:
                try:
                    trigger = self.repository.get_event(branch_id, link.event_id)
                except TimelineNotFound:
                    trigger = None
                if (trigger is not None and trigger.kind is EventKind.PLAYER_MESSAGE
                        and (trigger.session_id, trigger.branch_id) == (branch.session_id, branch_id)
                        and trigger.actor_id == "Player" and trigger.sequence <= through
                        and owner_id in trigger.observers):
                    value = trigger.payload.to_dict().get("content")
                    visible_trigger = self.message_by_event(branch_id, owner_id, trigger.event_id, through=head)
                    if visible_trigger and visible_trigger.get("content") == value:
                        player_message = message_content_text(value)
                        snapshot_path = snapshot_for_reply

        # The timeline deliberately excludes raw response / reasoning and
        # provider dumps. Only names of recorded game intent types are
        # useful here; their arguments and arbitrary nested data stay out.
        structured = original.get("structured_data")
        segments = structured.get("segments") if isinstance(structured, dict) else None
        game_intents = tuple(dict.fromkeys(
            intent["type"] for segment in segments if isinstance(segment, dict)
            for intent in (segment.get("intents") if isinstance(segment.get("intents"), list) else ())
            if isinstance(intent, dict) and isinstance(intent.get("type"), str)
            and re.fullmatch(r"[a-z][a-z0-9_.-]{0,80}", intent["type"])
        )) if isinstance(segments, list) else ()
        if not player_message and not game_intents and snapshot_path is None:
            return None
        result = {
            "response": content,
            "response_timestamp": display_timestamp(reply.occurred_at),
            "player_message": player_message,
            "game_intents": game_intents,
        }
        if snapshot_path is not None:
            result["context_snapshot_id"] = snapshot_id
        return result

    def page(self, branch_id: str, character_id: str, *, limit: int, offset: int = 0) -> tuple[dict, ...]:
        if type(limit) is not int or type(offset) is not int or limit <= 0 or offset < 0:
            return ()
        return self._query(branch_id, character_id, None, lambda projection: projection.page(limit, offset))

    def combined_page(self, branch_id: str, character_ids: tuple[str, ...], *, through: int,
                      limit: int, offset: int = 0) -> tuple[int, tuple[dict, ...]]:
        if limit <= 0 or offset < 0:
            return 0, ()
        records = {}
        for character_id in character_ids:
            visible = self._query(branch_id, character_id, through, CharacterMessageProjection.visible_records)
            for record in visible:
                # The author's projection takes precedence when a shared reply has several views.
                if record.event_id not in records or record.speaker == character_id:
                    records[record.event_id] = record
        ordered = sorted(records.values(), key=lambda record: record.sequence)
        end = max(0, len(ordered) - offset)
        return len(ordered), tuple(record.document.to_dict() for record in ordered[max(0, end - limit):end])

    def page_before(
        self, branch_id: str, character_id: str, *, limit: int, speakers: frozenset[str],
        before_sequence: int | None = None, through: int | None = None,
    ) -> tuple[dict, ...]:
        if (type(limit) is not int or limit <= 0
                or (before_sequence is not None and (type(before_sequence) is not int or before_sequence <= 0))):
            return ()
        return self._query(
            branch_id, character_id, through,
            lambda projection: projection.page_before(limit=limit, before_sequence=before_sequence, speakers=speakers),
        )

    def count(self, branch_id: str, character_id: str) -> int:
        return self._query(branch_id, character_id, None, lambda projection: projection.count)

    def contains(self, branch_id: str, character_id: str, message_id: str) -> bool:
        return self._query(branch_id, character_id, None, lambda projection: projection.contains(message_id))
