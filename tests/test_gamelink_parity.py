"""Synthetic-only parity harness tests. Never import the application in pytest."""
from copy import deepcopy
from io import StringIO
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import gamelink_parity as parity


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    traces = []
    for _ in range(2):
        folder = tmp_path_factory.mktemp("abc") / "capture"
        subprocess.run([sys.executable, "-I", "-B", parity.__file__, "capture", str(folder)],
                       cwd=folder.parent, check=True, timeout=90)
        assert "BLOCKED" in parity.load(folder / "report.json")["parity"]
        traces.append(parity.load(folder / "python.json"))
    return traces


def row(trace, name):
    return next(r for r in trace["rows"] if r["name"] == name)


def test_real_python_repeat_is_not_rust(runs):
    first, second = runs
    assert parity.compare(first, second, "python") == []
    with pytest.raises(ValueError, match="engine"):
        parity.compare(first, second)
    with pytest.raises(ValueError, match="identical"):
        parity.compare(first, first, "python")


def test_game_link_and_hardcore_observations(runs):
    trace = runs[0]
    assert parity.findings(trace["rows"]) == []
    for name in ("old-turn", "observer-turn", "same", "conflict", "handoff-repeat"):
        assert not row(trace, name)["calls"]
        assert not row(trace, name)["history"]
    assert row(trace, "empty")["frames"][0]["status"] == "ABORTED"
    assert row(trace, "combat-Kind")["views"]["Kind"]
    assert row(trace, "combat-Crazy")["views"]["Crazy"]
    assert not row(trace, "combat-Cappie")["views"]["Cappie"]
    for name in ("personal-a", "personal-b", "fresh"):
        turn = row(trace, name)
        assert turn["frames"][0]["body"]["data"]["hardcore_actor_memory"] == turn["packet"]["context"]["hardcore_actor_memory"]
    assert row(trace, "late")["frames"][0]["uid"] == row(trace, "personal-a")["frames"][0]["uid"]
    assert row(trace, "sibling")["frames"][0]["uid"] == row(trace, "personal-b")["frames"][0]["uid"]


def test_changes_in_roles_audience_links_order_or_identity_survive_normalization(runs):
    first, second = runs
    changed = deepcopy(second)
    row(changed, "trusted")["calls"][0]["messages"][0]["role"] = "user"
    row(changed, "combat-Kind")["views"]["Crazy"] = row(changed, "combat-Kind")["views"]["Kind"]
    row(changed, "death")["history"][0]["links"].append(["cause", "another-event"])
    row(changed, "late")["frames"][0]["uid"] = row(changed, "sibling")["frames"][0]["uid"]
    row(changed, "budget")["history"].reverse()
    row(changed, "personal-b")["calls"][0]["owner"] = row(changed, "personal-a")["calls"][0]["owner"]
    differences = parity.compare(first, changed, "python")
    assert {"trusted.calls", "combat-Kind.views", "death.history", "late.frames", "budget.history",
            "personal-b.calls"} <= set(differences)
    issues = parity.findings(changed["rows"])
    assert "fresh: shared identity" in issues
    assert "combat-Kind: history leak to Crazy" in issues
    assert "trusted: wrong instruction authority" in issues


def test_unpaired_inputs_are_blocked(runs):
    first, second = runs
    for mutate in (
        lambda t: t["rows"].pop(),
        lambda t: t["rows"].append(t["rows"][-1]),
        lambda t: t["manifest"]["settings"].clear(),
        lambda t: row(t, "fresh")["packet"]["context"]["hardcore_actor_memory"].update(epoch=0),
        lambda t: row(t, "flush")["frames"].clear(),
        lambda t: row(t, "combat-Kind")["calls"][0]["messages"].clear(),
    ):
        changed = deepcopy(second)
        mutate(changed)
        with pytest.raises(ValueError):
            parity.compare(first, changed, "python")


