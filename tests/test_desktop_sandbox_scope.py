from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.state_barrier import StateUnavailable
from domain.timeline import EventKind, InvalidTimelineOperation
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services.conversation_timeline import ConversationTimeline
from services.session_timeline import SessionTimeline
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import UnitySessions


@pytest.fixture
def sessions(tmp_path):
    database = tmp_path / "timeline.sqlite"
    repository = SQLiteTimelineRepository(database)
    runtime = SessionTimelineRuntime(repository, repository)
    store = SQLiteUnitySessions(lambda: sqlite3.connect(database))
    return UnitySessions(SimpleNamespace(runtime=runtime), store)


def publish(runtime, text):
    ConversationTimeline(runtime).record_message(
        {"message_id": "same-id", "content": text}, ("Kind",), actor_id="Player", player=True,
    )


def transition(sessions, target, *, state="complete", suffix=""):
    source = sessions.runtime.timeline.branch
    sessions.store.put_operation({
        "operation_id": f"{source.branch_id}:{target.branch_id}:{suffix}",
        "workspace": sessions.runtime.workspace_name,
        "state": state,
        "source_branch_id": source.branch_id,
        "target_branch_id": target.branch_id,
    })
    sessions.runtime.activate(target.branch_id)


def hardcore(sessions):
    result = SessionTimeline.create(sessions.runtime.repository)
    sessions.store.register_hardcore(result.branch.session_id, sessions.runtime.workspace_name)
    return result


def content(sessions, scope):
    with sessions.desktop_sandbox_access(scope) as timeline:
        return timeline.repository.find_message(timeline.branch_id, "same-id").payload.to_dict()["content"]


def test_offline_hardcore_keeps_distinct_regular_history_and_does_not_move_runtime(sessions):
    runtime = sessions.runtime
    regular = runtime.timeline
    publish(runtime, "ordinary Sandbox")
    before_switch = sessions.desktop_sandbox_scope("Kind")
    run = hardcore(sessions)
    transition(sessions, run)
    publish(runtime, "private Hardcore")
    authoritative = runtime.selection
    reopened = UnitySessions(SimpleNamespace(runtime=runtime), sessions.store)
    after_switch = reopened.desktop_sandbox_scope("Kind")
    assert content(reopened, after_switch) == "ordinary Sandbox"
    assert after_switch.session_id == regular.branch.session_id
    assert runtime.selection == authoritative
    with pytest.raises(StateUnavailable):
        content(reopened, before_switch)
    assert runtime.timeline.repository.find_message(run.branch_id, "same-id").payload.to_dict()["content"] == "private Hardcore"
    transition(sessions, regular)
    assert content(sessions, sessions.desktop_sandbox_scope("Kind")) == "ordinary Sandbox"
    with pytest.raises(StateUnavailable):
        content(sessions, after_switch)


def test_latest_regular_source_survives_completed_hardcore_chain(sessions):
    runtime = sessions.runtime
    regular_first = runtime.timeline
    publish(runtime, "first Sandbox")
    regular_second = SessionTimeline.create(runtime.repository)
    transition(sessions, regular_second)
    publish(runtime, "second Sandbox")
    run = hardcore(sessions)
    transition(sessions, run)
    transition(sessions, run, suffix="checkpoint")
    sessions.store.close_hardcore(run.branch.session_id, runtime.workspace_name, "ended")
    later_run = hardcore(sessions)
    transition(sessions, later_run)
    assert content(sessions, sessions.desktop_sandbox_scope("Kind")) == "second Sandbox"
    assert sessions.desktop_sandbox_scope("Kind").branch_id != regular_first.branch_id


def test_no_fallback_to_unproved_world_or_pending_transition(sessions):
    runtime = sessions.runtime
    run = hardcore(sessions)
    transition(sessions, run, state="aborted")
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_scope("Kind")
    unproved_other = SessionTimeline.create(runtime.repository)
    transition(sessions, unproved_other, state="prepared")
    with pytest.raises(StateUnavailable):
        sessions.desktop_sandbox_scope("Kind")


def test_actor_epoch_invalidates_queued_desktop_access(sessions):
    runtime = sessions.runtime
    old = sessions.desktop_sandbox_scope("Kind")
    runtime.timeline.publish(EventKind.CONTEXT_RESET, observers=("Kind",), key="reset-Kind")
    with pytest.raises(StateUnavailable):
        content(sessions, old)
    current = sessions.desktop_sandbox_scope("Kind")
    assert current.context_epoch == old.context_epoch + 1
    with pytest.raises(InvalidTimelineOperation):
        sessions.desktop_sandbox_scope("hc_actor_opaque")
