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
    issues = parity.findings(trace["rows"])
    # These are independently reported contract defects, never required successes.
    assert not [s for s in issues if s.split(":")[0] not in {"old-turn", "observer-turn", "same", "conflict"}]
    for name in ("old-turn", "observer-turn", "same", "conflict"):
        if row(trace, name)["calls"]:
            assert any(msg.startswith(name + ":") for msg in issues)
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
