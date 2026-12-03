from __future__ import annotations

import dataclasses
import math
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


def test_single_task_change_reprojects_only_that_task_not_unchanged_waiting_tasks(harness):
    _replace(harness, "task-proj-1", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    harness.publish(_inventory("t1"))
    harness.calls.clear()
    _replace(harness, "task-proj-a", updated_at="2099-01-01T00:00:00+00:00")
    harness.publish(_inventory("t2"))
    # waiting_order did not change and the changed task is not WAITING.
    assert harness.calls == ["task-proj-a"]


def test_changed_waiting_task_reprojects_every_waiting_task(harness):
    _replace(harness, "task-proj-1", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    _replace(harness, "task-proj-2", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    harness.publish(_inventory("t1"))
    harness.calls.clear()
    _replace(harness, "task-proj-1", updated_at="2099-01-01T00:00:00+00:00")
    harness.publish(_inventory("t2"))
    assert sorted(harness.calls) == ["task-proj-1", "task-proj-2"]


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


# --- per-page diff, rolling refresh and key-member coverage -----------------

REFRESH_BATCH = getattr(worker_module, "PROJECTION_REFRESH_BATCH", 25)


def _page(page_id, url="https://chatgpt.com/c/x", endpoint="9222", **extra):
    return {"page_id": page_id, "url": url, "endpoint_id": endpoint, **extra}


def _reference(harness, task_id, page_id, endpoint="9222"):
    _replace(
        harness, task_id,
        roles={"WRITER": {"page_id": page_id, "browser_endpoint_id": endpoint, "status": "idle"}},
        updated_at=f"2097-01-01T00:00:00+00:00-{task_id}",
    )


@pytest.fixture
def paged(harness):
    """task-proj-a -> page-1, task-proj-0 -> page-2, task-proj-1 WAITING, task-proj-2 unreferenced."""
    _replace(harness, "task-proj-1", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    _reference(harness, "task-proj-a", "page-1")
    _reference(harness, "task-proj-0", "page-2")
    pages = [_page("page-1"), _page("page-2", "https://chatgpt.com/c/y")]
    harness.pages = pages
    harness.publish(_inventory("t0", pages=pages))
    harness.calls.clear()
    harness.waiting = {"task-proj-1"}
    return harness


def _only(*task_ids):
    return sorted(task_ids)


def _expected(harness, *task_ids):
    return sorted(set(task_ids) | harness.waiting)


@pytest.mark.parametrize("field", ["url", "online"])
def test_page_change_reprojects_only_referencing_task_and_waiting(paged, field):
    changed = [dict(paged.pages[0]), paged.pages[1]]
    changed[0][field] = "https://chatgpt.com/c/new" if field == "url" else True
    paged.publish(_inventory("t1", pages=changed))
    assert sorted(paged.calls) == _only("task-proj-a")
    assert len(paged.calls) < paged.count


def test_new_page_id_referenced_by_one_task_reprojects_that_task_only(paged):
    _reference(paged, "task-proj-2", "page-3")
    paged.publish(_inventory("t1", pages=paged.pages))
    paged.calls.clear()
    paged.publish(_inventory("t2", pages=[*paged.pages, _page("page-3")]))
    assert sorted(paged.calls) == _only("task-proj-2")


@pytest.mark.parametrize("extra", [{"title": "renamed"}, {"supported": False}])
def test_unread_page_fields_do_not_reproject(paged, extra):
    paged.publish(_inventory("t1", pages=[{**paged.pages[0], **extra}, paged.pages[1]]))
    assert paged.calls == []
    assert paged.worker._browser_projection["observed_at"] == "t1"


def test_unreferenced_page_reprojects_nothing_but_writes_snapshot(paged):
    pages = [*paged.pages, _page("page-other", "https://example.com/")]
    assert paged.publish(_inventory("t1", pages=pages)) == 0
    stored = paged.worker.runtime_db.get_snapshot("browser")["payload"]
    assert [p["page_id"] for p in stored["pages"]] == ["page-1", "page-2", "page-other"]


def test_removed_page_reprojects_referencing_task(paged):
    paged.publish(_inventory("t1", pages=[paged.pages[1]]))
    assert sorted(paged.calls) == _only("task-proj-a")


def test_duplicate_page_id_across_endpoints(paged):
    _reference(paged, "task-proj-2", "page-1", endpoint="9333")
    connected = {"9222": True, "9333": True}
    base = [*paged.pages, _page("page-1", "https://chatgpt.com/c/z", endpoint="9333")]
    paged.publish(_inventory("t1", pages=base, endpoint_connected=connected))
    paged.calls.clear()
    changed = [*paged.pages, _page("page-1", "https://chatgpt.com/c/z2", endpoint="9333")]
    paged.publish(_inventory("t2", pages=changed, endpoint_connected=connected))
    # Both tasks name page-1 (on different endpoints); task-proj-0 does not.
    assert sorted(paged.calls) == _only("task-proj-a", "task-proj-2")


def _all_details(harness):
    db = harness.worker.runtime_db
    return {t: db.get_task_detail(t) for t in harness.worker.registry.tasks_by_id}


def test_incremental_page_projection_equals_fresh_full_build_for_all_tasks(paged):
    worker = paged.worker
    changed = [_page("page-1", "https://chatgpt.com/c/moved", online=True), paged.pages[1]]
    paged.publish(_inventory("t1", pages=changed))
    incremental = _all_details(paged)
    assert "moved" in str(incremental["task-proj-a"])
    tasks, waiting_order, evidence = worker._projection_inputs()
    worker._upsert_task_projections(
        tasks, waiting_order, evidence, set(worker.registry.tasks_by_id),
        browser_pages=changed, browser_connected=True, endpoint_connected={"9222": True},
    )
    assert _all_details(paged) == incremental


@pytest.mark.parametrize(
    "changed", [{"connected": False}, {"endpoint_connected": {"9222": False}}]
)
def test_connectivity_change_still_forces_full_rebuild(paged, changed):
    assert paged.publish(_inventory("t1", pages=paged.pages, **changed)) == paged.count


def test_waiting_order_change_reprojects_waiting_tasks_only(paged, monkeypatch):
    original = worker_module.build_waiting_order
    monkeypatch.setattr(
        worker_module, "build_waiting_order",
        lambda tasks: {**original(tasks), "extra": {"rank": 1, "fifo": 1}},
    )
    paged.publish(_inventory("t1", pages=paged.pages))
    assert sorted(paged.calls) == sorted(paged.waiting)


def test_maintenance_evidence_change_forces_full_rebuild(paged, monkeypatch):
    _replace(paged, "task-proj-2", status="STOPPED", updated_at="2099-02-01T00:00:00+00:00")
    paged.publish(_inventory("t1", pages=paged.pages))
    paged.calls.clear()
    monkeypatch.setattr(
        paged.worker, "_writer_maintenance_evidence",
        lambda tasks: {"bindings": [{"binding_id": "b1", "task_id": "task-proj-2"}]},
    )
    assert paged.publish(_inventory("t2", pages=paged.pages)) == paged.count


def test_allowed_roots_change_forces_full_rebuild(paged, tmp_path):
    paged.worker.config = dataclasses.replace(
        paged.worker.config, repository_allowed_roots=(tmp_path,)
    )
    assert paged.publish(_inventory("t1", pages=paged.pages)) == paged.count


def test_publish_affected_reprojects_affected_and_waiting_tasks(paged):
    paged.worker._publish_affected({"task-proj-a"})
    assert sorted(paged.calls) == _expected(paged, "task-proj-a")


def _grow(harness, total):
    for i in range(total - harness.count):
        state = harness.store.create_task("bulk", requested_team=f"bulk{i}", task_id=f"task-bulk-{i}")
        harness.worker.registry.update_task(state, now=0.0)
    harness.count = total


def test_rolling_refresh_is_batched_and_covers_every_task(harness):
    _grow(harness, 40)
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS + 1
    refreshed: list[str] = []
    for i in range(math.ceil(40 / REFRESH_BATCH)):
        n = harness.publish(_inventory(f"t{i + 1}"))
        assert 0 < n <= REFRESH_BATCH and n < harness.count
        refreshed.extend(harness.calls)
        harness.calls.clear()
    assert sorted(refreshed) == sorted(harness.worker.registry.tasks_by_id)
    assert harness.publish(_inventory("t-done")) == 0


def test_time_only_advance_never_rebuilds_all_tasks_in_one_publish(harness):
    _grow(harness, 40)
    # Already RUNNING: re-saving it must not change the INBOX queue order.
    _replace(harness, "task-proj-a", status="RUNNING", updated_at="2098-03-01T00:00:00+00:00")
    harness.publish(_inventory("t0"))
    worst = 0
    for step in range(1, 13):  # 3 simulated minutes, one RUNNING task re-saving every 15 s
        harness.clock["now"] += 15
        _replace(harness, "task-proj-a", status="RUNNING", updated_at=f"2099-03-01T00:00:{step:02d}+00:00")
        worst = max(worst, harness.publish(_inventory(f"t{step}")))
    print(f"MEASURE worst per-publish build_task_projection count (N=40): {worst}")
    assert worst <= REFRESH_BATCH + 1


def test_set_pool_wait_defers_publish_to_the_callers_affected_set(harness):
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    affected: set[str] = set()
    state = harness.worker.registry.tasks_by_id["task-proj-a"]
    harness.worker._set_pool_wait(dict(state), waiting=True, affected=affected)
    assert "task-proj-a" in affected
    assert harness.calls == []
    harness.worker._publish_affected(affected)
    assert "task-proj-a" in harness.calls


def _queue_position(harness, task_id):
    detail = harness.worker.runtime_db.get_task_detail(task_id)

    def find(node):
        if isinstance(node, dict):
            if "queue_position" in node:
                return node["queue_position"]
            for value in node.values():
                found = find(value)
                if found is not None:
                    return found
        return None

    return find(detail)


QUEUE_IDS = ("task-proj-a", "task-proj-0", "task-proj-1", "task-proj-2")


def _make_inbox(harness, *task_ids):
    for task_id in task_ids:
        _replace(harness, task_id, status="INBOX", updated_at="2090-01-01T00:00:00+00:00")


def test_leaving_the_inbox_queue_updates_peer_queue_position_on_affected_publish(harness):
    _make_inbox(harness, *QUEUE_IDS)
    harness.publish(_inventory("t0"))
    before = {t: _queue_position(harness, t) for t in QUEUE_IDS}
    assert sorted(before.values()) == [1, 2, 3, 4]
    leader = min(before, key=before.get)
    state = dict(harness.worker.registry.tasks_by_id[leader])
    state.update(status="RUNNING", updated_at="2099-01-01T00:00:00+00:00")
    harness.worker._publish_affected(harness.worker.registry.update_task(state, now=0.0))
    after = {t: _queue_position(harness, t) for t in QUEUE_IDS if t != leader}
    assert sorted(after.values()) == [1, 2, 3]


def test_inventory_publish_updates_queue_positions_when_queue_order_changed(harness):
    _make_inbox(harness, "task-proj-a", "task-proj-0")
    harness.publish(_inventory("t0"))
    leader = min(("task-proj-a", "task-proj-0"), key=lambda t: _queue_position(harness, t))
    other = ({"task-proj-a", "task-proj-0"} - {leader}).pop()
    _replace(harness, leader, status="RUNNING", updated_at="2099-01-01T00:00:00+00:00")
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    assert _queue_position(harness, other) == 1
    assert other in harness.calls


def test_unchanged_queue_does_not_reproject_inbox_peers(harness):
    _make_inbox(harness, *QUEUE_IDS)
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    _replace(harness, "task-proj-2", updated_at="2099-01-01T00:00:00+00:00")
    harness.publish(_inventory("t1"))
    assert harness.calls == ["task-proj-2"]


# --- time budget on the stale refresh ----------------------------------------

def _slow_builds(harness, monkeypatch, seconds):
    inner = worker_module.build_task_projection

    def slow(raw, **kwargs):
        harness.clock["now"] += seconds
        return inner(raw, **kwargs)

    monkeypatch.setattr(worker_module, "build_task_projection", slow)


def _go_stale(harness, tasks):
    _grow(harness, tasks)
    harness.publish(_inventory("t0"))
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS + 1


def test_stale_refresh_stops_at_the_time_budget(harness, monkeypatch):
    _go_stale(harness, 40)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS / 2)
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    # elapsed is 0.5, 1.0, 1.5 budgets after builds 1-3, so the loop stops before build 4.
    assert len(harness.calls) == 3


def test_stale_refresh_projects_at_least_one_task_even_if_one_build_exceeds_the_budget(harness, monkeypatch):
    _go_stale(harness, 8)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS * 10)
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    assert len(harness.calls) == 1  # the first build exceeds the budget, the second is refused


def test_every_stale_task_is_eventually_refreshed_under_a_tight_budget(harness, monkeypatch):
    _go_stale(harness, 30)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS * 10)
    harness.clock["now"] -= 0  # each build advances the fake clock; staleness persists
    refreshed: list[str] = []
    for i in range(60):
        harness.calls.clear()
        harness.publish(_inventory(f"t{i + 1}"))
        if not harness.calls:
            break
        refreshed.extend(harness.calls)
        assert len(harness.calls) >= 1
    assert sorted(set(refreshed)) == sorted(harness.worker.registry.tasks_by_id)


# --- surviving-mutation coverage ---------------------------------------------

def test_page_id_moving_between_endpoints_reprojects_its_referencing_task(paged):
    connected = {"9222": True, "9333": True}
    paged.publish(_inventory("t1", pages=paged.pages, endpoint_connected=connected))
    paged.calls.clear()
    moved = [_page("page-1", paged.pages[0]["url"], endpoint="9333"), paged.pages[1]]
    paged.publish(_inventory("t2", pages=moved, endpoint_connected=connected))
    assert sorted(paged.calls) == _only("task-proj-a")


def test_online_key_appearing_as_none_reprojects_when_browser_connection_is_unknown(paged):
    unknown = {"connected": None, "observed_at": "t1", "page_count": 2,
               "pages": paged.pages, "endpoint_connected": {"9222": True}}
    paged.publish(unknown)
    paged.calls.clear()
    with_none = [{**paged.pages[0], "online": None}, paged.pages[1]]
    paged.publish({**unknown, "observed_at": "t2", "pages": with_none})
    assert sorted(paged.calls) == _only("task-proj-a")


def test_task_whose_role_stops_referencing_a_page_is_reprojected_through_its_own_key(paged):
    # Same updated_at: only the replaced task dict (not the timestamp) differs.
    state = dict(paged.worker.registry.tasks_by_id["task-proj-a"])
    state["roles"] = {}
    paged.worker.registry.update_task(state, now=0.0)
    paged.publish(_inventory("t1", pages=paged.pages))
    assert sorted(paged.calls) == _only("task-proj-a")


def test_projected_at_is_pruned_to_current_task_ids_on_full_rebuild(harness):
    harness.publish(_inventory("t0"))
    assert set(harness.worker._projection_projected_at) == set(harness.worker.registry.tasks_by_id)
    del harness.worker.registry.tasks_by_id["task-proj-2"]
    harness.publish(_inventory("t1"))
    assert set(harness.worker._projection_projected_at) == set(harness.worker.registry.tasks_by_id)
