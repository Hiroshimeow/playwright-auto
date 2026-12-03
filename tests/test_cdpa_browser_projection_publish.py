from __future__ import annotations

from pathlib import Path

import pytest

import playwright_auto.cdpa_worker as worker_module
from test_cdpa_worker import setup_task


def _pages(url="https://chatgpt.com/c/one"):
    return [{"page_id": "page-1", "url": url, "endpoint_id": "9222"}]


def _inventory(observed_at, *, pages=None, connected=True, endpoint_connected=None):
    pages = _pages() if pages is None else pages
    return {
        "connected": connected,
        "observed_at": observed_at,
        "page_count": len(pages),
        "pages": pages,
        "endpoint_connected": endpoint_connected if endpoint_connected is not None else {"9222": True},
    }


@pytest.fixture
def harness(tmp_path: Path, monkeypatch):
    _config, store, first, worker = setup_task(tmp_path, task_id="task-proj-a")
    others = [
        store.create_task("another goal", requested_team=f"team{i}", task_id=f"task-proj-{i}")
        for i in range(3)
    ]
    worker.hydrate_runtime()
    assert worker.registry is not None
    for state in (first, *others):
        worker.registry.update_task(state, now=0.0)
    calls: list[str] = []
    original = worker_module.build_task_projection

    def counting(raw, **kwargs):
        calls.append(str(raw.get("task_id")))
        return original(raw, **kwargs)

    monkeypatch.setattr(worker_module, "build_task_projection", counting)
    clock = {"now": 1000.0}
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: clock["now"])
    return SimpleHarness(worker, store, calls, clock, [first, *others])


class SimpleHarness:
    def __init__(self, worker, store, calls, clock, states):
        self.worker, self.store, self.calls, self.clock, self.states = worker, store, calls, clock, states
        self.count = len(states)

    def publish(self, projection):
        before = len(self.calls)
        self.worker._publish_browser_projection(projection)
        return len(self.calls) - before


def test_idle_inventory_publish_with_only_observed_at_change_skips_rebuild(harness):
    assert harness.publish(_inventory("2026-01-01T00:00:00Z")) == harness.count
    assert harness.publish(_inventory("2026-01-01T00:00:05Z")) == 0
    snapshot = harness.worker.runtime_db.get_snapshot("browser")
    assert snapshot["payload"]["observed_at"] == "2026-01-01T00:00:05Z"
    assert harness.worker._browser_projection["observed_at"] == "2026-01-01T00:00:05Z"


def test_ten_idle_publishes_measurement(harness):
    total = sum(harness.publish(_inventory(f"2026-01-01T00:00:{i:02d}Z")) for i in range(10))
    # one initial rebuild; the nine idle ticks add nothing (HEAD: 10 * N)
    assert total == harness.count


@pytest.mark.parametrize(
    "changed",
    [
        {"pages": _pages("https://chatgpt.com/c/two")},
        {"pages": _pages() + [{"page_id": "page-2", "url": "https://chatgpt.com/", "endpoint_id": "9222"}]},
        {"connected": False},
        {"endpoint_connected": {"9222": False}},
    ],
)
def test_input_change_forces_full_rebuild(harness, changed):
    harness.publish(_inventory("t1"))
    assert harness.publish(_inventory("t2", **changed)) == harness.count


def test_registry_manifest_change_forces_rebuild_on_next_publish(harness):
    harness.publish(_inventory("t1"))
    state = dict(harness.worker.registry.tasks_by_id["task-proj-a"])
    state["updated_at"] = "2099-01-01T00:00:00+00:00"
    harness.worker.registry.update_task(state, now=0.0)
    assert harness.publish(_inventory("t2")) == 1
    assert harness.publish(_inventory("t3")) == 0
    # _publish_affected semantics are unchanged: affected task is re-projected.
    before = len(harness.calls)
    harness.worker._publish_affected({"task-proj-a"})
    assert harness.calls[before:] == ["task-proj-a"]


def test_bounded_refresh_forces_rebuild_after_interval(harness):
    harness.publish(_inventory("t1"))
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS - 1
    assert harness.publish(_inventory("t2")) == 0
    harness.clock["now"] += 2
    assert harness.publish(_inventory("t3")) == harness.count
    assert harness.publish(_inventory("t4")) == 0


def test_rebuilt_projections_match_direct_build(harness):
    harness.publish(_inventory("t1", pages=_pages("https://chatgpt.com/c/x")))
    db = harness.worker.runtime_db
    expected = {
        task_id: db.get_task_detail(task_id) for task_id in harness.worker.registry.tasks_by_id
    }
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS + 1
    assert harness.publish(_inventory("t2", pages=_pages("https://chatgpt.com/c/x"))) == harness.count
    for task_id, before in expected.items():
        assert db.get_task_detail(task_id) == before


def _replace(harness, task_id, **fields):
    state = dict(harness.worker.registry.tasks_by_id[task_id])
    state.update(fields)
    harness.worker.registry.update_task(state, now=0.0)


def test_single_task_change_reprojects_only_that_task_and_waiting_tasks(harness):
    _replace(harness, "task-proj-1", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    harness.publish(_inventory("t1"))
    harness.calls.clear()
    _replace(harness, "task-proj-a", updated_at="2099-01-01T00:00:00+00:00")
    harness.publish(_inventory("t2"))
    waiting = {
        t for t, s in harness.worker.registry.tasks_by_id.items()
        if str(s.get("status")).upper() == "WAITING"
    }
    assert waiting
    assert sorted(harness.calls) == sorted({"task-proj-a"} | waiting)
    assert len(harness.calls) < harness.count


def test_running_task_resave_measurement(harness):
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    for i in range(10):
        _replace(harness, "task-proj-a", updated_at=f"2099-01-01T00:00:{i:02d}+00:00")
        harness.publish(_inventory(f"t{i + 1}"))
    assert harness.calls == ["task-proj-a"] * 10  # dd40ace: 10 * N full rebuilds


def test_task_added_or_removed_forces_full_rebuild(harness):
    harness.publish(_inventory("t1"))
    extra = harness.store.create_task("late", requested_team="late", task_id="task-proj-late")
    harness.worker.registry.update_task(extra, now=0.0)
    assert harness.publish(_inventory("t2")) == harness.count + 1
    del harness.worker.registry.tasks_by_id["task-proj-late"]
    assert harness.publish(_inventory("t3")) == harness.count


def test_incremental_projection_equals_fresh_build(harness):
    harness.publish(_inventory("t1"))
    _replace(harness, "task-proj-a", updated_at="2099-01-01T00:00:00+00:00")
    harness.publish(_inventory("t2"))
    db = harness.worker.runtime_db
    incremental = db.get_task_detail("task-proj-a")
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS + 1
    harness.publish(_inventory("t3"))
    assert db.get_task_detail("task-proj-a") == incremental