def test_bridge_requires_isolation_and_actual_reply():
    manifest = {"revisions": {"rust": {"head": "synthetic"}}, "steps": parity.corpus()}
    ready = dict(engine="rust", synthetic=True, offline=True, sandbox=str(uuid.uuid4()),
                 revision=manifest["revisions"]["rust"])
    for override in ({"synthetic": False}, {"offline": False}, {"revision": {}}, {}):
        source = StringIO(parity.canonical(ready | override) + "\n")
        sink = StringIO()
        with pytest.raises(ValueError):
            parity.rust_capture(manifest, source, sink)
        assert len(sink.getvalue().splitlines()) == (1 if override else 2)


def test_no_aliasing_time_or_task_ids():
    def samples(first, second):
        return parity.normalized([dict(frames=[dict(uid=first, created_at=1), dict(uid=second, created_at=2)],
                                       history=[])])

    a, b, c = [str(uuid.uuid4()) for _ in range(3)]
    assert samples(a, b) == samples(b, c)
    assert samples(a, b) != samples(c, c)
    assert samples(a, b)[0]["frames"][0]["created_at"] != samples(a, b)[0]["frames"][1]["created_at"]


def test_uuid_formats_local_clocks_and_plain_parts_are_equivalent(runs):
    first, second = runs
    trace = deepcopy(second)
    target = row(trace, "a")["frames"][0]["body"]
    for field in ("session_id", "branch_id", "actor_id"):
        target[field] = str(uuid.UUID(target[field]))
    task = row(trace, "world")["frames"]
    for f in task:
        f["uid"] = uuid.UUID(f["uid"]).hex
        f["body"].update(created_at=0, updated_at=0)
        f["body"]["revision"] += 8
    for part in ("before", "messages"):
        message = row(trace, "world")["calls"][0][part][-1]
        message["content"] = message["content"][0]["text"]
        message["time"] = "2030-01-02T03:04:05+00:00"
    result = task[-1]["body"]["result"]
    result["segments"] = [{"text": result["response"]}]
    assert parity.compare(first, trace, "python") == []


@pytest.mark.parametrize("name,field,mutate", [
    ("old-write", "frames", lambda r: r["frames"][0].update(ok=True)),
    ("old-poll", "frames", lambda r: r["frames"][0].update(error="unknown action")),
    ("handoff-repeat", "owner", lambda r: r.update(owner="old")),
    ("handoff-repeat", "frames", lambda r: r["frames"][0]["body"]["data"].update(client_id="old")),
    ("world", "frames", lambda r: r["frames"][-1]["body"]["result"].update(effects=["damage"])),
    ("world", "frames", lambda r: r["frames"][-1]["body"]["result"].update(
        segments=[{"text": "synthetic reply", "effects": ["damage"]}])),
    ("world", "calls", lambda r: r["calls"][0]["before"][0].update(content="no lore")),
    ("world", "calls", lambda r: r["calls"][0]["messages"].reverse()),
    ("world", "calls", lambda r: r["calls"].append(deepcopy(r["calls"][0]))),
    ("world", "frames", lambda r: r["frames"].insert(1, deepcopy(r["frames"][0]))),
    ("world", "frames", lambda r: r["frames"][-1]["body"].update(uid=uuid.uuid4().hex)),
    ("world", "other_frames", lambda r: r["other_frames"].update(watch=[r["frames"][-1]])),
    ("personal-b", "calls", lambda r: r["calls"][0]["messages"][0].update(content="private-personal-a")),
    ("personal-b", "frames", lambda r: r["frames"][0]["body"]["data"]["hardcore_actor_memory"].update(epoch=9)),
    ("late", "frames", lambda r: r["frames"][0]["body"].update(result={"response": "leak"})),
    ("death", "frames", lambda r: r["frames"][0]["body"].update(reset_event_id=uuid.uuid4().hex)),
    ("a", "frames", lambda r: r["frames"][0]["body"].update(actor_id=parity.ident("b"))),
    ("a", "branch", lambda r: r.update(branch=uuid.uuid4().hex)),
    ("budget", "history", lambda r: r["history"][0]["payload"].update(time=42)),
    ("budget", "history", lambda r: r["history"][0].update(sequence=987)),
    ("budget", "views", lambda r: r["views"]["Kind"].reverse()),
])
def test_semantic_differences_survive(runs, name, field, mutate):
    first, second = runs
    trace = deepcopy(second)
    mutate(row(trace, name))
    assert f"{name}.{field}" in parity.compare(first, trace, "python")


