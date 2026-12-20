from __future__ import annotations

from dataclasses import asdict, dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
import re
import sqlite3
from threading import RLock, get_ident
from uuid import NAMESPACE_URL, uuid4, uuid5

from core.app_paths import request_context_snapshot_path
from domain.hardcore_chat import (
    HARDCORE_CHAT_PAGE_SIZE, HardcoreReplyRef, HardcoreTranscriptCursor, HardcoreTranscriptPage, HardcoreTranscriptRow,
)
from domain.timeline import EventKind, InvalidTimelineOperation, JsonDocument, TimelineConflict, TimelineNotFound
from domain.timeline.models import TimelineSelection
from .session_timeline import SessionTimeline
from .timeline_history_queries import message_content_text
from .timeline_runtime import SessionTimelineRuntime
from .unity_timeline import UnityTimelineIngress
from core.state_barrier import StateUnavailable


@dataclass(frozen=True, slots=True)
class DesktopSandboxScope:
    """Local chat target; not a Unity actor lease or a selection change."""

    observed_selection: TimelineSelection
    session_id: str
    branch_id: str
    character_id: str
    context_epoch: int
    profile_id: str


@dataclass(frozen=True, slots=True)
class DesktopSandboxAllScope:
    observed_selection: TimelineSelection
    branch_id: str
    character_epochs: tuple[tuple[str, int], ...]
    through: int
    profile_id: str


class _PinnedDesktopSandbox:
    """The normal conversation runtime can select only this verified branch."""

    def __init__(self, sessions, scope, *, desktop_write=False):
        self._sessions, self._scope = sessions, scope
        self._desktop_write = desktop_write

    def selection(self, workspace: str) -> TimelineSelection:
        # Called under the application's StateBarrier by timeline mutations.
        # Never acquire UnitySessions._lock here; a Unity transition holds it
        # while it waits for the barrier to drain.
        session, scope = self._sessions, self._scope
        if self._desktop_write:
            session.assert_desktop_sandbox_write_scope(scope)
        else:
            session.assert_desktop_sandbox_scope(scope)
        return TimelineSelection(scope.branch_id, scope.observed_selection.generation)

    def select(self, workspace, branch_id, *, expected):
        raise InvalidTimelineOperation("Desktop Sandbox cannot change the active Unity selection")


@dataclass(frozen=True, slots=True)
class HardcoreActorMemory:
    session_id: str
    branch_id: str
    actor_id: str
    template_id: str
    epoch: int

    @classmethod
    def from_wire(cls, value):
        if not isinstance(value, dict):
            raise InvalidTimelineOperation("Missing exact Hardcore actor identity")
        epoch = value.get("epoch")
        if type(epoch) is not int or not 0 <= epoch <= 2_147_483_647:
            raise InvalidTimelineOperation("Invalid Hardcore memory epoch")
        return cls(*(UnitySessions._identity(value.get(key)) for key in
                     ("session_id", "branch_id", "actor_instance_id", "character_id")), epoch)

    def to_wire(self):
        return {"session_id": self.session_id, "branch_id": self.branch_id,
                "actor_instance_id": self.actor_id, "character_id": self.template_id, "epoch": self.epoch}

    @property
    def owner_id(self):
        scope = JsonDocument({"session_id": self.session_id, "instance_id": self.actor_id}).canonical
        return f"hc_actor_{sha256(scope.encode()).hexdigest()}_{self.epoch}"