def test_aliases_and_clock_regressions_are_not_renumbered_away(runs):
    first, second = runs
    trace = deepcopy(second)
    frames = row(trace, "world")["frames"]
    for frame in frames:
        frame["uid"] = frame["body"]["uid"] = row(trace, "repeat")["frames"][0]["uid"]
        frame["body"]["revision"] += 2
    assert "world.frames" in parity.compare(first, trace, "python")
    assert any("world: inconsistent task" in issue for issue in parity.findings(trace["rows"]))
    trace = deepcopy(second)
    row(trace, "world")["frames"][-1]["body"]["updated_at"] -= 1
    assert "world.frames" in parity.compare(first, trace, "python")
    assert "world: inconsistent task chronology" in parity.findings(trace["rows"])


def test_new_occurrence_does_not_shift_independent_ids(runs):
    first, second = runs
    trace = deepcopy(second)
    extra = deepcopy(row(trace, "flush")["history"][0])
    extra["id"] = uuid.uuid4().hex
    row(trace, "flush")["history"].append(extra)
    assert parity.compare(first, trace, "python") == ["flush.history"]


def test_partial_evidence_cannot_pass_full_gate(runs, tmp_path):
    reference, other = runs
    header = dict(engine="rust", sandbox=other["sandbox"], manifest=other["manifest"],
                  checkout=other["manifest"]["revisions"]["rust"])
    partial = dict(header, rows=other["rows"][:46])
    with pytest.raises(ValueError):
        parity.compare(reference, partial)
    path = tmp_path / "sample.jsonl"
    path.write_text("\n".join(map(parity.canonical, [header, *partial["rows"]])), encoding="utf-8")
    report = parity.prefix_report(reference, [path])
    assert report["basic_gate"].startswith("BLOCKED")
    assert report["comparisons"][0]["steps"] == 46
    assert not report["comparisons"][0]["differences"]
    header["checkout"] = {}
    path.write_text("\n".join(map(parity.canonical, [header, *partial["rows"]])), encoding="utf-8")
    with pytest.raises(ValueError, match="checkout"):
        parity.prefix_report(reference, [path])


@pytest.fixture
def early(runs):
    # Synthetic timing variant. The comparator must leave the supplied rows unchanged.
    trace = deepcopy(runs[1])
    row(trace, "death")["frames"].append(deepcopy(row(trace, "late")["frames"][0]))
    row(trace, "late")["frames"] = []
    return trace


@pytest.mark.parametrize("reverse", [False, True])
def test_death_delivery_remains_at_its_observed_step(runs, early, reverse):
    if reverse:
        row(early, "death")["frames"].reverse()
    original = deepcopy(early)
    assert parity.compare(runs[0], early, "python") == ["death.frames", "late.frames"]
    assert parity.findings(early["rows"]) == []
    assert early == original


@pytest.mark.parametrize("field,value", [
    ("uid", "different-task"),
    ("status", "SUCCESS"),
    ("type", "error"),
    ("result", {"response": "leak"}),
    ("body.uid", "different-task"),
    ("body.status", "PENDING"),
    ("body.result", {"effects": ["damage"]}),
    ("body.result", []),
    ("body.data.req_id", "sibling-request"),
    ("body.data.character", "Crazy"),
    ("body.data.client_id", "watch"),
    ("body.data.result", {"response": "leak"}),
    ("body.client_id", "old"),
    ("req_id", "unrelated"),
    ("client_id", "watch"),
    ("body.data.client_role", "observer"),
    ("body.data.hardcore_actor_memory.actor_instance_id", parity.ident("b")),
    ("body.data.hardcore_actor_memory.epoch", 1),
    ("body.data.hardcore_actor_memory.session_id", "other-run"),
    ("body.data.hardcore_actor_memory.branch_id", "other-branch"),
])
def test_empty_late_requires_exact_cancelled_frame(early, field, value):
    target = row(early, "death")["frames"][1]
    *parents, key = field.split(".")
    for parent in parents:
        target = target[parent]
    target[key] = value
    with pytest.raises(ValueError, match="death/late"):
        parity.validate(early, early["manifest"], "python")


@pytest.mark.parametrize("step", ["death", "retry-death", "late", "sibling", "fresh"])
def test_cancelled_must_be_unique_across_all_deliveries(early, step):
    row(early, step)["frames"].append(deepcopy(row(early, "death")["frames"][1]))
    with pytest.raises(ValueError, match="death/late"):
        parity.validate(early, early["manifest"], "python")


@pytest.mark.parametrize("mutate", [
    lambda a: a["death"]["frames"].pop(),
    lambda a: a["retry-death"]["frames"].append(a["death"]["frames"].pop()),
    lambda a: a["death"]["other_frames"].update(watch=[a["death"]["frames"].pop()]),
    lambda a: a["fresh"]["other_frames"].update(watch=[a["death"]["frames"][1]]),
    lambda a: a["death"].update(owner="watch"),
    lambda a: a["reconnect"]["frames"][0].update(owns_player_input=False),
    lambda a: a["death"]["frames"][0]["body"].update(epoch=True),
    lambda a: a["fresh"]["history"].append(dict(a["flush"]["history"][0],
        payload={"nested": {"uid": a["personal-a"]["frames"][0]["uid"]}})),
    lambda a: a["late"].update(owner="old"),
    lambda a: a["personal-a"]["frames"][0].update(status="ABORTED"),
    lambda a: a["personal-a"]["calls"].clear(),
    lambda a: a["death"]["frames"][0].update(ok=False),
    lambda a: a["death"]["frames"][0]["body"].update(actor_id=parity.ident("b")),
    lambda a: a["death"]["frames"][0]["body"].update(reset_event_id="unrelated"),
    lambda a: a["death"]["history"].clear(),
    lambda a: a["death"]["history"].append(a["flush"]["history"][0]),
    lambda a: a["death"]["history"][0].update(kind="CharacterMessage"),
    lambda a: a["retry-death"]["history"].append(a["flush"]["history"][0]),
    lambda a: a["late"]["history"].append(a["flush"]["history"][0]),
    lambda a: a["late"]["views"]["Kind"].append("stale"),
    lambda a: a["sibling"]["history"].append(dict(a["flush"]["history"][0],
        payload={"request_id": a["personal-a"]["packet"]["req_id"]})),
    lambda a: a["death"]["frames"].__setitem__(1, deepcopy(a["sibling"]["frames"][0])),
    lambda a: a["sibling"]["frames"].clear(),
])
def test_empty_late_cannot_cover_missing_evidence_or_stale_writes(early, mutate):
    mutate({r["name"]: r for r in early["rows"]})
    with pytest.raises(ValueError):
        parity.validate(early, early["manifest"], "python")


@pytest.fixture
def personal_history(runs):
    # Rust records the admitted reaction as a private UnityEvent keyed by req_id.
    rows = deepcopy(runs[0]["rows"])
    index = {r["name"]: r for r in rows}
    turn = index["personal-a"]
    packet = turn["packet"]
    scope = packet["context"]["hardcore_actor_memory"]
    owner = turn["calls"][0]["owner"]
    event = dict(id=packet["req_id"], session=scope["session_id"], branch=scope["branch_id"],
                 kind="UnityEvent", actor=None, payload={"text": "[Combat] ONLY_KIND"},
                 observers=[owner], links=[], sequence=2, time=1797768000)
    turn["history"] = [event]
    turn["views"][owner] = [event["id"]]
    return index