class UnitySessions:
    """A durable handshake around the existing Python restoration coordinator."""

    def __init__(self, restoration, store, provider_health=None, *, direct_text_preview=False):
        self.restoration, self.store = restoration, store
        self.provider_health = provider_health
        self.direct_text_preview = direct_text_preview is True
        self.runtime = restoration.runtime
        self.desktop_profile_id = uuid4().hex
        self._lock = RLock()
        self._control_owner = ContextVar("unity_session_control", default=None)
        self.restoration.transition_guard = self._admit_restoration
        self.restoration.branch_policy_guard = self._admit_branch_policy
        self.restoration.allow_origin_checkpoint = self._allows_origin_checkpoint
        self.restoration.allows_forward_event = self._is_exact_actor_overlay
        self.runtime.branch_admission = self._admit_live_branch
        if store.pending(self.runtime.workspace_name):
            self.runtime.state.poison("Unity session transition requires reconciliation")

    @staticmethod
    def _identity(value):
        if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
            raise InvalidTimelineOperation("Invalid operation identity")
        return value

    @staticmethod
    def _name(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            raise InvalidTimelineOperation("A name must contain 1 to 120 characters")
        return value.strip()

    @staticmethod
    def _legacy_id(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 128 or any(ord(c) < 32 for c in value):
            raise InvalidTimelineOperation("Invalid legacy save identity")
        return value

    @staticmethod
    def _snapshot(value):
        if (not isinstance(value, dict) or set(value) != {"snapshot_id", "sha256", "version", "scene"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", value["sha256"])
                or not isinstance(value["scene"], str) or not value["scene"] or len(value["scene"]) > 240):
            raise InvalidTimelineOperation("Unsupported Unity snapshot descriptor")
        UnitySessions._identity(value["snapshot_id"])
        return dict(value)

    def _is_exact_actor_overlay(self, timeline, event):
        if event.kind is EventKind.CONTEXT_RESET:
            return self._is_exact_actor_reset_overlay(timeline, event)
        if event.kind not in (EventKind.PLAYER_MESSAGE, EventKind.CHARACTER_MESSAGE,
                              EventKind.CHARACTER_OBSERVATION, EventKind.UNITY_EVENT) or len(event.observers) != 1:
            return False
        session = timeline.branch.session_id
        if not self.store.hardcore_policy(session):
            return False
        recipient, = event.observers
        owner = re.fullmatch(r"hc_actor_[0-9a-f]{64}_(0|[1-9][0-9]{0,9})", recipient)
        if owner is None:
            return False
        if event.kind is EventKind.UNITY_EVENT:
            # begin_turn stores a private model reaction prompt as a UnityEvent.
            # Only that append receipt permits retaining it across world reloads.
            payload = event.payload.to_dict()
            if (event.actor_id is not None or event.links or set(payload) != {"name", "description"}
                    or payload["name"] != "react" or not isinstance(payload["description"], str)):
                return False
            key = self.store.conversation_trigger_key(timeline.branch_id, event.event_id)
            if not key or timeline.event_id(key) != event.event_id:
                return False
        else:
            actor_id = "Player" if event.kind is EventKind.PLAYER_MESSAGE else recipient
            if event.actor_id != actor_id:
                return False
        epoch = int(owner.group(1))
        # Actor-owned conversation lives outside the regular checkpoint participants.
        # Keep these events on the branch while restoring the last joint world.
        return any(epoch <= current and
                   HardcoreActorMemory(session, timeline.branch_id, actor, "", epoch).owner_id == recipient
                   for actor, current in self.store.actor_memory_bindings(session))

    def _is_exact_actor_reset_overlay(self, timeline, event):
        # The Unity save carries this death independently of a joint world
        # snapshot, and its exact memory epoch is outside the canonical
        # checkpoint participants. No other semantic event is replayed.
        if event.kind is not EventKind.CONTEXT_RESET:
            return False
        session = timeline.branch.session_id
        for actor, death, epoch, receipt_event_id in self.store.actor_death_events(session):
            identity = HardcoreActorMemory(session, timeline.branch_id, actor, "", epoch)
            expected_event_id = timeline.event_id(f"ironman-death:{death}")
            if (event.event_id == expected_event_id and receipt_event_id in {None, event.event_id}
                    and event.observers == {identity.owner_id}):
                return True
        return False

    def _allows_origin_checkpoint(self, branch):
        pending = self.store.pending(self.runtime.workspace_name)
        menu_source = pending and pending.get("source_kind") == "confirmed_menu_archive" and (
            pending.get("source_branch_id") == branch.branch_id
        )
        return not menu_source and not self._ended_session(branch.session_id)

    def _ended_session(self, session_id):
        return bool((self.store.hardcore_policy(session_id) or {}).get("ended_event_id"))

    def _admit_live_branch(self, branch):
        if self._ended_session(branch.session_id):
            raise StateUnavailable("The Ironman run has ended")

    def active_requires_exact_actor_memory(self):
        return self.store.hardcore_policy(self.runtime.timeline.branch.session_id) is not None

    def _desktop_sandbox_branch(self, selection):
        # A previous regular branch is usable without Unity running. The
        # durable, completed transitions prove ownership/order across restarts.
        branch = self.runtime.repository.get_branch(selection.branch_id)
        before = None
        while self.store.hardcore_policy(branch.session_id) is not None:
            prior = self.store.previous_branch(self.runtime.workspace_name, branch.branch_id, before=before)
            if prior is None:
                raise StateUnavailable("No confirmed Sandbox history for the selected Hardcore session")
            before, source_id = prior
            branch = self.runtime.repository.get_branch(source_id)
        return branch

    def desktop_sandbox_scope(self, character_id):
        character_id = self._identity(character_id)
        if character_id.startswith("hc_actor_"):
            raise InvalidTimelineOperation("Hardcore actors do not belong to Desktop Sandbox")
        with self._lock:
            return self._read_desktop_sandbox_scope(character_id)

    def _read_desktop_sandbox_scope(self, character_id):
        if self.store.pending(self.runtime.workspace_name):
            raise StateUnavailable("Unity transition requires reconciliation")
        selection = self.runtime.selection
        branch = self._desktop_sandbox_branch(selection)
        epoch = self.runtime.repository.context_epoch(branch.branch_id, character_id)
        return DesktopSandboxScope(selection, branch.session_id, branch.branch_id, character_id, epoch, self.desktop_profile_id)

    def assert_desktop_sandbox_scope(self, scope):
        if (type(scope) is not DesktopSandboxScope or scope.character_id.startswith("hc_actor_")
                or scope != self._read_desktop_sandbox_scope(scope.character_id)):
            raise StateUnavailable("Desktop Sandbox session or character history changed")

    def assert_desktop_sandbox_write_scope(self, scope):
        from services.desktop_access import desktop_history_only

        self.assert_desktop_sandbox_scope(scope)
        if desktop_history_only(self):
            raise StateUnavailable("Desktop Sandbox is read-only while Hardcore is connected")

    def desktop_sandbox_runtime(self, scope, *, desktop_write=False):
        if desktop_write:
            self.assert_desktop_sandbox_write_scope(scope)
        else:
            self.assert_desktop_sandbox_scope(scope)
        return SessionTimelineRuntime(
            self.runtime.repository, _PinnedDesktopSandbox(self, scope, desktop_write=desktop_write),
            workspace_name="desktop-sandbox-view", state=self.runtime.state)

    @contextmanager
    def desktop_sandbox_access(self, scope):
        with self._lock:
            self.assert_desktop_sandbox_scope(scope)
            yield SessionTimeline(self.runtime.repository, scope.branch_id)

    def desktop_sandbox_history(self, scope, *, limit, offset=0):
        if isinstance(scope, DesktopSandboxAllScope):
            with self._lock:
                self.assert_desktop_sandbox_all_scope(scope)
                return self.runtime.history_queries.combined_page(
                    scope.branch_id, tuple(cid for cid, _ in scope.character_epochs), through=scope.through,
                    limit=limit, offset=offset,
                )
        with self.desktop_sandbox_access(scope):
            queries = self.runtime.history_queries
            return (queries.count(scope.branch_id, scope.character_id),
                    queries.page(scope.branch_id, scope.character_id, limit=limit, offset=offset))

    def desktop_sandbox_all_scope(self, character_ids):
        with self._lock:
            if self.store.pending(self.runtime.workspace_name):
                raise StateUnavailable("Unity transition requires reconciliation")
            selection = self.runtime.selection
            branch = self._desktop_sandbox_branch(selection)
            characters = tuple(sorted({self._identity(cid) for cid in character_ids}))
            if not characters or any(cid.startswith("hc_actor_") for cid in characters):
                raise InvalidTimelineOperation("All Mitas requires Sandbox characters")
            epochs = tuple((cid, self.runtime.repository.context_epoch(branch.branch_id, cid, through=branch.head_sequence))
                           for cid in characters)
            return DesktopSandboxAllScope(selection, branch.branch_id, epochs, branch.head_sequence, self.desktop_profile_id)

    def assert_desktop_sandbox_all_scope(self, scope):
        current = self.desktop_sandbox_all_scope(cid for cid, _ in scope.character_epochs)
        if (scope.profile_id != self.desktop_profile_id
                or (scope.observed_selection, scope.branch_id, scope.character_epochs) !=
                (current.observed_selection, current.branch_id, current.character_epochs)
                or not 0 <= scope.through <= current.through):
            raise StateUnavailable("Desktop Sandbox history changed")

    def desktop_sandbox_saved_variables(self, scope):
        saved = self._desktop_sandbox_saved_character(scope)
        if saved is not None:
            timestamp, character = saved
            variables = character.get("variables")
            if isinstance(variables, dict) and variables:
                return timestamp, variables
        return None

    def _desktop_sandbox_saved_character(self, scope):
        with self.desktop_sandbox_access(scope) as timeline:
            checkpoints = self.store.checkpoints(scope.branch_id)
            if not checkpoints:
                return None
            event = timeline.event(checkpoints[0]["checkpoint_id"])
            if event.kind is not EventKind.CHECKPOINT:
                return None
            snapshot = event.payload.to_dict().get("snapshot", {})
            store = snapshot.get("participants", {}).get("character_store", {})
            character = store.get("state", {}).get("characters", {}).get(scope.character_id, {})
            return event.occurred_at, character

    def desktop_sandbox_memory_summary(self, scope):
        with self.desktop_sandbox_access(scope):
            result = self._desktop_history_summary(scope.branch_id, scope.character_id)
            saved = self._desktop_sandbox_saved_character(scope)
            memories = saved[1].get("memories") if saved else None
            if isinstance(memories, list):
                result.update(
                    memories_active=sum(not row.get("is_deleted") and not row.get("is_forgotten") for row in memories),
                    memories_forgotten=sum(not row.get("is_deleted") and bool(row.get("is_forgotten")) for row in memories),
                )
            return result

    def _desktop_history_summary(self, branch_id, owner_id):
        queries = self.runtime.history_queries
        latest = queries.page(branch_id, owner_id, limit=1)
        return {"history_active": queries.count(branch_id, owner_id),
                "last_activity": latest[-1].get("time", "") if latest else ""}

    def desktop_sandbox_last_reply(self, scope, *, include_context=False):
        with self.desktop_sandbox_access(scope):
            queries = self.runtime.history_queries
            offset = 0
            while page := queries.page(scope.branch_id, scope.character_id, limit=50, offset=offset):
                reply = next((row for row in reversed(page) if row.get("role") == "assistant"), None)
                if reply is not None:
                    return self._desktop_reply_metadata(reply, include_context=include_context)
                offset += len(page)
            return None

    @staticmethod
    def _desktop_reply_metadata(reply, *, include_context=False):
        result = {"time": reply.get("time", ""), "status": "success"}
        snapshot_id = reply.get("context_snapshot_id")
        path = request_context_snapshot_path(snapshot_id)
        if path is not None:
            try:
                snapshot = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return result
            if (isinstance(snapshot, dict) and snapshot.get("context_snapshot_id") == snapshot_id
                    and snapshot.get("hardcore_scope") is None):
                result.update(model=str(snapshot.get("model") or ""), token_usage=snapshot.get("token_usage"))
                if include_context:
                    result["context"] = snapshot
        return result

    def _settle_admission(self):
        with self.runtime.state.bind(self.runtime.state.current_ticket()), self.runtime.state.exclusive():
            self.runtime.state.recovered()

    def _end_hardcore(self, operation_id, request, *, reset=False):
        if reset != operation_id.startswith("hardcore-reset-"):
            raise InvalidTimelineOperation("Invalid Hardcore end operation identity")
        session_id = self._identity(request.get("session_id"))
        branch_id = self._identity(request.get("expected_branch_id"))
        branch = self.runtime.repository.get_branch(branch_id)
        policy = self.store.hardcore_policy(session_id)
        if not policy or policy["workspace"] != self.runtime.workspace_name or branch.session_id != session_id:
            raise InvalidTimelineOperation("The selected Ironman run differs from Unity")
        response = {"session_id": session_id, "branch_id": branch_id, "ended_event_id": operation_id}
        if policy["ended_event_id"] == operation_id:
            return response
        if policy["ended_event_id"] or self.store.pending(self.runtime.workspace_name):
            raise TimelineConflict("That Ironman run is already closed or there is a pending transition")
        with self.runtime.state.exclusive():
            is_active = self.runtime.selection.branch_id == branch_id
            if self.runtime.state.poisoned:
                raise TimelineConflict("The selected Ironman run cannot be closed right now")
            if self.store.open_hardcore(self.runtime.workspace_name) != session_id:
                raise TimelineConflict("Only the current open Ironman run can be closed")
            self.store.close_hardcore(session_id, self.runtime.workspace_name, operation_id)
        if is_active:
            self.runtime.cancel_active_turns("The Ironman run has ended")
        return response

    def _actor_memory_run(self, session_id, branch_id, *, active=True):
        session_id = self._identity(session_id)
        branch_id = self._identity(branch_id)
        try:
            branch = self.runtime.repository.get_branch(branch_id)
        except TimelineNotFound as error:
            raise InvalidTimelineOperation("No verified Ironman branch for this actor") from error
        policy = self.store.hardcore_policy(session_id)
        if not policy or policy["workspace"] != self.runtime.workspace_name or branch.session_id != session_id:
            raise InvalidTimelineOperation("No verified Ironman run for this actor")
        if active and (policy["ended_event_id"] or self.runtime.selection.branch_id != branch_id or
                       self.runtime.state.poisoned or self.store.pending(self.runtime.workspace_name)):
            raise TimelineConflict("Only the active Ironman run admits actor memory")
        return branch

    @staticmethod
    def _memory_receipt(scope_row, session_id, actor_id, death_id):
        return {"session_id": session_id, "actor_id": actor_id, "death_id": death_id,
                "previous_epoch": scope_row["previous_epoch"], "epoch": scope_row["previous_epoch"] + 1,
                "reset_event_id": scope_row["reset_event_id"]}

    def bind_actor_memory(self, session_id, branch_id, actor_id, template_id):
        """Reserve an exact owner with a readonly template, never the canonical owner."""
        actor_id, template_id = self._identity(actor_id), self._identity(template_id)
        with self._lock, self.runtime.state.access(wait=True):
            self._actor_memory_run(session_id, branch_id)
            bound = self.store.bind_actor_memory(session_id, actor_id, template_id)
            if bound["pending_death_id"]:
                raise TimelineConflict("This actor has an unfinished memory reset")
            return HardcoreActorMemory(session_id, branch_id, actor_id, bound["template_id"], bound["epoch"])

    @contextmanager
    def actor_memory_access(self, scope: HardcoreActorMemory, *, wait=True):
        """Short read/write lease: no scoped mutation can race a committed reset."""
        # Do not acquire the service guard under StateBarrier: resets acquire the
        # service guard first and wait for short accesses to drain.
        with self.runtime.state.access(wait=wait):
            self._actor_memory_run(scope.session_id, scope.branch_id)
            current = self.store.actor_memory(scope.session_id, scope.actor_id)
            if not current or current["pending_death_id"] or current["epoch"] != scope.epoch or (
                    current["template_id"] != scope.template_id):
                raise TimelineConflict("The exact actor memory changed while this response was pending")
            yield

    def assert_actor_memory(self, scope: HardcoreActorMemory):
        """Revalidate a leased owner before recording or delivering a response."""
        with self.actor_memory_access(scope):
            pass

    def reset_actor_memory(self, session_id, branch_id, actor_id, death_id, template_id=None):
        """Durable once-only rotation; the old owner is never reused on restart."""
        actor_id, death_id = self._identity(actor_id), self._identity(death_id)
        template_id = self._identity(template_id) if template_id is not None else None
        with self._lock:
            self._actor_memory_run(session_id, branch_id, active=False)
            known = self.store.actor_memory(session_id, actor_id)
            if known and template_id is not None and known["template_id"] != template_id:
                raise TimelineConflict("That Ironman actor already has a different character template")
            prior = self.store.actor_death(session_id, death_id)
            if prior and prior["actor_id"] != actor_id:
                raise TimelineConflict("That death identity already belongs to another actor")
            if prior and prior["reset_event_id"]:
                return self._memory_receipt(prior, session_id, actor_id, death_id)
            with self.runtime.state.exclusive():
                self._actor_memory_run(session_id, branch_id)
                if template_id is not None and known is None:
                    # Even a character who died before their first model turn
                    # gets a separate owner. No canonical records are reset.
                    self.store.bind_actor_memory(session_id, actor_id, template_id)
                prepared = self.store.prepare_actor_death(session_id, actor_id, death_id)
                bound = self.store.actor_memory(session_id, actor_id)
                scope = HardcoreActorMemory(session_id, branch_id, actor_id,
                                            bound["template_id"], prepared["previous_epoch"])
                # If the server stops after reserving or appending, a repeat
                # uses this same timeline event and advances the epoch once.
                with self.runtime.writing() as timeline:
                    event = timeline.publish(EventKind.CONTEXT_RESET, observers=(scope.owner_id,),
                                             key=f"ironman-death:{death_id}")
                committed = self.store.complete_actor_death(session_id, actor_id, death_id, event.event_id,
                                                            scope.owner_id)
            self.runtime.cancel_character(scope.owner_id)
            return self._memory_receipt(committed, session_id, actor_id, death_id)

    def _admit_restoration(self):
        if self._control_owner.get() != get_ident() and self.store.pending(self.runtime.workspace_name):
            raise StateUnavailable("A joint Unity transition owns session restoration")

    def _admit_branch_policy(self, operation, *, source=None, target=None,
                             checkpoint_id=None, target_session_id=None):
        target_session_id = target.session_id if target is not None else target_session_id
        target_policy = self.store.hardcore_policy(target_session_id)
        source_policy = self.store.hardcore_policy(source.session_id) if source is not None else None
        if not source_policy and not target_policy:
            return
        if operation == "select_branch" and target_policy:
            raise InvalidTimelineOperation("Hardcore worlds require explicit resume")
        if operation == "fork":
            raise InvalidTimelineOperation("Ironman runs cannot be forked")
        if target_policy and (target_policy["workspace"] != self.runtime.workspace_name
                              or target_policy["ended_event_id"] is not None):
            raise InvalidTimelineOperation("An ended or foreign Ironman run cannot be restored")
        pending = (self.store.pending(self.runtime.workspace_name)
                   if self._control_owner.get() == get_ident() else None)
        initializing = bool(pending and pending["kind"] == "hardcore_new"
                            and pending["target_session_id"] == target_session_id
                            and (target is None or pending["target_branch_id"] == target.branch_id))
        if operation == "new_session" and not initializing:
            raise InvalidTimelineOperation("Ironman state cannot initialize another run")
        if operation == "resume" and target_policy and not initializing:
            checkpoints = self.store.checkpoints(target.branch_id)
            if not checkpoints or checkpoints[0]["checkpoint_id"] != checkpoint_id:
                raise InvalidTimelineOperation("Ironman can only continue from its latest joint checkpoint")

    def handle(self, request):
        token = self._control_owner.set(get_ident())
        try:
            return self._handle(request)
        finally:
            self._control_owner.reset(token)

    def _handle(self, request):
        if request.get("protocol_version") != 1:
            raise InvalidTimelineOperation("Unsupported Unity session protocol")
        with self._lock:
            command = request.get("command")
            if command == "catalog":
                return self.catalog()
            if command == "hardcore_readiness":
                return self.hardcore_readiness()
            if command == "hardcore_actor_bind":
                return asdict(self.bind_actor_memory(request.get("session_id"), request.get("expected_branch_id"),
                                                    request.get("actor_id"), request.get("template_id")))
            if command == "rename":
                if self.store.pending(self.runtime.workspace_name):
                    raise TimelineConflict("Finish the pending transition first")
                identity = request.get("identity")
                if identity not in {item for b in self.runtime.repository.list_branches()
                                    for item in (b.session_id, b.branch_id)}:
                    raise InvalidTimelineOperation("Unknown session or branch")
                self.store.rename(identity, self._name(request.get("name")))
                return self.catalog()
            operation_id = self._identity(request.get("operation_id"))
            if command in {"hardcore_end", "hardcore_reset"}:
                return self._end_hardcore(operation_id, request, reset=command == "hardcore_reset")
            if command == "hardcore_actor_death":
                session_id = request.get("session_id")
                branch_id = request.get("expected_branch_id")
                actor_id = request.get("actor_id")
                template_id = self._identity(request.get("template_id"))
                receipt = self.reset_actor_memory(session_id, branch_id, actor_id, operation_id, template_id)
                return dict(receipt, branch_id=branch_id, template_id=template_id)
            operation = self.store.operation(operation_id)
            if command == "reconnect":
                return self._reconnect(operation_id, request, operation)
            if command == "prepare":
                return self._prepare(operation_id, request, operation)
            if operation is None:
                if command == "status":
                    return {"operation_id": operation_id, "state": "unknown"}
                raise InvalidTimelineOperation("Unknown Unity operation")
            if command == "status":
                return operation
            if command == "commit":
                return self._commit(operation)
            if command == "abort":
                return self._abort(operation)
            if command == "ack":
                if operation["state"] not in {"committed", "complete", "aborted"}:
                    raise TimelineConflict("Only a committed transition can be acknowledged")
                if operation["state"] == "committed":
                    operation["state"] = "complete"
                    self.store.put_operation(operation)
                if self.store.pending(self.runtime.workspace_name) is None:
                    self._settle_admission()
                return operation
            raise InvalidTimelineOperation("Unknown Unity session command")

    def _reconnect(self, operation_id, request, operation):
        intent = {key: value for key, value in request.items() if key not in {"req_id", "action", "client_role"}}
        if operation:
            if operation["intent"] != intent:
                raise TimelineConflict("Operation identity was reused for another intent")
            return operation
        if self.store.pending(self.runtime.workspace_name) or self.runtime.state.poisoned:
            raise TimelineConflict("Recover the pending operation first")
        branch = self.runtime.timeline.branch
        if request.get("expected_branch_id") != branch.branch_id:
            raise TimelineConflict("The saved world belongs to another active branch")
        self._admit_live_branch(branch)
        snapshot = self._snapshot(request.get("snapshot"))
        checkpoints = self.store.checkpoints(branch.branch_id)
        target = next((item for item in checkpoints if item["snapshot"] == snapshot), None)
        if target is None:
            raise InvalidTimelineOperation("The saved world has no joint Python checkpoint")
        kind = request.get("kind", "resume")
        if kind not in {"resume", "fork"}:
            raise InvalidTimelineOperation("Reconnect requires resume or fork")
        self._admit_branch_policy(kind, source=branch, target=branch, checkpoint_id=target["checkpoint_id"])
        timeline = self.runtime.timeline
        if kind == "resume" and any(event.kind is not EventKind.CHECKPOINT
                and not self._is_exact_actor_overlay(timeline, event)
                for event in timeline.events(after=target["sequence"])):
            raise InvalidTimelineOperation("The last saved world precedes later events; fork it to retain that future")
        target_branch = branch.branch_id if kind == "resume" else uuid5(NAMESPACE_URL, "unity-branch:" + operation_id).hex
        operation = {"operation_id": operation_id, "workspace": self.runtime.workspace_name, "state": "prepared",
                     "intent": intent, "kind": kind, "reconnect": True, "source_branch_id": branch.branch_id,
                     "target_branch_id": target_branch, "target_session_id": branch.session_id,
                     "source_snapshot": snapshot, "source": target, "target": target}
        with self.runtime.state.exclusive():
            self.store.put_operation(operation)
            self.runtime.state.invalidate()
            self.runtime.state.poison("Saved Unity world is being reconnected")
        return operation

    def _direct_preview_memory_ready(self, branch):
        if not self.direct_text_preview:
            return False
        try:
            if self._ended_session(branch.session_id):
                # The ended source admits no actor turns. Bootstrap verifies the
                # storage schema used to create the next, independent run.
                return (self.runtime.selection.branch_id == branch.branch_id and
                        self.store.exact_actor_storage_ready(branch.session_id))
            with self.runtime.state.access():
                return (self.runtime.selection.branch_id == branch.branch_id and
                        self.store.exact_actor_storage_ready(branch.session_id))
        except (StateUnavailable, sqlite3.Error):
            return False

    def _require_direct_preview_ready(self):
        if not self.direct_text_preview:
            return
        readiness = self.hardcore_readiness()
        if readiness["critical_pending"] or readiness["memory_state"] != "ready":
            raise StateUnavailable("Hardcore text preview needs healthy exact memory")

    def _desktop_hardcore_branch(self, *, transcript):
        active = self.runtime.repository.get_branch(self.runtime.selection.branch_id)
        active_hardcore = self.store.hardcore_policy(active.session_id) is not None
        if active_hardcore:
            return True, active
        if transcript:
            run = self.store.open_hardcore(self.runtime.workspace_name)
            if run:
                return False, next((item for item in self.runtime.repository.list_branches()
                                   if item.session_id == run and item.parent_branch_id is None), None)
        return False, None

    def _desktop_hardcore_owners(self, branch):
        return {
            HardcoreActorMemory(branch.session_id, branch.branch_id, actor, template, epoch).owner_id: template
            for actor, template, epoch in self.store.actor_memory_view(branch.session_id)
        }

    def desktop_hardcore_actor_scope(self, branch_id, owner_id):
        with self._lock:
            _, branch = self._desktop_hardcore_branch(transcript=True)
            if (not branch or branch.branch_id != branch_id or not owner_id
                    or self.store.pending(self.runtime.workspace_name)):
                return None
            for actor, template, epoch in self.store.actor_memory_view(branch.session_id):
                scope = HardcoreActorMemory(branch.session_id, branch.branch_id, actor, template, epoch)
                if scope.owner_id == owner_id:
                    return scope
            return None

    def desktop_hardcore_actor_variables(self, scope):
        with self._lock:
            if scope != self.desktop_hardcore_actor_scope(scope.branch_id, scope.owner_id):
                raise StateUnavailable("The Hardcore actor is no longer visible")
            return self.store.actor_variables(scope)

    def desktop_hardcore_memory_summary(self, branch_id, owner_id):
        with self._lock:
            scope = self.desktop_hardcore_actor_scope(branch_id, owner_id)
            if scope is None:
                return None
            result = self._desktop_history_summary(branch_id, owner_id)
            result.update(self.store.actor_memory_counts(scope))
            return result

    def desktop_hardcore_last_reply(self, branch_id, owner_id, *, include_context=False):
        with self._lock:
            _, branch = self._desktop_hardcore_branch(transcript=True)
            if branch is None or branch.branch_id != branch_id or self.store.pending(self.runtime.workspace_name):
                return None
            owners = self._desktop_hardcore_owners(branch)
            if owner_id and owner_id not in owners:
                return None
            replies = []
            for owner in (owner_id,) if owner_id else owners:
                rows = self.runtime.history_queries.page_before(
                    branch.branch_id, owner, through=branch.head_sequence, limit=1, speakers=frozenset((owner,)),
                )
                replies.extend((row, owner) for row in rows if row.get("role") == "assistant")
            if not replies:
                return None
            reply, owner = max(replies, key=lambda item: item[0]["timeline_sequence"])
            ref = HardcoreReplyRef(branch.session_id, branch.branch_id, owner, reply["timeline_event_id"])
            details = self.desktop_hardcore_reply_details(ref, transcript=True, actor_owner=owner_id) or {}
            result = {"time": reply.get("time", ""), "status": "success",
                      "model": str(details.get("model") or ""), "token_usage": details.get("token_usage")}
            if include_context and details:
                result.update(context=details, reply_ref=ref)
            return result

    def desktop_hardcore_revision_current(self, revision, *, transcript=False):
        """Check the asynchronous GUI page against the current branch and actor epochs."""
        with self._lock:
            _active, branch = self._desktop_hardcore_branch(transcript=transcript)
            if revision is None:
                return branch is None
            return bool(branch and revision[:3] == (
                branch.branch_id, branch.head_sequence, tuple(self._desktop_hardcore_owners(branch).items())))

    def desktop_hardcore_view(self, *, transcript=False, known_revision=None, actor_owner="",
                              cursor: HardcoreTranscriptCursor | None = None,
                              page_size: int = HARDCORE_CHAT_PAGE_SIZE):
        """Read one exact, current-visibility page of the selected Hardcore run."""
        with self._lock:
            active_hardcore, branch = self._desktop_hardcore_branch(transcript=transcript)
            if branch is None:
                return active_hardcore, None, HardcoreTranscriptPage() if transcript else None, ()

            actors = self._desktop_hardcore_owners(branch)
            roster = tuple(actors.items())
            owners = (actor_owner,) if actor_owner else tuple(actors)
            scope = (branch.session_id, branch.branch_id, owners)
            if cursor is not None and (
                (cursor.session_id, cursor.branch_id, cursor.owners) != scope
                or type(cursor.before_sequence) is not int
                or not 0 < cursor.before_sequence <= branch.head_sequence
            ):
                cursor = None
            limit = max(1, min(page_size, HARDCORE_CHAT_PAGE_SIZE))
            revision = (branch.branch_id, branch.head_sequence, roster, actor_owner, cursor, limit)
            if revision == known_revision:
                return active_hardcore, revision, None, roster
            if actor_owner and actor_owner not in actors:
                return active_hardcore, revision, HardcoreTranscriptPage(), roster

            rows = {}
            for owner in owners:
                for item in self.runtime.history_queries.page_before(
                    branch.branch_id, owner, through=branch.head_sequence,
                    limit=limit + 1, speakers=frozenset(("Player", owner)),
                    before_sequence=cursor.before_sequence if cursor else None,
                ):
                    speaker = item["speaker"]
                    sequence = item["timeline_sequence"]
                    reply = (
                        HardcoreReplyRef(branch.session_id, branch.branch_id, owner, item["timeline_event_id"])
                        if speaker == owner and item.get("role") == "assistant" else None
                    )
                    rows[sequence] = HardcoreTranscriptRow(
                        sequence, item.get("time", ""),
                        actors[owner] if speaker == owner else "Player",
                        message_content_text(item["content"]), reply,
                    )
            page_rows = tuple(sorted(rows.values())[-limit:])
            older = HardcoreTranscriptCursor(*scope, page_rows[0].sequence) if len(rows) > limit else None
            return active_hardcore, revision, HardcoreTranscriptPage(page_rows, cursor, older), roster

    def _desktop_hardcore_reply_scope(self, ref: HardcoreReplyRef, *, transcript, actor_owner):
        _, branch = self._desktop_hardcore_branch(transcript=transcript)
        if (branch is None or (ref.session_id, ref.branch_id) != (branch.session_id, branch.branch_id)
                or (actor_owner and actor_owner != ref.owner_id)):
            return None
        template = self._desktop_hardcore_owners(branch).get(ref.owner_id)
        return (branch, template) if template else None

    def desktop_hardcore_reply_owner_current(self, ref: HardcoreReplyRef, *, transcript=False, actor_owner=""):
        """Recheck the exact memory owner before showing an asynchronous reply result."""
        with self._lock:
            return self._desktop_hardcore_reply_scope(ref, transcript=transcript, actor_owner=actor_owner) is not None

    def desktop_hardcore_reply_details(self, ref: HardcoreReplyRef, *, transcript=False, actor_owner=""):
        """Read the exact reply and its diagnostic snapshot for the current memory owner."""
        with self._lock:
            scope = self._desktop_hardcore_reply_scope(ref, transcript=transcript, actor_owner=actor_owner)
            if scope is None:
                return None  # The exact epoch was replaced, never fall back to another one.
            branch, template = scope
            details = self.runtime.history_queries.reply_details(
                branch.branch_id, ref.owner_id, ref.event_id, through=branch.head_sequence,
            )
            if details is None:
                return None
            snapshot_id = details.pop("context_snapshot_id", None)
            path = request_context_snapshot_path(snapshot_id, hardcore=True)
            if path is not None:
                try:
                    snapshot = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    snapshot = None
                if (isinstance(snapshot, dict) and snapshot.get("context_snapshot_id") == snapshot_id
                        and snapshot.get("hardcore_scope") == [ref.session_id, ref.branch_id, ref.owner_id]
                        and isinstance(snapshot.get("messages"), list) and snapshot["messages"]):
                    visible_response = details.pop("response")
                    return {**details, **snapshot, "visible_response": visible_response,
                            "response": snapshot.get("response") or visible_response,
                            "character_name": snapshot.get("character_name") or template}
            return dict(details, character_name=template)

    def hardcore_readiness(self):
        branch = self.runtime.repository.get_branch(self.runtime.selection.branch_id)
        policy = self.store.hardcore_policy(branch.session_id)
        return {
            "contract_version": 1,
            "capabilities": {
                "joint_sessions": True, "actor_identity": True, "actor_memory_reset": True,
                # A scoped player speech slice does not establish full, game-verified capabilities.
                "exact_dialogue": False, "exact_rag": False, "exact_tts": False,
                "exact_single_owner_text_preview": self.direct_text_preview,
                "exact_player_gameplay": self.direct_text_preview,
            },
            "active_session_id": branch.session_id,
            "active_branch_id": branch.branch_id,
            "active_mode": "hardcore" if policy else "sandbox",
            "active_game_over": bool(policy and policy["ended_event_id"]),
            "critical_pending": bool(self.store.pending(self.runtime.workspace_name) or
                (policy and not policy["ended_event_id"] and
                 self.store.has_pending_actor_deaths(branch.session_id))),
            "memory_state": "ready" if self._direct_preview_memory_ready(branch) else "unknown",
            "provider": self.provider_health() if self.provider_health is not None else {
                "state": "unknown", "reason_code": "no_authoritative_evidence",
            },
        }

    def catalog(self):
        names = self.store.names()
        branches = []
        for branch in self.runtime.repository.list_branches():
            row = asdict(branch)
            row.update(name=names.get(branch.branch_id, "Основная ветка" if branch.parent_branch_id is None else "Ответвление"),
                       session_name=names.get(branch.session_id, "История"),
                       game_mode="hardcore" if self.store.hardcore_policy(branch.session_id) else "sandbox",
                       game_over=self._ended_session(branch.session_id),
                       checkpoints=self.store.checkpoints(branch.branch_id))
            if row["game_over"]:
                policy = self.store.hardcore_policy(branch.session_id)
                end_id = policy["ended_event_id"]
                if end_id.startswith("hardcore-reset-"):
                    row["hardcore_reset_id"] = end_id
            branches.append(row)
        return {"branches": branches, "hardcore_version": 1, "hardcore_run_reset_version": 1,
                "hardcore_actor_identity_version": 1,
                "hardcore_actor_reset_version": 1, "active_branch_id": self.runtime.selection.branch_id,
                "pending": self.store.pending(self.runtime.workspace_name)}

    def _prepare(self, operation_id, request, operation):
        intent = {key: value for key, value in request.items() if key not in {"req_id", "action", "client_role"}}
        if operation:
            if operation["intent"] != intent:
                raise TimelineConflict("Operation identity was reused for another intent")
            if operation["state"] != "preparing":
                return operation
        else:
            source = self.runtime.timeline.branch
            source_ended = self._ended_session(source.session_id)
            if self.store.pending(self.runtime.workspace_name) or self.runtime.state.poisoned:
                raise TimelineConflict("Recover the pending operation first")
            if request.get("expected_branch_id") != source.branch_id:
                raise TimelineConflict("The active Python branch differs from Unity")
            kind = request.get("kind")
            if kind not in {"checkpoint", "fork", "resume", "new_session", "hardcore_new", "select_branch"}:
                raise InvalidTimelineOperation("Unsupported transition kind")
            snapshot = self._snapshot(request.get("snapshot"))
            source_kind = request.get("source_kind")
            if source_kind is None and snapshot["scene"] == "SceneMenu":
                raise InvalidTimelineOperation("SceneMenu is not a playable source checkpoint")
            if source_kind is not None and source_kind not in ("confirmed_menu_archive", "unopened_sandbox"):
                raise InvalidTimelineOperation("Unknown Unity transition source kind")
            if source_kind is not None and (request.get("legacy_save_id") is not None or
                                            request.get("runtime_events", {}) != {}):
                raise InvalidTimelineOperation("Menu sources cannot import legacy state or ingest runtime events")
            if source_kind == "confirmed_menu_archive":
                if kind not in {"hardcore_new", "resume", "select_branch"} or source_ended:
                    raise InvalidTimelineOperation("Only an active menu archive can switch an open run")
                if request.get("expected_source_session_id") != source.session_id:
                    raise TimelineConflict("The menu archive belongs to another source session")
            if source_kind == "unopened_sandbox":
                if (kind != "hardcore_new" or snapshot["scene"] != "SceneMenu" or source_ended or
                        source.parent_branch_id is not None or self.store.hardcore_policy(source.session_id)):
                    raise InvalidTimelineOperation("Only an unopened Sandbox menu can use this marker")
                if request.get("source_operation_id") is not None or self.store.checkpoints(source.branch_id) or (
                        self.store.legacy_save_id_for_branch(source.branch_id) is not None):
                    raise TimelineConflict("The Sandbox already has a joint or legacy source")
                if request.get("expected_source_session_id") != source.session_id:
                    raise TimelineConflict("The unopened menu belongs to another source session")
            if source_ended and not (kind in {"hardcore_new", "select_branch"} or
                kind == "resume" and request.get("target_branch_id") and request["target_branch_id"] != source.branch_id):
                raise InvalidTimelineOperation("The ended Ironman run cannot be played again")
            terminal_archive = self._terminal_archive(source.branch_id, snapshot) if source_ended else None
            initial_python = None
            initial_world = None
            if kind == "hardcore_new":
                self._require_direct_preview_ready()
                if self.store.open_hardcore(self.runtime.workspace_name):
                    raise InvalidTimelineOperation("There is already an open Ironman run")
                if request.get("target_branch_id") or request.get("checkpoint_id"):
                    raise InvalidTimelineOperation("New Ironman runs cannot use existing checkpoints")
                initial_world = self._snapshot(request.get("initial_world"))
                if initial_world["scene"] == "SceneMenu":
                    raise InvalidTimelineOperation("A Hardcore run must start in a playable scene")
                if initial_world["snapshot_id"] == snapshot["snapshot_id"] or initial_world["sha256"] == snapshot["sha256"]:
                    raise InvalidTimelineOperation("A separate pristine Unity snapshot is required")
                initial_python = self.restoration.pristine_snapshot().to_dict()
            elif "initial_world" in request:
                raise InvalidTimelineOperation("Only new Ironman runs accept a pristine Unity snapshot")
            if kind in {"fork", "new_session"}:
                self._admit_branch_policy(kind, source=source)
            events = request.get("runtime_events", {})
            if source_ended and events:
                raise InvalidTimelineOperation("The ended Ironman run can no longer admit gameplay events")
            if (not isinstance(events, dict) or len(events) > 128 or any(
                    not isinstance(character, str) or not character or len(character) > 128
                    or not isinstance(messages, list) or len(messages) > 30
                    or any(not isinstance(message, str) or len(message) > 600 for message in messages)
                    for character, messages in events.items())):
                raise InvalidTimelineOperation("Invalid buffered Unity events")
            if request.get("name") is not None:
                self._name(request["name"])
            legacy = request.get("legacy_save_id")
            if legacy:
                self._legacy_id(legacy)
                bound = self.store.legacy_branch(legacy)
                if bound and bound != source.branch_id:
                    raise TimelineConflict("This legacy save belongs to another Python branch")
            target_branch = source.branch_id
            target_session = source.session_id
            target = None
            if kind == "select_branch":
                selected = request.get("target_branch_id")
                if not selected or selected == source.branch_id:
                    raise InvalidTimelineOperation("Sandbox branch selection requires another existing branch")
                selected_branch, target = self._sandbox_selection_target(
                    selected, request.get("expected_target_session_id"),
                )
                target_branch = selected_branch.branch_id
                target_session = selected_branch.session_id
            if kind in {"fork", "resume"}:
                selected = request.get("target_branch_id") or source.branch_id
                checkpoints = self.store.checkpoints(selected)
                selected_id = request.get("checkpoint_id")
                target = next((c for c in checkpoints if not selected_id or c["checkpoint_id"] == selected_id), None)
                if kind == "resume" and (target is None or selected_id and target != checkpoints[0]):
                    raise InvalidTimelineOperation("Resume requires the last joint checkpoint of a branch")
                if kind == "fork" and selected_id and target is None:
                    raise InvalidTimelineOperation("Unknown joint checkpoint")
                if target and (kind == "resume" or selected_id):
                    target_session = self.runtime.repository.get_branch(target["branch_id"]).session_id
                if kind == "resume":
                    target_branch = selected
                    target_session = self.runtime.repository.get_branch(selected).session_id
                    if self.store.hardcore_policy(target_session):
                        self._require_direct_preview_ready()
            if kind in {"fork", "resume"} and target is not None:
                self._admit_branch_policy(kind, source=source,
                    target=self.runtime.repository.get_branch(target["branch_id"]),
                    checkpoint_id=target["checkpoint_id"])
            if kind in {"fork", "new_session", "hardcore_new"}:
                target_branch = uuid5(NAMESPACE_URL, "unity-branch:" + operation_id).hex
            if kind in {"new_session", "hardcore_new"}:
                target_session = uuid5(NAMESPACE_URL, "unity-session:" + operation_id).hex
            operation = {"operation_id": operation_id, "workspace": self.runtime.workspace_name,
                         "state": "preparing", "intent": intent, "kind": kind,
                         "source_branch_id": source.branch_id, "target_branch_id": target_branch,
                         "target_session_id": target_session, "source_snapshot": snapshot, "target": target}
            if kind == "select_branch":
                operation["selection_style"] = "existing_branch"
                operation["unity_world"] = "preserve"
            if terminal_archive is not None:
                operation["terminal_archive"] = terminal_archive
            if kind == "hardcore_new":
                operation["target"] = {"snapshot": initial_world}
                operation["initial_python"] = initial_python
            if source_kind == "confirmed_menu_archive":
                return self._prepare_menu_archive(operation, request, source)
            self.store.put_operation(operation)
        source = operation.get("terminal_archive")
        if source is not None:
            # Keep the finished branch completely immutable, including on a retry.
            archived_branch = self.runtime.repository.get_branch(operation["source_branch_id"])
            if not self._ended_session(archived_branch.session_id) or source != self._terminal_archive(
                    archived_branch.branch_id, operation["source_snapshot"]):
                raise TimelineConflict("The finished Ironman archive changed")
        else:
            checkpoint = self.restoration.checkpoint(key="unity:" + operation_id,
                label=str(request.get("label") or "Контрольная точка")[:120],
                suspend_reason="Unity session operation awaits confirmation",
                expected_branch_id=operation["source_branch_id"], before_capture=lambda: self._ingest_events(operation))
            source = {"checkpoint_id": checkpoint.event_id, "branch_id": checkpoint.branch_id,
                      "sequence": checkpoint.sequence, "label": checkpoint.payload.to_dict()["label"],
                      "snapshot": operation["source_snapshot"]}
            self.store.put_checkpoint(source)
        operation["source"] = source
        if operation["target"] is None or (operation["kind"] == "fork" and not request.get("checkpoint_id")):
            operation["target"] = source
        operation["state"] = "prepared"
        self.store.put_operation(operation)
        legacy = request.get("legacy_save_id")
        if legacy:
            self.store.bind_legacy(self._legacy_id(legacy), source["branch_id"])
            branch = self.runtime.repository.get_branch(source["branch_id"])
            if legacy == "default" and branch.session_id not in self.store.names():
                self.store.rename(branch.session_id, "Песочница")
        return operation

    def _sandbox_selection_target(self, branch_id, expected_session_id=None):
        branch = self.runtime.repository.get_branch(branch_id)
        if expected_session_id is not None and expected_session_id != branch.session_id:
            raise TimelineConflict("The selected Sandbox session changed")
        if self.store.hardcore_policy(branch.session_id) is not None:
            raise InvalidTimelineOperation("Hardcore worlds require explicit resume")
        checkpoints = self.store.checkpoints(branch.branch_id)
        if not checkpoints:
            raise InvalidTimelineOperation("The selected Sandbox has no saved state")
        checkpoint = checkpoints[0]
        event = SessionTimeline(self.runtime.repository, branch.branch_id).event(checkpoint["checkpoint_id"])
        snapshot = event.payload.to_dict().get("snapshot") if event.kind is EventKind.CHECKPOINT else None
        if not isinstance(snapshot, dict):
            raise InvalidTimelineOperation("The selected Sandbox state is not a full checkpoint")
        presence = snapshot.get("presence")
        if not isinstance(presence, list) or frozenset(presence) != SessionTimeline(
                self.runtime.repository, branch.branch_id).present(through=event.sequence):
            raise InvalidTimelineOperation("Snapshot presence differs from the selected world")
        return branch, checkpoint

    def _legacy_sandbox_menu_selection(self, operation):
        target_session = operation.get("target_session_id")
        return (operation.get("kind") == "resume" and
                operation.get("source_kind") == "confirmed_menu_archive" and
                target_session is not None and self.store.hardcore_policy(target_session) is None)

    def _normalize_sandbox_selection(self, operation):
        if operation.get("selection_style") == "existing_branch":
            return True
        if operation.get("kind") != "select_branch" and not self._legacy_sandbox_menu_selection(operation):
            return False
        branch, target = self._sandbox_selection_target(
            operation["target_branch_id"], operation.get("target_session_id"),
        )
        operation.update(target_branch_id=branch.branch_id, target_session_id=branch.session_id,
                         target=target, selection_style="existing_branch", unity_world="preserve")
        self.store.put_operation(operation)
        return True

    def _prepare_menu_archive(self, operation, request, source_branch):
        previous_id = self._identity(request.get("source_operation_id"))
        snapshot = operation["source_snapshot"]
        latest = self.store.checkpoints(source_branch.branch_id)
        if not latest or latest[0]["snapshot"] != snapshot:
            raise TimelineConflict("The menu source must be the latest joint archive")
        confirmed = latest[0]

        def validate_source():
            latest = self.store.checkpoints(source_branch.branch_id)
            acknowledged = self.store.operation(previous_id)
            if (not latest or latest[0] != confirmed or not acknowledged or
                    acknowledged.get("state") != "complete" or
                    acknowledged.get("workspace") != self.runtime.workspace_name or
                    acknowledged.get("target_branch_id") != source_branch.branch_id or
                    acknowledged.get("target_session_id") != source_branch.session_id or
                    (acknowledged.get("target") or {}).get("snapshot") != snapshot):
                raise TimelineConflict("The menu archive has no matching acknowledgment")
            # A creating/forking operation originally records the incoming
            # descriptor (possibly its parent's checkpoint). Its own branch's
            # checkpoint is written by _apply_python under a stable key.
            if acknowledged.get("kind") in {"hardcore_new", "new_session", "fork"}:
                checkpoint_id = self.runtime.timeline.event_id(f"session-save:unity-target:{previous_id}")
            else:
                checkpoint_id = (acknowledged.get("target") or {}).get("checkpoint_id")
            if checkpoint_id != confirmed["checkpoint_id"]:
                raise TimelineConflict("The acknowledgment identifies another checkpoint")

        def persist_prepared():
            operation["source"] = confirmed
            operation["source_kind"] = "confirmed_menu_archive"
            operation["state"] = "prepared"
            self.store.put_operation(operation)

        self.restoration.prepare_confirmed_archive(
            source_branch.branch_id, confirmed["checkpoint_id"], validate_source=validate_source,
            persist_prepared=persist_prepared, suspend_reason="Unity menu operation awaits confirmation",
        )
        return operation

    def _terminal_archive(self, branch_id, snapshot):
        checkpoints = self.store.checkpoints(branch_id)
        if not checkpoints or checkpoints[0]["snapshot"] != snapshot:
            raise TimelineConflict("Only the exact latest archive can identify a finished Ironman run")
        return checkpoints[0]

    def _commit(self, operation):
        if operation["state"] in {"committed", "complete"}:
            return operation
        if operation["state"] not in {"prepared", "applying"}:
            raise TimelineConflict("Transition is not prepared")
        self._normalize_sandbox_selection(operation)
        operation["state"] = "applying"
        self.store.put_operation(operation)
        try:
            if self.restoration.journal.pending(self.runtime.workspace_name) is not None:
                self.restoration.recover()
                self.runtime.state.poison("Unity transition still awaits acknowledgment")
            with self.runtime.state.bind(self.runtime.state.current_ticket()):
                self._apply_python(operation)
            self.runtime.state.poison("Unity transition still awaits acknowledgment")
        except Exception:
            if (self.restoration.journal.pending(self.runtime.workspace_name) is None
                    and self.runtime.selection.branch_id == operation["source_branch_id"]):
                operation["state"] = "prepared"
                self.store.put_operation(operation)
                self.runtime.state.poison("Unity transition failed and can be retried or cancelled")
            raise
        operation["state"] = "committed"
        self.store.put_operation(operation)
        return operation

    def _apply_python(self, operation):
        kind = operation["kind"]
        target = operation["target"]
        branch_id = operation["target_branch_id"]
        if self.runtime.selection.branch_id not in {operation["source_branch_id"], branch_id}:
            raise TimelineConflict("Selection differs from the pending transition")
        if operation.get("selection_style") == "existing_branch":
            if self.runtime.selection.branch_id != branch_id:
                self.restoration.activate_branch(branch_id, target["checkpoint_id"])
        elif kind in {"checkpoint", "resume"}:
            is_hardcore = self.store.hardcore_policy(operation["target_session_id"]) is not None
            self.restoration.resume_branch(branch_id, target["checkpoint_id"],
                                           skip_unchanged=is_hardcore)
        elif self.runtime.selection.branch_id == branch_id:
            pass  # Python journal recovery already committed this selection.
        elif kind == "fork":
            self.restoration.restore(target["checkpoint_id"], branch_id=branch_id,
                                     checkpoint_branch_id=target["branch_id"])
        else:
            if kind == "hardcore_new":
                snapshot = JsonDocument(operation["initial_python"])
                self.store.register_hardcore(operation["target_session_id"], self.runtime.workspace_name)
            else:
                checkpoint = self.runtime.repository.get_event(target["branch_id"], target["checkpoint_id"])
                snapshot = JsonDocument(checkpoint.payload.to_dict()["snapshot"])
            try:
                existing = self.runtime.repository.get_branch(branch_id)
            except TimelineNotFound:
                existing = None
            if existing is not None and existing.head_sequence:
                initial = next(event for event in SessionTimeline(self.runtime.repository, branch_id).events()
                               if event.kind is EventKind.CHECKPOINT)
                if JsonDocument(initial.payload.to_dict()["snapshot"]) != snapshot:
                    raise TimelineConflict("The new session has a different initial snapshot")
                self.restoration.resume_branch(branch_id, initial.event_id)
            else:
                self.restoration.start_session(initial_snapshot=snapshot,
                    session_id=operation["target_session_id"], branch_id=branch_id)
        if kind in {"fork", "new_session", "hardcore_new"}:
            with self.runtime.state.bind(self.runtime.state.current_ticket()):
                checkpoint = self.restoration.checkpoint(key="unity-target:" + operation["operation_id"], label="Начало ветки")
            self.store.put_checkpoint({"checkpoint_id": checkpoint.event_id, "branch_id": branch_id,
                "sequence": checkpoint.sequence, "label": "Начало ветки", "snapshot": target["snapshot"]})
            self.store.rename(branch_id, self._name(operation["intent"].get("name") or "Ответвление"))
            if kind in {"new_session", "hardcore_new"}:
                default_name = "Хардкор" if kind == "hardcore_new" else "Новая история"
                self.store.rename(operation["target_session_id"], self._name(operation["intent"].get("name") or default_name))

    def _abort(self, operation):
        if operation["state"] == "aborted":
            return operation
        if operation["state"] not in {"prepared", "preparing"}:
            raise TimelineConflict("An applied transition must be completed, not cancelled")
        if operation["state"] == "preparing":
            with self.runtime.state.exclusive():
                self._ingest_events(operation)
        source = self.runtime.repository.get_branch(operation["source_branch_id"])
        if ("source" in operation and not operation.get("reconnect")
                and operation.get("selection_style") != "existing_branch"
                and operation.get("source_kind") != "confirmed_menu_archive"
                and not self._ended_session(source.session_id)):
            self.restoration.resume_branch(operation["source_branch_id"], operation["source"]["checkpoint_id"])
        if operation["kind"] == "hardcore_new":
            # A failed application may already have registered its identity. Never
            # let that reserved branch become a Sandbox branch or block a new run.
            self.store.close_hardcore(operation["target_session_id"], self.runtime.workspace_name,
                                      "aborted:" + operation["operation_id"])
        operation["state"] = "aborted"
        self.store.put_operation(operation)
        self._settle_admission()
        return operation

    def _ingest_events(self, operation):
        if self.runtime.selection.branch_id != operation["source_branch_id"]:
            raise TimelineConflict("Buffered world events belong to another branch")
        ingress = UnityTimelineIngress(self.runtime)
        for character, messages in operation["intent"].get("runtime_events", {}).items():
            if messages:
                ingress.ingest({"req_id": "checkpoint-events:" + operation["operation_id"] + ":" + character,
                                "type": "world_events", "context": {"runtime_events": messages}}, character, [character])