def test_private_reaction_is_visible_only_to_its_confirmed_owner(personal_history):
    index = personal_history
    turn = index["personal-a"]
    owner = turn["calls"][0]["owner"]
    assert owner == parity._hardcore_owner(turn["packet"]["context"]["hardcore_actor_memory"])
    assert owner != index["personal-b"]["calls"][0]["owner"]
    assert owner != index["fresh"]["calls"][0]["owner"]
    assert not parity.findings(list(index.values()))


@pytest.mark.parametrize("recipient", ["personal-b", "fresh", "Kind", "Crazy", "arbitrary"])
@pytest.mark.parametrize("where", ["observers", "views", "both", "including-call"])
def test_other_instance_epoch_or_template_cannot_claim_private_reaction(personal_history, recipient, where):
    index = personal_history
    turn = index["personal-a"]
    event = turn["history"][0]
    target = index[recipient]["calls"][0]["owner"] if recipient in index else recipient
    if where != "views":
        event["observers"] = [target]
    if where != "observers":
        turn["views"][turn["calls"][0]["owner"]] = []
        turn["views"][target] = [event["id"]]
    if where == "including-call":
        turn["calls"][0]["owner"] = target
    assert f"personal-a: history leak to {target}" in parity.findings(list(index.values()))


@pytest.mark.parametrize("mutate", [
    lambda r: r["calls"].clear(),
    lambda r: r["calls"][0].pop("request"),
    lambda r: r["calls"][0].update(request="unrelated"),
    lambda r: r["packet"].pop("req_id"),
    lambda r: r["packet"]["data"].pop("reaction_events"),
    lambda r: r["packet"]["data"]["reaction_events"][0].update(observers=[]),
    lambda r: r["packet"]["context"]["dialogue"].update(responder_actor_id=parity.ident("b")),
    lambda r: r["frames"][0]["body"]["data"].update(req_id="unrelated"),
    lambda r: r["history"][0]["payload"].update(text="SECRET_CRAZY"),
    lambda r: r["history"][0]["payload"].update(text="HIDDEN_EMPTY"),
    lambda r: r["history"][0].update(session="wrong-session"),
    lambda r: r["history"][0].update(branch="wrong-branch"),
    lambda r: r["history"][0].update(id="wrong-request"),
    lambda r: r["history"][0]["observers"].clear(),
    lambda r: r["views"][r["calls"][0]["owner"]].clear(),
    lambda r: r["history"][0]["observers"].append("Kind"),
    lambda r: r["views"]["Kind"].append(r["history"][0]["id"]),
    lambda r: r["history"][0]["observers"].append(r["calls"][0]["owner"]),
    lambda r: r["views"][r["calls"][0]["owner"]].append(r["history"][0]["id"]),
])
def test_private_reaction_requires_request_and_both_audiences(personal_history, mutate):
    mutate(personal_history["personal-a"])
    issues = parity._history_checks(list(personal_history.values()))
    assert any(issue.startswith("personal-a:") for issue in issues)


def test_matching_forged_epoch_in_all_recipients_still_requires_binding(personal_history):
    turn = personal_history["personal-a"]
    scope = turn["packet"]["context"]["hardcore_actor_memory"]
    scope["epoch"] += 1
    turn["frames"][0]["body"]["data"]["hardcore_actor_memory"] = deepcopy(scope)
    forged = parity._hardcore_owner(scope)
    turn["calls"][0]["owner"] = forged
    turn["views"] = {forged: [turn["history"][0]["id"]]}
    turn["history"][0]["observers"] = [forged]
    assert f"personal-a: history leak to {forged}" in parity._history_checks(list(personal_history.values()))
