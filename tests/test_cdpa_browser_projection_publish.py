from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import math
import queue
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

import playwright_auto.cdpa_worker as worker_module
from test_cdpa_worker import setup_task
from test_cdpa_worker_endpoints import _pool
from test_independent_agent_simple_ui import mark_responded, setup_agent
from test_stopped_writer_maintenance_api_projection import sealed_evidence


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


def test_browser_cycle_schedules_before_projection_and_drains_to_full_build(
    tmp_path, monkeypatch
):
    _config, _store, state, worker = setup_task(tmp_path, task_id="just-admitted")
    worker.hydrate_runtime()
    worker.registry.update_task(state, now=0.0)
    for index in range(304):
        worker.registry.update_task({
            **state,
            "task_id": f"paused-{index:03}",
            "team": f"paused-{index:03}",
            "status": "PAUSED",
        }, now=0.0)

    events = []
    original = worker_module.build_task_projection

    def build(raw, **kwargs):
        events.append(("build", raw["task_id"]))
        return original(raw, **kwargs)

    async def advance(path, context, **kwargs):
        events.append(("advance", "just-admitted"))
        return None

    async def browser_observation(context, **kwargs):
        return _inventory("connected")

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(worker_module, "build_task_projection", build)
    monkeypatch.setattr(worker_module, "build_browser_projection", browser_observation)
    monkeypatch.setattr(worker, "advance", advance)
    monkeypatch.setattr(worker, "_maintain_ambient_page_automation", noop)
    monkeypatch.setattr(worker, "_refresh_rate_limit_cooldown", noop)
    monkeypatch.setattr(worker, "_close_idle_independent_tabs", noop)
    monkeypatch.setattr(worker_module, "PROJECTION_REFRESH_BUDGET_SECONDS", math.inf)
    context = SimpleNamespace(pages=[])
    asyncio.run(worker.run_once(context))

    assert events[0] == ("advance", "just-admitted")
    unrelated = [task_id for kind, task_id in events[1:]
                 if kind == "build" and task_id.startswith("paused-")]
    assert len(unrelated) == REFRESH_BATCH - 1
    assert worker._projection_deferred_ids

    cycles = math.ceil(len(worker.registry.tasks_by_id) / REFRESH_BATCH)
    for _ in range(cycles - 1):
        asyncio.run(worker.run_once(context))
    assert not worker._projection_deferred_ids

    def stored_rows():
        with worker.runtime_db.connection() as connection:
            return connection.execute(
                "SELECT task_id, summary_json, detail_json, private_json FROM task_projection "
                "ORDER BY task_id"
            ).fetchall()

    incremental = stored_rows()
    assert len(incremental) == 305
    worker._projection_global_key = None
    worker._publish_browser_projection(_inventory("oracle"))
    assert stored_rows() == incremental


def test_rejected_budgeted_invalidation_keeps_unattempted_rows_for_later_cycles(
    harness, monkeypatch
):
    worker = harness.worker
    _reference(harness, "task-proj-0", "page-1")
    harness.publish(_inventory("initial"))
    disconnected = _inventory("new", connected=False, endpoint_connected={"9222": False})
    worker._publish_browser_projection(disconnected, defer_rows=True)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS * 10)
    db = worker.runtime_db
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("budgeted write rejected")

    harness.calls.clear()
    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="budgeted write rejected"):
            worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    assert len(harness.calls) == 1
    assert {task_id for task_id, _ in worker._pending_projection_rows} == set(harness.calls)
    assert worker._projection_deferred_ids == set(worker.registry.tasks_by_id)

    harness.calls.clear()
    for _ in range(harness.count):
        worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    assert set(harness.calls) == set(worker.registry.tasks_by_id)
    assert len(harness.calls) == harness.count
    assert not worker._pending_projection_rows
    assert not worker._projection_deferred_ids


@pytest.fixture
def scheduler_projection_cycle(tmp_path, monkeypatch):
    _config, _store, state, worker = setup_task(tmp_path, task_id="just-admitted")
    worker.hydrate_runtime()
    worker.registry.update_task(state, now=0.0)

    async def browser_observation(context, **kwargs):
        return _inventory("connected")

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(worker_module, "build_browser_projection", browser_observation)
    monkeypatch.setattr(worker, "_maintain_ambient_page_automation", noop)
    monkeypatch.setattr(worker, "_refresh_rate_limit_cooldown", noop)
    return worker, state, SimpleNamespace(pages=[])


def test_activation_with_only_pending_rows_waits_for_scheduler(scheduler_projection_cycle, monkeypatch):
    worker, state, context = scheduler_projection_cycle
    worker.config = dataclasses.replace(worker.config, independent_activation_enabled=True)
    worker._publish_browser_disconnected()
    unrelated = {f"paused-{index:02}" for index in range(44)}
    for task_id in sorted(unrelated):
        worker.registry.update_task({**state, "task_id": task_id, "team": task_id, "status": "PAUSED"}, now=0.0)
    db = worker.runtime_db
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("pending batch rolled back")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="pending batch rolled back"):
            worker._publish_affected(unrelated)
    assert {task_id for task_id, _ in worker._pending_projection_rows} == unrelated

    events = []
    original = worker_module.build_task_projection

    def build(raw, **kwargs):
        events.append(raw["task_id"])
        return original(raw, **kwargs)

    async def advance(path, context, **kwargs):
        events.append("advance")
        return state

    monkeypatch.setattr(worker_module, "build_task_projection", build)
    monkeypatch.setattr(worker, "advance", advance)
    monkeypatch.setattr(worker_module, "PROJECTION_REFRESH_BUDGET_SECONDS", math.inf)
    asyncio.run(worker.run_once(context))

    assert events.index("advance") == 0
    assert len(events[1:]) == REFRESH_BATCH
    assert len(worker._pending_projection_rows) == len(unrelated) - REFRESH_BATCH


@pytest.mark.parametrize("pooled", [False, True], ids=["single", "pool"])
@pytest.mark.parametrize("change", ["idle-close", "advance-pauses", "activation"])
def test_scheduler_keeps_unrelated_retries_in_the_row_budget(
    scheduler_projection_cycle, monkeypatch, pooled, change
):
    worker, state, context = scheduler_projection_cycle
    store = worker.store
    worker.config = dataclasses.replace(worker.config, independent_activation_enabled=True)
    task_id = state["task_id"]
    if change != "advance-pauses":
        agent = store.create_independent_agent(
            "Budget fixture", system_prompt="Inspect the fixture.", temporary_chat=True,
            trigger_settings={"task_done": change == "activation"},
        )
        task_id = agent["task_id"]
        if change == "idle-close":
            responded = mark_responded(store, agent)
            agent = store.complete_independent_task(
                responded["manifest_path"], outcome="SUCCESS", summary="Finished fixture work."
            )

            def idle(current):
                current["independent"]["close_tab_when_idle"] = True
                current["roles"]["AGENT"]["browser_endpoint_id"] = store.endpoints.resolve()["endpoint_id"]
                return current

            agent = store.update(agent["manifest_path"], idle)
        else:
            done = store.create_task("Completed trigger target", requested_team="completed")
            done = store.update(done["manifest_path"], lambda current: {
                **current, "status": "DONE", "terminal_state": "DONE", "active_role": None,
                "active_hop_id": None, "completed_at": "2099-07-01T00:00:00+00:00",
            })
            worker.registry.update_task(done, now=time.time())
        worker.registry.update_task(agent, now=time.time())

    worker._publish_browser_disconnected()
    unrelated = {f"paused-{index:02}" for index in range(44)}
    for row_id in sorted(unrelated):
        worker.registry.update_task({**state, "task_id": row_id, "team": row_id, "status": "PAUSED"}, now=0.0)
    db = worker.runtime_db
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("retry fixture rollback")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="retry fixture rollback"):
            worker._publish_affected(unrelated)
    assert {row_id for row_id, _ in worker._pending_projection_rows} == unrelated

    events = []
    batches = []
    closed_tabs = []
    original = worker_module.build_task_projection

    def build(raw, **kwargs):
        events.append(("build", raw["task_id"]))
        return original(raw, **kwargs)

    def collect_batch(connection, projections):
        batches.append({projection.task_id for projection in projections})
        return upsert(connection, projections)

    async def advance(path, context, **kwargs):
        saved = store.load(path)
        events.append(("advance", saved["task_id"]))
        if change == "advance-pauses":
            return store.update(path, lambda current: {**current, "status": "PAUSED"})
        return worker.registry.tasks_by_id[saved["task_id"]]

    class IdleActions:
        def __init__(self, context, config):
            pass

        async def preflight_team(self, snapshot):
            return [] if closed_tabs else ["saved-page"]

        async def close_team(self, snapshot, *, preflighted_pages):
            closed_tabs.extend(preflighted_pages)
            return len(preflighted_pages)

    monkeypatch.setattr(worker_module, "CDPATabActions", IdleActions)
    monkeypatch.setattr(worker_module, "build_task_projection", build)
    monkeypatch.setattr(db, "_upsert_unlocked", collect_batch)
    monkeypatch.setattr(worker, "advance", advance)
    monkeypatch.setattr(worker_module, "PROJECTION_REFRESH_BUDGET_SECONDS", math.inf)

    async def run():
        if not pooled:
            return await worker.run_once(context)
        pool = await _pool(store)
        try:
            return await worker.run_once_pool(pool)
        finally:
            await pool.close()

    asyncio.run(run())

    assert events[0][0] == "advance"
    budgeted, immediate = batches
    assert len(budgeted) == REFRESH_BATCH and budgeted <= unrelated
    assert immediate == {task_id}
    assert {row_id for row_id, _ in worker._pending_projection_rows} == unrelated - budgeted
    persisted = store.load(worker.registry.paths_by_id[task_id])
    if change == "idle-close":
        assert closed_tabs == ["saved-page"]
        assert persisted["independent"]["idle_tab_closed_at"]
        assert db.get_task_detail(task_id)["agent"]["idle_tab_closed_at"]
    elif change == "activation":
        assert persisted["independent"]["active_event"]["target_task_id"] == done["task_id"]
        assert db.get_task_detail(task_id)["status"] == "RUNNING"
    else:
        assert persisted["status"] == "PAUSED"


@pytest.mark.parametrize("fault", ["row-build", "row-rollback"])
def test_projection_failure_does_not_cancel_started_advance(
    scheduler_projection_cycle, monkeypatch, capsys, fault
):
    worker, state, context = scheduler_projection_cycle
    task_id = state["task_id"]
    events = []
    publication_failed = asyncio.Event()

    async def advance(path, context, **kwargs):
        events.append("advance-entry")
        assert worker._execution_leases[task_id]["endpoint_id"] == "fixture"
        try:
            await publication_failed.wait()
        except asyncio.CancelledError:
            events.append("advance-cancelled")
            raise
        assert task_id in worker._execution_leases
        assert fault not in capsys.readouterr().err
        events.append("advance-complete")
        return state

    upsert = worker.runtime_db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        events.append(fault)
        publication_failed.set()
        raise sqlite3.OperationalError(fault)

    def reject_build(raw, **kwargs):
        events.append(fault)
        publication_failed.set()
        raise RuntimeError(fault)

    monkeypatch.setattr(worker, "advance", advance)
    if fault == "row-rollback":
        monkeypatch.setattr(worker.runtime_db, "_upsert_unlocked", reject_after_sql)
    else:
        monkeypatch.setattr(worker_module, "build_task_projection", reject_build)

    async def cycle():
        try:
            return await asyncio.wait_for(worker.run_once(context, endpoint_id="fixture"), timeout=5)
        except (RuntimeError, sqlite3.OperationalError) as exc:
            return exc

    result = asyncio.run(cycle())

    assert events == ["advance-entry", fault, "advance-complete"]
    assert task_id not in worker._execution_leases
    assert {row_task_id for row_task_id, _ in worker._pending_projection_rows} == {task_id}
    assert fault in capsys.readouterr().err
    assert result == [state]


def test_lease_snapshot_rollback_does_not_cancel_admitted_advance(
    scheduler_projection_cycle, monkeypatch, capsys
):
    worker, state, _context = scheduler_projection_cycle
    task_id = state["task_id"]
    endpoint_id = worker.store.endpoints.resolve()["endpoint_id"]
    db = worker.runtime_db
    events = []
    snapshot_failed = asyncio.Event()
    fault = "active lease snapshot rejected"

    with db.connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_active_lease BEFORE UPDATE ON runtime_snapshot
            WHEN NEW.name = 'browser' AND EXISTS (
                SELECT 1 FROM json_each(NEW.payload_json, '$.endpoints') AS endpoint
                WHERE json_array_length(endpoint.value, '$.running_executions') > 0
            )
            BEGIN SELECT RAISE(ABORT, 'active lease snapshot rejected'); END
        """)
    put_snapshot = db.put_snapshot

    def trace_snapshot_write(name, payload):
        try:
            return put_snapshot(name, payload)
        except sqlite3.IntegrityError as exc:
            assert name == "browser" and str(exc) == fault
            events.append("fault")
            snapshot_failed.set()
            raise

    async def advance(path, context, **kwargs):
        events.append("advance-entry")
        assert worker._execution_leases[task_id]["endpoint_id"] == endpoint_id
        try:
            await snapshot_failed.wait()
        except asyncio.CancelledError:
            events.append("advance-cancelled")
            raise
        assert task_id in worker._execution_leases
        assert fault not in capsys.readouterr().err
        events.append("advance-complete")
        return state

    monkeypatch.setattr(db, "put_snapshot", trace_snapshot_write)
    monkeypatch.setattr(worker, "advance", advance)

    async def cycle():
        pool = await _pool(worker.store)
        try:
            return await asyncio.wait_for(worker.run_once_pool(pool), timeout=10)
        except sqlite3.IntegrityError as exc:
            return exc
        finally:
            await pool.close()

    result = asyncio.run(cycle())
    assert events == ["advance-entry", "fault", "advance-complete"]
    assert task_id not in worker._execution_leases
    assert fault in capsys.readouterr().err
    assert result == [state]
    assert not any(endpoint["running_executions"] for endpoint in db.get_snapshot("browser")["payload"]["endpoints"])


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


def test_browser_connected_change_forces_full_rebuild(harness):
    harness.publish(_inventory("t1"))
    assert harness.publish(_inventory("t2", connected=False)) == harness.count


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


def test_task_removed_forces_full_rebuild(harness):
    harness.publish(_inventory("t1"))
    extra = harness.store.create_task("late", requested_team="late", task_id="task-proj-late")
    harness.worker.registry.update_task({**extra, "status": "RUNNING"}, now=0.0)
    harness.publish(_inventory("t2"))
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
        worker.registry, tasks, waiting_order, evidence, set(worker.registry.tasks_by_id),
        browser_pages=changed, browser_connected=True, endpoint_connected={"9222": True},
    )
    assert _all_details(paged) == incremental


def test_connectivity_change_still_forces_full_rebuild(paged):
    assert paged.publish(_inventory("t1", pages=paged.pages, connected=False)) == paged.count


def test_waiting_order_change_reprojects_waiting_tasks_only(paged, monkeypatch):
    original = worker_module.build_waiting_order
    monkeypatch.setattr(
        worker_module, "build_waiting_order",
        lambda tasks: {**original(tasks), "extra": {"rank": 1, "fifo": 1}},
    )
    paged.publish(_inventory("t1", pages=paged.pages))
    assert sorted(paged.calls) == sorted(paged.waiting)


def test_allowed_roots_change_forces_full_rebuild(paged, tmp_path):
    paged.worker.config = dataclasses.replace(
        paged.worker.config, repository_allowed_roots=(tmp_path,)
    )
    assert paged.publish(_inventory("t1", pages=paged.pages)) == paged.count


def test_publish_affected_leaves_unchanged_waiting_rows_alone(paged):
    paged.worker._publish_affected({"task-proj-a"})
    assert paged.calls == ["task-proj-a"]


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


def test_pool_wait_reprojects_dependency_status_in_stopped_child_context(harness):
    parent_id = "task-proj-a"
    child_id = "task-proj-0"
    _replace(harness, child_id, status="STOPPED", depends_on_task_ids=[parent_id])
    worker = harness.worker
    db = worker.runtime_db
    harness.publish(_inventory("t0"))
    parent = worker.registry.tasks_by_id[parent_id]
    assert parent["status"] == "INBOX"
    diagnostics = db.get_task_detail(child_id)["dependency_diagnostics"]

    def projected_dependency_status():
        context = db.get_task_private(child_id)["materials"]["runtime-task-context"]
        return json.loads(context["content"])["dependencies"]

    assert projected_dependency_status() == [{"task_id": parent_id, "status": "INBOX"}]
    for waiting, status in ((True, "WAITING"), (False, "INBOX")):
        affected: set[str] = set()
        parent = worker._set_pool_wait(parent, waiting=waiting, affected=affected)
        worker._publish_affected(affected)
        assert db.get_task_detail(child_id)["dependency_diagnostics"] == diagnostics
        assert projected_dependency_status() == [{"task_id": parent_id, "status": status}]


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


def test_failed_affected_upsert_retries_the_queue_peers(harness, monkeypatch):
    _make_inbox(harness, *QUEUE_IDS)
    inventory = _inventory("t0")
    harness.publish(inventory)
    before = {task_id: _queue_position(harness, task_id) for task_id in QUEUE_IDS}
    assert sorted(before.values()) == [1, 2, 3, 4]
    leader = min(before, key=before.get)
    _replace(harness, leader, status="RUNNING", updated_at="2099-01-01T00:00:00+00:00")
    worker = harness.worker
    db = worker.runtime_db
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("queue upsert rejected")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="queue upsert rejected"):
            worker._publish_affected({leader})

    assert {task_id: _queue_position(harness, task_id) for task_id in QUEUE_IDS} == before
    harness.calls.clear()
    worker._publish_affected({leader})
    assert sorted(harness.calls) == sorted(QUEUE_IDS)
    assert sorted(_queue_position(harness, task_id) for task_id in before if task_id != leader) == [1, 2, 3]
    assert harness.publish(inventory) == 0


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
    refreshed: list[str] = []
    for i in range(60):
        harness.calls.clear()
        harness.publish(_inventory(f"t{i + 1}"))
        if not harness.calls:
            break
        refreshed.extend(harness.calls)
        assert len(harness.calls) >= 1
    assert sorted(set(refreshed)) == sorted(harness.worker.registry.tasks_by_id)


def test_rejected_rolling_refresh_keeps_retry_work_inside_the_budget(harness, monkeypatch):
    worker = harness.worker
    harness.publish(_inventory("initial"))
    harness.clock["now"] += worker_module.PROJECTION_FULL_REFRESH_SECONDS + 1
    aged = dict(worker._projection_projected_at)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS * 10)
    upsert = worker.runtime_db._upsert_unlocked

    def reject_after_sql(connection, projections):
        upsert(connection, projections)
        raise sqlite3.OperationalError("rolling refresh rejected")

    monkeypatch.setattr(worker.runtime_db, "_upsert_unlocked", reject_after_sql)
    attempts = []
    for cycle in range(6):
        harness.calls.clear()
        with pytest.raises(sqlite3.OperationalError, match="rolling refresh rejected"):
            harness.publish(_inventory(f"refresh-{cycle}"))
        attempts.append(len(harness.calls))
    assert attempts == [1] * 6
    assert not worker._pending_projection_rows
    assert worker._projection_projected_at == aged


@pytest.mark.parametrize("path", ["equal", "disconnected", "affected"])
def test_removed_failed_row_does_not_wake_idle_publishers(harness, monkeypatch, path):
    worker = harness.worker
    db = worker.runtime_db
    victim = "task-proj-0"
    harness.publish(_inventory("initial"))
    _replace(harness, victim, updated_at="2099-01-01T00:00:00+00:00")
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("row rejected")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="row rejected"):
            harness.publish(_inventory("before-removal"))
    assert {task_id for task_id, _marker in worker._pending_projection_rows} == {victim}

    visible = [state for state in harness.states if state["task_id"] != victim]
    monkeypatch.setattr(harness.store, "discover_with_errors", lambda: (visible, []))
    db.enqueue_command(command_id="reload-without-victim", idempotency_key="reload-without-victim",
                       kind="reload_catalog", task_id=None, expected_task_version=None, payload={})
    assert worker.dispatch_command_once()["status"] == "applied"
    assert victim not in worker.registry.tasks_by_id and db.get_task_detail(victim) is None
    inventory = _inventory("warm")
    if path == "disconnected":
        worker._publish_browser_disconnected()
    else:
        harness.publish(inventory)
    calls = []
    scan = worker._projection_inputs
    snapshot = db.put_snapshot

    def count_scan():
        calls.append("scan")
        return scan()

    def count_snapshot(*args, **kwargs):
        calls.append("snapshot")
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(worker, "_projection_inputs", count_scan)
    monkeypatch.setattr(db, "put_snapshot", count_snapshot)
    harness.calls.clear()
    for _ in range(6):
        if path == "equal":
            harness.publish(inventory)
        elif path == "disconnected":
            worker._publish_browser_disconnected()
        else:
            worker._publish_affected(set())
    assert calls == []
    assert harness.calls == []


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


# --- cp22g: maintenance evidence, endpoints and new tasks re-project narrowly --

def _equals_fresh_full_build(harness):
    """Stored projections of ALL tasks equal a fresh full build with current inputs."""
    incremental = _all_details(harness)
    worker = harness.worker
    tasks, waiting_order, evidence = worker._projection_inputs()
    browser = worker._browser_projection
    worker._upsert_task_projections(
        worker.registry, tasks, waiting_order, evidence, set(worker.registry.tasks_by_id),
        browser_pages=browser["pages"], browser_connected=browser["connected"],
        endpoint_connected=browser["endpoint_connected"],
    )
    assert _all_details(harness) == incremental
    return incremental


def _find_key(node, key):
    if isinstance(node, dict):
        if key in node:
            return node[key]
        children = node.values()
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_key(child, key)
        if found is not None:
            return found
    return None


def _calm(harness, *task_ids):
    """RUNNING tasks are in no queue and are not WAITING."""
    for task_id in task_ids or harness.worker.registry.tasks_by_id:
        _replace(harness, task_id, status="RUNNING", updated_at=f"2090-01-01T00:00:00+00:00-{task_id}")


def _add_task(harness, task_id, **fields):
    team = fields.pop("team", task_id)
    created = harness.store.create_task("late", requested_team=team, task_id=task_id)
    state = {**created, "status": "RUNNING", "team": team,
             "updated_at": "2095-01-01T00:00:00+00:00", **fields}
    return harness.worker.registry.update_task(state, now=0.0)


STOPPED_IDS = ("task-proj-0", "task-proj-1", "task-proj-2")


def _binding(task_id, role="WRITER"):
    return {"binding_id": f"b-{task_id}", "task_id": task_id, "role_key": role, "binding_status": "open"}


@pytest.fixture
def stopped(harness, monkeypatch):
    """Three STOPPED tasks with writer-stop evidence; task-proj-a is RUNNING."""
    _calm(harness, "task-proj-a")
    for task_id in STOPPED_IDS:
        _replace(
            harness, task_id, status="STOPPED", cleanup={"phase": "writer_stop_pending"},
            updated_at=f"2090-01-01T00:00:00+00:00-{task_id}",
        )
    harness.evidence = {
        "bindings": [_binding(task_id) for task_id in STOPPED_IDS],
        "leases": {}, "page_claims": {}, "quarantine": {},
        "attempts_by_binding": {}, "commands_by_id": {},
    }
    monkeypatch.setattr(harness.worker, "_writer_maintenance_evidence", lambda tasks: harness.evidence)
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    return harness


def test_maintenance_evidence_change_reprojects_only_the_task_whose_result_changed(stopped):
    bindings = [_binding("task-proj-0", "REVIEW"), *map(_binding, STOPPED_IDS[1:])]
    stopped.evidence = {**stopped.evidence, "bindings": bindings}
    stopped.publish(_inventory("t1"))
    assert stopped.calls == ["task-proj-0"]
    detail = _equals_fresh_full_build(stopped)
    assert _find_key(detail["task-proj-0"], "writer_maintenance")["bindings"][0]["role"] == "REVIEW"


def test_maintenance_evidence_change_outside_every_stopped_result_reprojects_nothing(stopped):
    # A lease and a binding of the RUNNING task, plus a lease no STOPPED binding reads.
    stopped.evidence = {
        **stopped.evidence,
        "bindings": [*stopped.evidence["bindings"], _binding("task-proj-a")],
        "leases": {"key-a": {"owner_binding_id": "b-task-proj-a"}},
    }
    assert stopped.publish(_inventory("t1")) == 0
    _equals_fresh_full_build(stopped)


def test_maintenance_evidence_becoming_unavailable_reprojects_only_tasks_whose_result_changed(stopped):
    stopped.evidence = None
    stopped.publish(_inventory("t1"))
    # With no evidence a writer_stop_pending task still reports "pending", but with no bindings.
    assert sorted(stopped.calls) == sorted(STOPPED_IDS)
    _equals_fresh_full_build(stopped)


@pytest.fixture
def endpointed(harness):
    """Tasks reading endpoint 9222 (a), 9333 by role (0), 9333 by task fallback (1), none (2)."""
    _calm(harness)
    _replace(harness, "task-proj-a", roles={"WRITER": {"browser_endpoint_id": "9222", "page_id": "page-1"}})
    _replace(harness, "task-proj-0", roles={"WRITER": {"browser_endpoint_id": "9333"}})
    _replace(harness, "task-proj-1", browser_endpoint_id="9333", roles={"WRITER": {"status": "idle"}})
    _replace(harness, "task-proj-2", roles={"WRITER": {"status": "idle"}})
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    return harness


def test_endpoint_gaining_one_endpoint_reprojects_only_tasks_looking_it_up(endpointed):
    endpointed.publish(_inventory("t1", endpoint_connected={"9222": True, "9333": True}))
    assert sorted(endpointed.calls) == ["task-proj-0", "task-proj-1"]
    detail = _equals_fresh_full_build(endpointed)
    assert _find_key(detail["task-proj-0"], "online") is False


def test_endpoint_flip_reprojects_only_that_endpoints_tasks(endpointed):
    endpointed.publish(_inventory("t1", endpoint_connected={"9222": False}))
    assert endpointed.calls == ["task-proj-a"]
    _equals_fresh_full_build(endpointed)


def test_endpoint_connected_none_to_mapping_and_back_forces_full_rebuild(harness):
    _calm(harness)
    harness.publish({**_inventory("t0"), "endpoint_connected": None})
    assert harness.publish(_inventory("t1")) == harness.count
    assert harness.publish({**_inventory("t2"), "endpoint_connected": None}) == harness.count
    _equals_fresh_full_build(harness)


@pytest.fixture
def calm(harness):
    _calm(harness)
    harness.publish(_inventory("t0"))
    harness.calls.clear()
    return harness


def test_added_task_reprojects_only_itself_and_its_readers(calm):
    _add_task(calm, "task-new", depends_on_task_ids=["task-proj-0"])
    calm.publish(_inventory("t1"))
    assert calm.calls == ["task-new"]
    _equals_fresh_full_build(calm)


def test_added_task_reprojects_a_task_already_depending_on_its_id(calm):
    _replace(calm, "task-proj-1", depends_on_task_ids=["task-new"])
    calm.publish(_inventory("t1"))
    calm.calls.clear()
    _add_task(calm, "task-new")
    calm.publish(_inventory("t2"))
    assert sorted(calm.calls) == ["task-new", "task-proj-1"]
    detail = _equals_fresh_full_build(calm)
    assert _find_key(detail["task-proj-1"], "dependency_diagnostics")["missing"] == []


def test_added_replacement_task_reprojects_the_replaced_task(calm):
    _add_task(calm, "task-new", replaces_task_id="task-proj-2")
    calm.publish(_inventory("t1"))
    assert sorted(calm.calls) == ["task-new", "task-proj-2"]
    detail = _equals_fresh_full_build(calm)
    assert _find_key(detail["task-proj-2"], "replacement_task_id") == "task-new"
    assert _find_key(detail["task-proj-2"], "immutable_history") is True


def test_added_task_in_an_existing_team_reprojects_the_team(calm):
    team = calm.worker.registry.tasks_by_id["task-proj-0"]["team"]
    _add_task(calm, "task-new", team=team)
    calm.publish(_inventory("t1"))
    assert sorted(calm.calls) == ["task-new", "task-proj-0"]
    _equals_fresh_full_build(calm)


def test_added_task_named_in_a_waiting_reason_reprojects_that_task(calm):
    _replace(calm, "task-proj-2", waiting_reason="waiting for task-new to start")
    calm.publish(_inventory("t1"))
    calm.calls.clear()
    _add_task(calm, "task-new", team="renamed-team")
    calm.publish(_inventory("t2"))
    assert sorted(calm.calls) == ["task-new", "task-proj-2"]
    _equals_fresh_full_build(calm)


def test_added_task_reprojects_the_queue_it_joins(calm):
    _replace(calm, "task-proj-0", status="INBOX", updated_at="2091-01-01T00:00:00+00:00")
    calm.publish(_inventory("t1"))
    calm.calls.clear()
    _add_task(calm, "task-new", status="INBOX")
    calm.publish(_inventory("t2"))
    assert sorted(calm.calls) == ["task-new", "task-proj-0"]
    _equals_fresh_full_build(calm)


# --- N1/N2/N3/N4 findings of the cp22f review --------------------------------

def test_dependency_completing_without_an_affected_publish_reprojects_waiting_dependent(harness):
    _replace(harness, "task-proj-0", status="RUNNING", updated_at="2090-01-01T00:00:00+00:00")
    _replace(harness, "task-proj-1", status="WAITING", depends_on_task_ids=["task-proj-0"],
             updated_at="2090-01-01T00:00:00+00:00")
    harness.publish(_inventory("t0"))
    stale = _find_key(harness.worker.runtime_db.get_task_detail("task-proj-1"), "dependency_diagnostics")
    assert stale["ready"] is False
    _replace(harness, "task-proj-0", status="DONE", updated_at="2091-01-01T00:00:00+00:00")
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    assert "task-proj-1" in harness.calls
    detail = _equals_fresh_full_build(harness)
    assert _find_key(detail["task-proj-1"], "dependency_diagnostics")["ready"] is True


def test_replacer_arriving_through_a_changed_task_reprojects_the_replaced_task(calm):
    _replace(calm, "task-proj-0", replaces_task_id="task-proj-2", updated_at="2096-01-01T00:00:00+00:00")
    calm.publish(_inventory("t1"))
    assert sorted(calm.calls) == ["task-proj-0", "task-proj-2"]
    _equals_fresh_full_build(calm)


def test_must_do_builds_over_budget_still_leave_one_stale_build(harness, monkeypatch):
    _go_stale(harness, 8)
    _slow_builds(harness, monkeypatch, worker_module.PROJECTION_REFRESH_BUDGET_SECONDS * 10)
    _replace(harness, "task-proj-a", updated_at="2099-01-01T00:00:00+00:00")  # must-do work
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    # The changed task alone exceeds the budget; the stale pass still builds one task.
    assert len(harness.calls) == 2
    assert harness.calls[0] == "task-proj-a"


def test_waiting_task_referencing_a_changed_page_does_not_reproject_other_waiting_tasks(harness):
    _replace(harness, "task-proj-1", status="WAITING", updated_at="2098-01-01T00:00:00+00:00",
             roles={"WRITER": {"page_id": "page-3", "browser_endpoint_id": "9222"}})
    _replace(harness, "task-proj-2", status="WAITING", updated_at="2098-01-01T00:00:00+00:00")
    harness.publish(_inventory("t0", pages=[_page("page-3")]))
    harness.calls.clear()
    harness.publish(_inventory("t1", pages=[_page("page-3", "https://chatgpt.com/c/moved")]))
    assert harness.calls == ["task-proj-1"]


def test_affected_publish_queue_change_is_not_rebuilt_by_the_next_idle_inventory(harness):
    _make_inbox(harness, *QUEUE_IDS)
    harness.publish(_inventory("t0"))
    positions = {t: _queue_position(harness, t) for t in QUEUE_IDS}
    leader = min(positions, key=positions.get)
    # In-place edit: same dict and updated_at, so only the queue order differs.
    harness.worker.registry.tasks_by_id[leader]["status"] = "RUNNING"
    harness.worker._publish_affected({leader})
    assert sorted(_queue_position(harness, t) for t in QUEUE_IDS if t != leader) == [1, 2, 3]
    harness.calls.clear()
    assert harness.publish(_inventory("t1")) == 0


def test_added_independent_generation_reprojects_its_agent_siblings(calm):
    meta = {"agent_key": "agent-x", "agent_generation": 1}
    _replace(calm, "task-proj-0", independent=dict(meta), updated_at="2096-01-01T00:00:00+00:00")
    calm.publish(_inventory("t1"))
    calm.calls.clear()
    _add_task(calm, "task-new", independent={**meta, "agent_generation": 2})
    calm.publish(_inventory("t2"))
    assert sorted(calm.calls) == ["task-new", "task-proj-0"]
    detail = _equals_fresh_full_build(calm)
    assert len(_find_key(detail["task-proj-0"], "independent_history")) == 2


# --- cp22i: endpoint returns rebuild every looked-up task, maintenance cache is typed ----

def test_independent_task_moving_agent_reprojects_its_old_agent_siblings(harness):
    for task_id, generation in (("task-proj-0", 1), ("task-proj-1", 2)):
        _replace(harness, task_id, status="RUNNING",
                 independent={"agent_key": "ag1", "agent_generation": generation},
                 updated_at="2090-01-01T00:00:00+00:00")
    harness.publish(_inventory("t0"))
    _replace(harness, "task-proj-0", independent={"agent_key": "ag2", "agent_generation": 1},
             updated_at="2091-01-01T00:00:00+00:00")
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    # The old ag1 sibling reads the mover only through the previous task dict.
    assert "task-proj-1" in harness.calls
    _equals_fresh_full_build(harness)


def test_replacer_retargeting_reprojects_the_previous_replaced_task(harness):
    _replace(harness, "task-proj-0", replaces_task_id="task-proj-2", updated_at="2090-01-01T00:00:00+00:00")
    harness.publish(_inventory("t0"))
    _replace(harness, "task-proj-0", replaces_task_id="task-proj-a", updated_at="2091-01-01T00:00:00+00:00")
    harness.calls.clear()
    harness.publish(_inventory("t1"))
    assert "task-proj-2" in harness.calls
    detail = _equals_fresh_full_build(harness)
    assert _find_key(detail["task-proj-2"], "replacement_task_id") is None
    assert _find_key(detail["task-proj-a"], "replacement_task_id") == "task-proj-0"


TERMINAL_COUNT = 40
BACK = {"9222": True, "9333": True}


@pytest.fixture
def returning(harness):
    """One RUNNING task and 40 DONE/STOPPED tasks look up endpoint 9333, which is absent."""
    _calm(harness)
    _replace(harness, "task-proj-a", roles={"WRITER": {"browser_endpoint_id": "9333"}})
    harness.terminal_ids = []
    for i in range(TERMINAL_COUNT):
        task_id = f"task-done-{i:02d}"
        status = "DONE" if i % 2 else "STOPPED"
        _add_task(harness, task_id, status=status, roles={"WRITER": {"browser_endpoint_id": "9333"}})
        harness.terminal_ids.append(task_id)
    harness.count = len(harness.worker.registry.tasks_by_id)
    harness.publish(_inventory("t0", endpoint_connected={"9222": True}))
    harness.calls.clear()
    return harness


def test_returning_endpoint_rebuilds_every_task_that_looks_it_up_in_the_same_publish(returning):
    returning.publish(_inventory("t1", endpoint_connected=BACK))
    assert sorted(returning.calls) == sorted(["task-proj-a", *returning.terminal_ids])
    assert len(returning.calls) == len(set(returning.calls))
    returning.calls.clear()
    assert returning.publish(_inventory("t-idle", endpoint_connected=BACK)) == 0
    _equals_fresh_full_build(returning)


def test_returning_endpoint_rebuilds_every_non_terminal_task_immediately(harness):
    _calm(harness)
    statuses = {"task-proj-a": "RUNNING", "task-proj-0": "PAUSED", "task-proj-1": "BLOCKED", "task-proj-2": "RUNNING"}
    for task_id, status in statuses.items():
        _replace(harness, task_id, status=status, roles={"WRITER": {"browser_endpoint_id": "9333"}},
                 updated_at=f"2092-01-01T00:00:00+00:00-{task_id}")
    harness.publish(_inventory("t0", endpoint_connected={"9222": True}))
    harness.calls.clear()
    harness.publish(_inventory("t1", endpoint_connected=BACK))
    assert sorted(harness.calls) == sorted(statuses)
    _equals_fresh_full_build(harness)


def test_terminal_task_that_also_references_a_changed_page_is_built_immediately(returning):
    victim = returning.terminal_ids[0]
    _replace(returning, victim,
             roles={"WRITER": {"browser_endpoint_id": "9333", "page_id": "page-9"}},
             updated_at="2093-01-01T00:00:00+00:00")
    returning.publish(_inventory("t1", pages=[_page("page-9", endpoint="9333")], endpoint_connected=BACK))
    returning.calls.clear()
    returning.publish(_inventory("t2", pages=[_page("page-9", "https://chatgpt.com/c/moved", endpoint="9333")],
                                 endpoint_connected=BACK))
    assert victim in returning.calls


def test_terminal_task_that_changed_itself_is_built_immediately_when_the_endpoint_returns(returning):
    victim = returning.terminal_ids[-1]
    _replace(returning, victim, updated_at="2094-01-01T00:00:00+00:00")
    returning.publish(_inventory("t1", endpoint_connected=BACK))
    assert victim in returning.calls


@pytest.fixture
def maintenance_spy(stopped, monkeypatch):
    spy = []
    inner = worker_module.writer_maintenance_projections

    def counting(tasks, evidence):
        spy.append(1)
        return inner(tasks, evidence)

    monkeypatch.setattr(worker_module, "writer_maintenance_projections", counting)
    stopped.spy = spy
    return stopped


def test_idle_publish_with_equal_evidence_does_not_recompute_maintenance(maintenance_spy):
    # A fresh evidence object with the same canonical serialization, as the owner returns on every publish.
    maintenance_spy.evidence = copy.deepcopy(maintenance_spy.evidence)
    maintenance_spy.publish(_inventory("t1"))
    maintenance_spy.publish(_inventory("t2"))
    assert maintenance_spy.spy == []
    assert maintenance_spy.calls == []


def test_changed_evidence_recomputes_maintenance(maintenance_spy):
    maintenance_spy.evidence = {**maintenance_spy.evidence,
                                "bindings": [_binding("task-proj-0", "REVIEW"), *map(_binding, STOPPED_IDS[1:])]}
    maintenance_spy.publish(_inventory("t1"))
    assert maintenance_spy.spy == [1]
    assert maintenance_spy.calls == ["task-proj-0"]


def test_stopped_identity_or_membership_change_recomputes_maintenance(maintenance_spy):
    _replace(maintenance_spy, "task-proj-1", updated_at="2099-01-01T00:00:00+00:00")
    maintenance_spy.publish(_inventory("t1"))
    assert len(maintenance_spy.spy) == 1
    _replace(maintenance_spy, "task-proj-1", status="RUNNING", updated_at="2099-02-01T00:00:00+00:00")
    maintenance_spy.publish(_inventory("t2"))
    assert len(maintenance_spy.spy) == 2
    maintenance_spy.publish(_inventory("t3"))
    assert len(maintenance_spy.spy) == 2
    _equals_fresh_full_build(maintenance_spy)


def test_maintenance_failure_keeps_the_snapshot_logs_and_rebuilds_stopped_tasks(maintenance_spy, monkeypatch, capsys):
    def boom(tasks, evidence):
        raise RuntimeError("maintenance exploded")

    working = worker_module.writer_maintenance_projections
    monkeypatch.setattr(worker_module, "writer_maintenance_projections", boom)
    maintenance_spy.evidence = {**maintenance_spy.evidence, "leases": {"k": {"owner_binding_id": "b-task-proj-0"}}}
    maintenance_spy.publish(_inventory("t1"))
    assert "maintenance exploded" in capsys.readouterr().err
    assert maintenance_spy.worker.runtime_db.get_snapshot("browser")["payload"]["observed_at"] == "t1"
    assert sorted(maintenance_spy.calls) == sorted(STOPPED_IDS)
    monkeypatch.setattr(worker_module, "writer_maintenance_projections", working)
    maintenance_spy.publish(_inventory("t2"))
    _equals_fresh_full_build(maintenance_spy)


def test_old_command_publication_cannot_leave_a_terminal_row_without_the_returned_endpoint(returning):
    """An affected publication that wrote with the old browser snapshot, finishing
    around an endpoint's return, must not lose that endpoint's refresh."""
    worker, victim = returning.worker, returning.terminal_ids[-1]
    state = dict(worker.registry.tasks_by_id[victim])
    state["updated_at"] = "2096-01-01T00:00:00+00:00"
    written, release = threading.Event(), threading.Event()
    publisher = threading.current_thread()
    inner = worker.runtime_db.upsert_task_projections

    def blocking(projections):
        result = inner(projections)
        if threading.current_thread() is not publisher:
            written.set()
            assert release.wait(timeout=10)
        return result

    worker.runtime_db.upsert_task_projections = blocking
    command = threading.Thread(target=worker._publish_command_state, args=(state,))
    command.start()
    try:
        assert written.wait(timeout=10)
        returning.publish(_inventory("t1", endpoint_connected={"9222": True}))
        returning.publish(_inventory("t2", endpoint_connected=BACK))
    finally:
        release.set()
        command.join(timeout=10)
    returning.publish(_inventory("t3", endpoint_connected=BACK))
    detail = _equals_fresh_full_build(returning)
    assert detail[victim] == _fresh_detail(returning, victim)


def test_command_started_after_new_browser_snapshot_commit_cannot_overwrite_new_row(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    task_id = "task-proj-a"
    _reference(harness, task_id, "page-9", endpoint="9333")
    harness.publish(_inventory("t0"))
    assert db.get_task_detail(task_id)["roles"][0]["online"] is None
    inventory = _inventory(
        "t1", pages=[*_pages(), _page("page-9", endpoint="9333", online=True)], endpoint_connected=BACK
    )
    state = {**worker.registry.tasks_by_id[task_id], "updated_at": "2099-01-01T00:00:00+00:00"}
    publisher = threading.current_thread()
    command_built, release_command = threading.Event(), threading.Event()
    put_snapshot = db.put_snapshot
    upsert = db.upsert_task_projections
    command = None

    def start_command_after_commit(name, payload):
        nonlocal command
        version = put_snapshot(name, payload)
        if name == "browser":
            assert db.get_snapshot("browser")["payload"] == inventory
            command = executor.submit(worker._publish_command_state, state)
            assert command_built.wait(timeout=10)
        return version

    def hold_command_upsert(projections):
        if threading.current_thread() is not publisher:
            command_built.set()
            assert release_command.wait(timeout=10)
        return upsert(projections)

    with ThreadPoolExecutor(max_workers=1) as executor, monkeypatch.context() as patch:
        patch.setattr(db, "put_snapshot", start_command_after_commit)
        patch.setattr(db, "upsert_task_projections", hold_command_upsert)
        try:
            harness.publish(inventory)
            assert db.get_task_detail(task_id)["roles"][0]["online"] is True
        finally:
            release_command.set()
        assert command is not None
        command.result(timeout=10)

    persisted = db.get_task_detail(task_id)["roles"][0]["online"]
    expected = _fresh_detail(harness, task_id)["roles"][0]["online"]
    assert expected is True
    assert persisted == expected


def test_failed_reconnect_does_not_leave_disconnected_publisher_memoizing_connected_db(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    worker._publish_browser_disconnected()
    assert db.get_snapshot("browser")["payload"]["connected"] is False

    def fail_build(raw, **kwargs):
        raise RuntimeError("reconnect build rejected")

    with monkeypatch.context() as rejected:
        rejected.setattr(worker_module, "build_task_projection", fail_build)
        with pytest.raises(RuntimeError, match="reconnect build rejected"):
            harness.publish(_inventory("reconnect"))

    assert db.get_snapshot("browser")["payload"]["connected"] is True
    worker._publish_browser_disconnected()
    assert db.get_snapshot("browser")["payload"]["connected"] is False


def test_exact_browser_snapshot_retry_commits_before_task_rows(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    _add_task(harness, "unreferenced")
    linked = [state["task_id"] for state in harness.states]
    for task_id in linked:
        _reference(harness, task_id, "page-1")
    initial = _inventory("A", pages=[], connected=False, endpoint_connected={"9222": False})
    reconnected = _inventory("B", pages=[_page("page-1", online=True)])
    assert harness.publish(initial) == 5
    with db.connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_browser BEFORE UPDATE ON runtime_snapshot
            WHEN NEW.name = 'browser'
            BEGIN SELECT RAISE(ABORT, 'browser snapshot rejected'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="browser snapshot rejected"):
        harness.publish(reconnected)
    assert db.get_snapshot("browser")["payload"] == initial
    assert all(db.get_task_detail(task_id)["roles"][0]["online"] is not True for task_id in linked)
    with db.connection() as connection:
        connection.execute("DROP TRIGGER reject_browser")

    snapshots_at_row_write = []
    upsert = db.upsert_task_projections

    def observe_row_write(projections):
        snapshot = db.get_snapshot("browser")
        snapshots_at_row_write.append((snapshot["version"], snapshot["payload"]))
        return upsert(projections)

    monkeypatch.setattr(db, "upsert_task_projections", observe_row_write)
    harness.publish(reconnected)

    assert snapshots_at_row_write == [(2, reconnected)]
    assert all(db.get_task_detail(task_id)["roles"][0]["online"] is True for task_id in linked)


def test_catalog_row_build_does_not_block_inventory_or_event_loop(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    harness.publish(_inventory("t0"))
    harness.store.update(harness.states[0]["manifest_path"], lambda current: {
        **current, "pause_reason": "External catalog edit",
    })
    worker._browser_cycle_active = True
    db.enqueue_command(
        command_id="catalog-reload", idempotency_key="catalog-reload", kind="reload_catalog",
        task_id=None, expected_task_version=None, payload={},
    )
    publisher = threading.current_thread()
    catalog_building = threading.Event()
    release = threading.Event()
    hold_expired = threading.Event()
    ordering = []
    build = worker_module.build_task_projection
    put_snapshot = db.put_snapshot

    def hold_first_catalog_build(raw, **kwargs):
        if threading.current_thread() is not publisher and not catalog_building.is_set():
            catalog_building.set()
            if not release.wait(timeout=5):
                hold_expired.set()
        return build(raw, **kwargs)

    def observe_snapshot(name, payload):
        if name == "browser":
            ordering.append(("inventory", release.is_set(), hold_expired.is_set()))
        return put_snapshot(name, payload)

    async def exercise_catalog_overlap():
        loop = asyncio.get_running_loop()
        # The harness freezes time.monotonic for rolling-refresh tests.
        monkeypatch.setattr(loop, "time", time.perf_counter)
        command = asyncio.create_task(asyncio.to_thread(worker.dispatch_command_once))
        try:
            assert await asyncio.to_thread(catalog_building.wait, 10)
            callback = asyncio.Event()

            def tick():
                ordering.append(("loop callback", release.is_set(), hold_expired.is_set()))
                callback.set()

            loop.call_later(0.05, tick)
            harness.publish(_inventory("t1"))
            await asyncio.wait_for(callback.wait(), timeout=5)
        finally:
            release.set()
            result = await asyncio.wait_for(command, timeout=10)
        assert result["status"] == "applied"

    monkeypatch.setattr(worker_module, "build_task_projection", hold_first_catalog_build)
    monkeypatch.setattr(db, "put_snapshot", observe_snapshot)
    asyncio.run(exercise_catalog_overlap())
    assert ordering == [("inventory", False, False), ("loop callback", False, False)]


def test_catalog_reload_does_not_build_an_unchanged_pending_row(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    harness.publish(_inventory("warm"))
    victim = harness.states[-1]["task_id"]

    def reject_after_sql(connection, projections):
        upsert(connection, projections)
        raise sqlite3.OperationalError("catalog fixture rollback")

    upsert = db._upsert_unlocked
    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="catalog fixture rollback"):
            worker._publish_affected({victim})
    assert {task_id for task_id, _ in worker._pending_projection_rows} == {victim}

    changed = harness.states[0]
    harness.store.update(changed["manifest_path"], lambda current: {
        **current, "pause_reason": "External catalog edit",
    })
    db.enqueue_command(command_id="catalog-delta", idempotency_key="catalog-delta",
                       kind="reload_catalog", task_id=None, expected_task_version=None, payload={})
    harness.calls.clear()
    assert worker.dispatch_command_once()["status"] == "applied"
    assert harness.calls == [changed["task_id"]]
    assert db.get_task_detail(victim) is not None
    assert {task_id for task_id, _ in worker._pending_projection_rows} == {victim}


def _reload_catalog(worker, command_id):
    worker.runtime_db.enqueue_command(
        command_id=command_id, idempotency_key=command_id, kind="reload_catalog",
        task_id=None, expected_task_version=None, payload={},
    )
    return worker.dispatch_command_once()["status"]


def _remove_catalog_manifest(store, task):
    path = Path(task["manifest_path"])
    catalog = store._load_catalog_unlocked(reconcile=False)
    del catalog["entries"][store._catalog_key(path)]
    path.unlink()
    store._write_catalog_unlocked(catalog)


def _fail_after_catalog_rows(worker, monkeypatch):
    db = worker.runtime_db
    upsert = db._upsert_unlocked

    def reject(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("catalog rows rolled back")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_upsert_unlocked", reject)
        assert _reload_catalog(worker, "rejected-catalog") == "failed"


def _overtake_inventory_batch(worker, monkeypatch, check_held, apply_newer_catalog):
    db = worker.runtime_db
    entered = threading.Event()
    release = threading.Event()
    upsert = db.upsert_task_projections
    catalog_thread = threading.current_thread()

    def hold_batch(projections):
        if threading.current_thread() is not catalog_thread:
            check_held(projections)
            entered.set()
            assert release.wait(timeout=10)
        return upsert(projections)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(db, "upsert_task_projections", hold_batch)
        older = pool.submit(worker._publish_browser_projection_rows, worker._browser_projection, budgeted=True)
        try:
            assert entered.wait(timeout=10)
            apply_newer_catalog()
        finally:
            release.set()
            older.result(timeout=10)


@pytest.mark.parametrize("repair", ["inventory", "command"])
def test_repaired_catalog_row_rejects_an_older_immediate_batch(harness, monkeypatch, repair):
    worker, store = harness.worker, harness.store
    db = worker.runtime_db
    task = harness.states[0]
    task_id = task["task_id"]
    worker._publish_browser_projection(_inventory("warm"), defer_rows=True)
    entered, release = threading.Event(), threading.Event()
    upsert = db.upsert_task_projections
    held_batches = []
    repair_thread = threading.current_thread()

    def hold_old_batch(batch):
        if threading.current_thread() is not repair_thread:
            assert next(row.status for row in batch if row.task_id == task_id) == "INBOX"
            held_batches.append(batch)
            entered.set()
            assert release.wait(timeout=10)
        return upsert(batch)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(db, "upsert_task_projections", hold_old_batch)
        older = pool.submit(worker._publish_affected, {task_id})
        try:
            assert entered.wait(timeout=10)
            paused = store.update(task["manifest_path"], lambda state: {**state, "status": "PAUSED"})
            _fail_after_catalog_rows(worker, monkeypatch)
            assert db.get_task_detail(task_id)["status"] == "INBOX"
            assert task_id in {row_id for row_id, _ in worker._live_pending_projection_rows()}

            if repair == "inventory":
                worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
            else:
                worker._publish_command_state(paused)
            assert db.get_task_detail(task_id)["status"] == "PAUSED"
            assert not worker._live_pending_projection_rows()
            assert _reload_catalog(worker, "repair-confirmed") == "applied"
            assert db.get_task_detail(task_id)["status"] == "PAUSED"
        finally:
            release.set()
            older.result(timeout=10)

    assert task_id in held_batches[0].skipped_ids
    assert db.get_task_detail(task_id)["status"] == "PAUSED"
    assert _reload_catalog(worker, "after-older-write") == "applied"
    assert db.get_task_detail(task_id)["status"] == "PAUSED"


@pytest.mark.parametrize("deleted", [False, True])
def test_late_inventory_cannot_undo_an_applied_catalog(harness, monkeypatch, deleted):
    worker, store = harness.worker, harness.store
    db = worker.runtime_db
    for peer in harness.states[1:]:
        store.update(peer["manifest_path"], lambda state: {**state, "status": "PAUSED"})
    assert _reload_catalog(worker, "seed-catalog") == "applied"
    harness.publish(_inventory("warm"))
    task = harness.states[0]
    task_id = task["task_id"]
    store.update(task["manifest_path"], lambda state: {**state, "status": "PAUSED"})
    _fail_after_catalog_rows(worker, monkeypatch)
    assert db.get_task_detail(task_id)["status"] == "INBOX"

    def check_held(projections):
        assert {row.status for row in projections if row.task_id == task_id} == {"PAUSED"}

    def check_db():
        detail = db.get_task_detail(task_id)
        assert (detail and detail["status"]) == (None if deleted else "INBOX")

    def apply_newer_catalog():
        if deleted:
            _remove_catalog_manifest(store, task)
        else:
            store.update(task["manifest_path"], lambda state: {**state, "status": "INBOX"})
        assert _reload_catalog(worker, "newer-catalog") == "applied"
        check_db()

    _overtake_inventory_batch(worker, monkeypatch, check_held, apply_newer_catalog)
    check_db()
    if deleted:
        assert all(row_id != task_id for row_id, _ in worker._pending_projection_rows)
    else:
        assert {row_id for row_id, _ in worker._live_pending_projection_rows()} == {task_id}
        harness.calls.clear()
        worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
        assert task_id in harness.calls
        assert not worker._live_pending_projection_rows()
        check_db()
    assert _reload_catalog(worker, "confirmed-catalog") == "applied"
    check_db()


def test_late_catalog_retry_cannot_restore_superseded_history(tmp_path, monkeypatch):
    _, store, prior, worker = setup_agent(tmp_path)
    store.update(prior["manifest_path"], lambda state: {
        **state, "status": "DONE", "active_role": None, "active_hop_id": None, "active_action": "done",
    })
    current = store.create_independent_agent(
        "Simple Agent", system_prompt="Second generation.", task_id="agent-simple-g2",
    )
    task_id = current["task_id"]
    worker.hydrate_runtime()
    worker._publish_browser_projection(_inventory("warm"), defer_rows=True)
    store.update(current["manifest_path"], lambda state: {**state, "status": "PAUSED"})
    _fail_after_catalog_rows(worker, monkeypatch)

    def generations(detail):
        return {row["task_id"] for row in detail["independent_history"]}

    def check_held(projections):
        row = next(row for row in projections if row.task_id == task_id)
        assert generations(row.detail) == {prior["task_id"], task_id}

    def check_db():
        assert generations(worker.runtime_db.get_task_detail(task_id)) == {task_id}

    def apply_newer_catalog():
        _remove_catalog_manifest(store, prior)
        assert _reload_catalog(worker, "newer-catalog") == "applied"
        check_db()

    _overtake_inventory_batch(worker, monkeypatch, check_held, apply_newer_catalog)
    check_db()
    assert _reload_catalog(worker, "confirmed-catalog") == "applied"
    check_db()


def test_skipped_inventory_row_leaves_its_captured_marker_pending(harness, monkeypatch):
    worker, store = harness.worker, harness.store
    db = worker.runtime_db
    harness.publish(_inventory("warm"))
    task = harness.states[0]
    task_id = task["task_id"]
    marker = (task_id, object())
    inputs_held, release_inputs = threading.Event(), threading.Event()
    write_held, release_write = threading.Event(), threading.Event()
    inputs = worker._projection_inputs
    upsert = db.upsert_task_projections
    build = worker_module.build_task_projection
    command_thread = threading.current_thread()

    def hold_inventory_inputs(*args):
        result = inputs(*args)
        inputs_held.set()
        assert release_inputs.wait(timeout=10)
        return result

    def hold_inventory_write(projections):
        assert task_id in {row.task_id for row in projections}
        write_held.set()
        assert release_write.wait(timeout=10)
        return upsert(projections)

    def mark_during_catalog_build(raw, **kwargs):
        if threading.current_thread() is command_thread and not release_inputs.is_set():
            # The catalog has captured its markers. This later marker belongs to
            # the in-flight inventory batch, which still holds old registry inputs.
            worker._pending_projection_rows.add(marker)
            release_inputs.set()
            assert write_held.wait(timeout=10)
        return build(raw, **kwargs)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(worker, "_projection_inputs", hold_inventory_inputs)
        patch.setattr(db, "upsert_task_projections", hold_inventory_write)
        patch.setattr(worker_module, "build_task_projection", mark_during_catalog_build)
        old = pool.submit(worker._publish_browser_projection_rows, _inventory("old", connected=False), budgeted=True)
        try:
            assert inputs_held.wait(timeout=10)
            store.update(task["manifest_path"], lambda state: {**state, "status": "PAUSED"})
            assert _reload_catalog(worker, "newer-catalog") == "applied"
            assert marker in worker._pending_projection_rows
        finally:
            release_inputs.set()
            release_write.set()
            old.result(timeout=10)

    assert marker in worker._live_pending_projection_rows()
    worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    assert marker not in worker._pending_projection_rows
    assert db.get_task_detail(task_id)["status"] == "PAUSED"


def test_unrelated_catalog_commits_do_not_starve_inventory_rows(harness, monkeypatch):
    worker, store = harness.worker, harness.store
    task, peer = harness.states[:2]
    task_id = task["task_id"]
    for state in harness.states:
        store.update(state["manifest_path"], lambda current: {**current, "status": "PAUSED"})

    def bind_page(state):
        state["roles"]["PLAN"].update(page_id="page-1", browser_endpoint_id="9222")
        return state

    store.update(task["manifest_path"], bind_page)
    assert _reload_catalog(worker, "seed-catalog") == "applied"
    harness.publish(_inventory("online", pages=[_page("page-1", online=True)]))
    worker._publish_browser_projection(_inventory("offline", pages=[_page("page-1", online=False)]), defer_rows=True)

    def online():
        return next(role["online"] for role in worker.runtime_db.get_task_detail(task_id)["roles"]
                    if role["logical_role"] == "PLAN")

    def check_held(projections):
        row = next(row for row in projections if row.task_id == task_id)
        assert next(role["online"] for role in row.detail["roles"] if role["logical_role"] == "PLAN") is False

    def apply_unrelated_catalogs():
        for index in range(5):
            store.update(peer["manifest_path"], lambda state: {**state, "pause_reason": f"Edit {index}"})
            assert _reload_catalog(worker, f"unrelated-catalog-{index}") == "applied"
            assert online() is True
        harness.publish(_inventory("still-online", pages=[_page("page-1", online=True)]))
        worker._publish_affected({task_id})
        assert online() is True

    _overtake_inventory_batch(worker, monkeypatch, check_held, apply_unrelated_catalogs)
    assert online() is False
    assert not worker._live_pending_projection_rows()
    harness.publish(_inventory("current", pages=[_page("page-1", "https://chatgpt.com/c/current", online=True)]))
    assert online() is True


@pytest.mark.parametrize("intervening_failure", [False, True])
def test_catalog_reload_repairs_a_rolled_back_existing_row(harness, monkeypatch, intervening_failure):
    worker = harness.worker
    db = worker.runtime_db
    for peer in harness.states[1:]:
        harness.store.update(peer["manifest_path"], lambda current: {**current, "status": "PAUSED"})
    assert _reload_catalog(worker, "reload-seed") == "applied"
    harness.publish(_inventory("warm"))
    task = harness.states[0]
    task_id = task["task_id"]
    unrelated = (harness.states[-1]["task_id"], object())
    worker._pending_projection_rows.add(unrelated)
    harness.store.update(task["manifest_path"], lambda current: {**current, "status": "PAUSED"})
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("catalog projection rolled back")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        assert _reload_catalog(worker, "reload-rejected") == "failed"
        assert worker.registry.tasks_by_id[task_id]["status"] == "PAUSED"
        assert db.get_task_detail(task_id)["status"] == "INBOX"
        if intervening_failure:
            # Another failed publisher must preserve the reload's retry ownership.
            with pytest.raises(sqlite3.OperationalError, match="catalog projection rolled back"):
                worker._publish_affected({task_id})

    harness.calls.clear()
    assert _reload_catalog(worker, "reload-repair") == "applied"
    assert db.get_task_detail(task_id)["status"] == "PAUSED"
    assert harness.calls == [task_id]
    assert worker._pending_projection_rows == {unrelated}


def test_catalog_reload_repairs_a_rejected_external_insert(harness):
    worker = harness.worker
    db = worker.runtime_db
    harness.publish(_inventory("warm"))
    harness.store.create_task("external goal", requested_team="external", task_id="external")
    assert db.get_task_detail("external") is None
    with db.connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_external BEFORE INSERT ON task_projection
            WHEN NEW.task_id = 'external'
            BEGIN SELECT RAISE(ABORT, 'external row rejected'); END
        """)
    assert _reload_catalog(worker, "reload-rejected") == "failed"
    assert "external" in worker.registry.tasks_by_id
    assert db.get_task_detail("external") is None

    with db.connection() as connection:
        connection.execute("DROP TRIGGER reject_external")
    assert _reload_catalog(worker, "reload-repair") == "applied"
    assert db.get_task_detail("external")["status"] == "INBOX"


def test_budgeted_row_pass_repairs_failed_catalog_reload(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    for index in range(REFRESH_BATCH):
        state = harness.store.create_task(
            "another goal", requested_team=f"extra-{index}", task_id=f"extra-{index}",
        )
        harness.states.append(state)
    assert _reload_catalog(worker, "reload-seed") == "applied"
    harness.publish(_inventory("warm"))
    changed = {task["task_id"] for task in harness.states}
    for task in harness.states:
        harness.store.update(task["manifest_path"], lambda current: {**current, "status": "PAUSED"})
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("catalog projection rolled back")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        assert _reload_catalog(worker, "reload-rejected") == "failed"
    assert all(db.get_task_detail(task_id)["status"] == "INBOX" for task_id in changed)
    assert {task_id for task_id, _ in worker._live_pending_projection_rows()} == changed

    remaining = set(changed)
    for _ in range(math.ceil(len(changed) / REFRESH_BATCH)):
        harness.calls.clear()
        worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
        assert len(harness.calls) == min(len(remaining), REFRESH_BATCH)
        assert set(harness.calls) <= remaining
        remaining.difference_update(harness.calls)
    assert not remaining
    assert all(db.get_task_detail(task_id)["status"] == "PAUSED" for task_id in changed)
    assert not worker._live_pending_projection_rows()
    harness.calls.clear()
    assert _reload_catalog(worker, "reload-settled") == "applied"
    assert not harness.calls


def test_catalog_retry_preserves_independent_generation_history(tmp_path, monkeypatch):
    _, store, prior, worker = setup_agent(tmp_path)
    store.update(prior["manifest_path"], lambda current: {
        **current, "status": "DONE", "active_role": None, "active_hop_id": None, "active_action": "done",
    })
    current = store.create_independent_agent(
        "Simple Agent", system_prompt="Second generation.", task_id="agent-simple-g2",
    )
    task_id = current["task_id"]
    db = worker.runtime_db
    worker.hydrate_runtime()
    expected_generations = {prior["task_id"], task_id}

    def generations():
        return {row["task_id"] for row in db.get_task_detail(task_id)["independent_history"]}

    assert generations() == expected_generations
    worker._publish_browser_projection(_inventory("warm"), defer_rows=True)
    store.update(current["manifest_path"], lambda state: {**state, "status": "PAUSED"})
    upsert = db._upsert_unlocked

    def reject_after_sql(connection, projections):
        assert upsert(connection, projections)
        raise sqlite3.OperationalError("catalog projection rolled back")

    with monkeypatch.context() as rejected:
        rejected.setattr(db, "_upsert_unlocked", reject_after_sql)
        assert _reload_catalog(worker, "reload-rejected") == "failed"
    worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    assert db.get_task_detail(task_id)["status"] == "PAUSED"
    assert generations() == expected_generations
    assert not worker._live_pending_projection_rows()
    assert _reload_catalog(worker, "reload-after-inventory") == "applied"
    assert generations() == expected_generations


def test_failed_catalog_reloads_retire_removed_rows_and_old_history(tmp_path):
    _, store, prior, worker = setup_agent(tmp_path)
    store.update(prior["manifest_path"], lambda state: {
        **state, "status": "DONE", "active_role": None, "active_hop_id": None, "active_action": "done",
    })
    current = store.create_independent_agent(
        "Simple Agent", system_prompt="Second generation.", task_id="agent-simple-g2",
    )
    task_id = current["task_id"]
    db = worker.runtime_db
    worker.hydrate_runtime()
    with db.connection() as connection:
        connection.execute("""
            CREATE TRIGGER reject_catalog_rows BEFORE INSERT ON task_projection
            BEGIN SELECT RAISE(ABORT, 'catalog row rejected'); END
        """)

    rotated = None
    for index in range(5):
        if rotated is not None:
            _remove_catalog_manifest(store, rotated)
        rotated = store.create_task("Rotating manifest", requested_team=f"rotated-{index}", task_id=f"rotated-{index}")
        store.update(current["manifest_path"], lambda state: {
            **state, "status": "PAUSED", "pause_reason": f"Failed reload {index}",
        })
        assert _reload_catalog(worker, f"rejected-catalog-{index}") == "failed"

    catalog_rows = {
        (row_id, token) for row_id, token in worker._pending_projection_rows
        if isinstance(token, worker_module._CatalogProjectionRetry)
    }
    ids = {row_id for row_id, _ in catalog_rows}
    tokens = {token for _, token in catalog_rows}
    old_histories = {id(token.history) for token in tokens if hasattr(token, "history")}
    assert (ids, len(tokens), len(old_histories)) == ({task_id, rotated["task_id"]}, 1, 0)

    with db.connection() as connection:
        connection.execute("DROP TRIGGER reject_catalog_rows")
    worker._publish_browser_projection(_inventory("warm"), defer_rows=True)
    worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    detail = db.get_task_detail(task_id)
    assert detail["status"] == "PAUSED"
    assert {row["task_id"] for row in detail["independent_history"]} == {prior["task_id"], task_id}
    assert db.get_task_detail(rotated["task_id"])["status"] == "INBOX"
    assert not worker._pending_projection_rows


@pytest.mark.parametrize("failure", ["build", "upsert"])
def test_failed_disconnect_retries_rows_after_snapshot_commits(harness, monkeypatch, failure):
    worker = harness.worker
    db = worker.runtime_db
    task_id = "task-proj-a"
    _reference(harness, task_id, "page-1")
    harness.publish(_inventory("t0", pages=[_page("page-1", online=True)]))
    assert db.get_task_detail(task_id)["roles"][0]["online"] is True

    with monkeypatch.context() as rejected:
        if failure == "build":
            def reject_build(raw, **kwargs):
                raise RuntimeError("disconnect build rejected")

            rejected.setattr(worker_module, "build_task_projection", reject_build)
        else:
            upsert = db._upsert_unlocked

            def reject_upsert(connection, projections):
                assert upsert(connection, projections)
                raise sqlite3.OperationalError("disconnect upsert rejected")

            rejected.setattr(db, "_upsert_unlocked", reject_upsert)
        with pytest.raises(RuntimeError if failure == "build" else sqlite3.OperationalError, match="rejected"):
            worker._publish_browser_disconnected()

    assert db.get_snapshot("browser")["payload"]["connected"] is False
    assert db.get_task_detail(task_id)["roles"][0]["online"] is True
    harness.calls.clear()
    worker._publish_browser_disconnected()
    assert not harness.calls
    assert task_id in {row_id for row_id, _ in worker._pending_projection_rows}
    worker._publish_browser_projection_rows(worker._browser_projection, budgeted=True)
    assert db.get_task_detail(task_id)["roles"][0]["online"] is None
    assert not worker._pending_projection_rows
    assert harness.publish(worker._browser_projection) == 0


@pytest.mark.parametrize(
    ("change", "expected_rows"),
    [
        ("observed-at", 1), ("exact-copy", 1), ("unreferenced-page", 1),
        ("other-endpoint-url", 1), ("referenced-page", 2), ("endpoint-moved", 2),
        ("matching-availability", 2),
    ],
)
def test_command_recomputes_only_changed_browser_inputs_once(harness, monkeypatch, change, expected_rows):
    worker = harness.worker
    db = worker.runtime_db
    task_id = "task-proj-a"
    _calm(harness, task_id)
    _reference(harness, task_id, "page-1")
    pages = [_page("page-1", online=True)]
    if change == "other-endpoint-url":
        pages.append(_page("page-1", endpoint="9333", online=True))
    initial = _inventory("initial", pages=pages)
    harness.publish(initial)
    if change == "exact-copy":
        # An unrelated live marker makes the browser owner adopt equal snapshots.
        worker._pending_projection_rows.add(("task-proj-0", object()))

    attempts = queue.Queue()
    gates = [threading.Event() for _ in range(5)]
    row_writes = []
    action_writes = []
    publisher = threading.current_thread()
    upsert = db.upsert_task_projections
    put_snapshot = db.put_snapshot

    def hold_upsert(projections):
        if threading.current_thread() is not publisher:
            attempt = len(row_writes)
            row_writes.append([projection.task_id for projection in projections])
            if attempt < len(gates):
                attempts.put(attempt)
                assert gates[attempt].wait(timeout=10)
        return upsert(projections)

    def capture_actions(name, payload):
        if name == "dashboard_actions" and threading.current_thread() is not publisher:
            action_writes.append(payload)
        return put_snapshot(name, payload)

    state = {**worker.registry.tasks_by_id[task_id], "updated_at": "2099-01-01T00:00:00+00:00"}

    def command():
        try:
            worker._publish_command_state(state)
        finally:
            attempts.put(None)

    monkeypatch.setattr(db, "upsert_task_projections", hold_upsert)
    monkeypatch.setattr(db, "put_snapshot", capture_actions)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(command)
        try:
            for _ in gates:
                attempt = attempts.get(timeout=10)
                if attempt is None:
                    break
                before = worker._browser_projection
                observation = copy.deepcopy(initial)
                if change == "observed-at":
                    observation["observed_at"] = f"observation-{attempt}"
                elif change == "unreferenced-page":
                    observation["pages"].append(_page(f"unrelated-{attempt}", online=True))
                elif change == "other-endpoint-url":
                    observation["pages"][1]["url"] = f"https://chatgpt.com/c/other-{attempt}"
                elif change == "referenced-page":
                    observation["pages"][0]["url"] = f"https://chatgpt.com/c/revision-{attempt}"
                elif change == "endpoint-moved":
                    observation["observed_at"] = f"observation-{attempt}"
                    observation["pages"][0]["endpoint_id"] = "9333"
                elif change == "matching-availability":
                    observation["observed_at"] = f"observation-{attempt}"
                    observation["pages"][0]["online"] = False
                worker._publish_browser_projection(observation, defer_rows=True)
                assert worker._browser_projection is not before
                gates[attempt].set()
        finally:
            for gate in gates:
                gate.set()
        result.result(timeout=10)

    assert row_writes == [[task_id]] * expected_rows
    assert len(action_writes) == 1
    if change == "exact-copy":
        assert db.get_snapshot("browser")["version"] == 1
    if change in {"endpoint-moved", "matching-availability"}:
        assert db.get_task_detail(task_id)["roles"][0]["online"] is False
        assert any(
            item["task_id"] == task_id and item["reason"] == "offline"
            for item in action_writes[0]["resume_teams"]
        )


@pytest.mark.parametrize(("change", "expected_writes"), [("url", 1), ("online", 2)])
def test_command_actions_rechecks_availability_only(harness, monkeypatch, change, expected_writes):
    worker = harness.worker
    db = worker.runtime_db
    task_id = "task-proj-a"
    _calm(harness, task_id)
    _reference(harness, task_id, "page-1")
    initial = _inventory("initial", pages=[_page("page-1", online=True)])
    harness.publish(initial)
    observation = copy.deepcopy(initial)
    observation["pages"][0][change] = "https://chatgpt.com/c/changed" if change == "url" else False
    action_writes = []
    put_snapshot = db.put_snapshot

    def change_browser_during_actions(name, payload):
        if name == "dashboard_actions":
            action_writes.append(payload)
            if len(action_writes) == 1:
                worker._publish_browser_projection(observation, defer_rows=True)
        return put_snapshot(name, payload)

    monkeypatch.setattr(db, "put_snapshot", change_browser_during_actions)
    state = {**worker.registry.tasks_by_id[task_id], "updated_at": "2099-01-01T00:00:00+00:00"}
    worker._publish_command_state(state)

    assert db.get_snapshot("browser")["payload"] == observation
    assert len(action_writes) == expected_writes
    after = db.get_snapshot("dashboard_actions")["payload"]
    assert any(
        item["task_id"] == task_id and item["reason"] == "offline"
        for item in after["resume_teams"]
    ) == (change == "online")


def test_command_after_browser_commit_preserves_offline_resume_action(harness, monkeypatch):
    worker = harness.worker
    db = worker.runtime_db
    task_id = "task-proj-a"
    _calm(harness, task_id)
    _reference(harness, task_id, "page-1")
    harness.publish(_inventory("t0", pages=[_page("page-1", online=True)]))

    def has_offline_resume():
        actions = db.get_snapshot("dashboard_actions")["payload"]["resume_teams"]
        return any(item["task_id"] == task_id and item["reason"] == "offline" for item in actions)

    assert not has_offline_resume()
    inventory = _inventory("t1", pages=[])
    state = {**worker.registry.tasks_by_id[task_id], "updated_at": "2099-01-01T00:00:00+00:00"}
    publisher = threading.current_thread()
    actions_built = threading.Event()
    release = threading.Event()
    put_snapshot = db.put_snapshot
    command = None

    def overlap_command_actions(name, payload):
        nonlocal command
        if name == "dashboard_actions" and threading.current_thread() is not publisher:
            actions_built.set()
            assert release.wait(timeout=10)
        version = put_snapshot(name, payload)
        if name == "browser":
            assert db.get_snapshot("browser")["payload"] == inventory
            command = executor.submit(worker._publish_command_state, state)
            assert actions_built.wait(timeout=10)
        return version

    with ThreadPoolExecutor(max_workers=1) as executor, monkeypatch.context() as patch:
        patch.setattr(db, "put_snapshot", overlap_command_actions)
        try:
            harness.publish(inventory)
            assert has_offline_resume()
        finally:
            release.set()
        assert command is not None
        command.result(timeout=10)

    assert db.get_task_detail(task_id)["roles"][0]["online"] is False
    assert has_offline_resume()


def _fresh_detail(harness, task_id):
    worker = harness.worker
    tasks, waiting_order, evidence = worker._projection_inputs()
    browser = worker._browser_projection
    worker._upsert_task_projections(
        worker.registry, tasks, waiting_order, evidence, {task_id},
        browser_pages=browser["pages"], browser_connected=browser["connected"],
        endpoint_connected=browser["endpoint_connected"],
    )
    return harness.worker.runtime_db.get_task_detail(task_id)


def _typed_release_harness(harness, monkeypatch):
    raw = {
        "team": "alpha", "status": "STOPPED", "conversation_mode": "persistent",
        "task_text": "Preserve the stopped work", "updated_at": "2026-11-27T00:01:00+00:00",
        "cleanup": {"state": "CLEARING", "phase": "writer_stop_pending", "stop_control_id": 7},
        "controls": [{"control_id": 7, "action": "stop", "status": "applied",
                      "command_state": "APPLIED", "confirmed": True, "origin": "operator",
                      "external_command_id": "original-stop", "role": None,
                      "command": {"task_id": "task-stopped"},
                      "result": {"writer_cleanup_pending": True}}],
        "roles": {"DEV": {"physical_role": "alpha-dev", "turn": 1, "status": "active",
                          "conversation_binding_id": "binding-dev", "page_id": "private-page",
                          "conversation_generation": 1}},
        "hops": [{"hop_id": 1, "target_role": "DEV", "physical_role": "alpha-dev",
                  "turn": 1, "state": "waiting", "request_id": "private-request",
                  "conversation_binding_id": "binding-dev", "conversation_generation": 1}],
    }
    _add_task(harness, "task-stopped", **raw)
    pin = {"binding_id": "binding-dev", "stop_control_id": 7, "endpoint_id": "original-endpoint",
           "endpoint_cdp_url": "http://127.0.0.1:9202", "physical_browser_id": "devtools:current",
           "target_id": "existing-target"}
    harness.evidence = json.loads(json.dumps(sealed_evidence(pin)))
    monkeypatch.setattr(harness.worker, "_writer_maintenance_evidence", lambda tasks: harness.evidence)
    return harness


def _maintenance_state(harness):
    return _find_key(harness.worker.runtime_db.get_task_detail("task-stopped"), "writer_maintenance")["state"]


@pytest.mark.parametrize("flag", [1, 1.0])
def test_maintenance_cache_distinguishes_values_python_considers_equal(harness, monkeypatch, flag):
    _typed_release_harness(harness, monkeypatch)
    harness.publish(_inventory("t0"))
    assert _maintenance_state(harness) == "released"
    result = next(iter(harness.evidence["commands_by_id"].values()))["result"]
    assert result["controller_writer_released"] is True
    result["controller_writer_released"] = flag
    harness.publish(_inventory("t1"))
    assert _maintenance_state(harness) == "pending"
    _equals_fresh_full_build(harness)


def test_maintenance_evidence_that_does_not_serialize_is_never_cached(maintenance_spy):
    maintenance_spy.evidence = {**maintenance_spy.evidence, "leases": {"k": {"owner_binding_id": object()}}}
    maintenance_spy.publish(_inventory("t1"))
    maintenance_spy.publish(_inventory("t2"))
    assert len(maintenance_spy.spy) == 2


def _role_changed_evidence(harness):
    """Evidence whose maintenance result for task-proj-0 differs from the fixture's."""
    return {**harness.evidence,
            "bindings": [_binding("task-proj-0", "REVIEW"), *map(_binding, STOPPED_IDS[1:])]}


@pytest.mark.parametrize("failure", ["build", "upsert"])
@pytest.mark.parametrize("retry", ["identical", "new_observation", "affected"])
def test_failed_projection_publish_retries_only_the_unpersisted_row(stopped, monkeypatch, failure, retry):
    worker = stopped.worker
    db = worker.runtime_db
    task_id = "task-proj-0"
    previous = db.get_task_detail(task_id)
    stopped.evidence = _role_changed_evidence(stopped)
    inventory = _inventory("t1")

    with monkeypatch.context() as rejected:
        if failure == "build":
            def fail_build(raw, **kwargs):
                assert raw["task_id"] == task_id
                raise RuntimeError("build rejected")

            rejected.setattr(worker_module, "build_task_projection", fail_build)
        else:
            real_upsert = db._upsert_unlocked

            def fail_upsert(connection, projections):
                assert real_upsert(connection, projections)
                raise sqlite3.OperationalError("upsert rejected")

            rejected.setattr(db, "_upsert_unlocked", fail_upsert)
        with pytest.raises(RuntimeError if failure == "build" else sqlite3.OperationalError, match="rejected"):
            stopped.publish(inventory)

    assert db.get_task_detail(task_id) == previous
    assert db.get_snapshot("browser")["payload"] == inventory
    upsert = db._upsert_unlocked

    def check_pending_during_write(connection, projections):
        changed = upsert(connection, projections)
        assert changed
        assert worker._pending_projection_rows, "retry was acknowledged before SQLite committed"
        return changed

    stopped.calls.clear()
    with monkeypatch.context() as retrying:
        retrying.setattr(db, "_upsert_unlocked", check_pending_during_write)
        if retry == "affected":
            worker._publish_affected(set())
            assert not stopped.calls
            worker._publish_affected({task_id})
        else:
            if retry == "new_observation":
                inventory = {**inventory, "observed_at": "t2"}
            stopped.publish(inventory)
    assert stopped.calls == [task_id]
    persisted = db.get_task_detail(task_id)
    assert persisted["writer_maintenance"]["bindings"][0]["role"] == "REVIEW"
    assert not worker._pending_projection_rows
    assert stopped.publish(inventory) == 0


def test_successful_retry_does_not_acknowledge_a_newer_failed_batch(stopped, monkeypatch):
    worker = stopped.worker
    db = worker.runtime_db
    task_id = "task-proj-0"
    stopped.evidence = _role_changed_evidence(stopped)
    publisher = threading.current_thread()
    retry_built = threading.Event()
    release = threading.Event()
    upsert = db.upsert_task_projections
    upsert_unlocked = db._upsert_unlocked

    def reject_inventory_after_sql(connection, projections):
        changed = upsert_unlocked(connection, projections)
        if threading.current_thread() is publisher:
            assert changed
            raise sqlite3.OperationalError("inventory upsert rejected")
        return changed

    def hold_affected_upsert(projections):
        if threading.current_thread() is not publisher:
            retry_built.set()
            assert release.wait(timeout=10)
        return upsert(projections)

    inventory = _inventory("t2")
    with ThreadPoolExecutor(max_workers=1) as executor, monkeypatch.context() as patch:
        patch.setattr(db, "upsert_task_projections", hold_affected_upsert)
        patch.setattr(db, "_upsert_unlocked", reject_inventory_after_sql)
        with pytest.raises(sqlite3.OperationalError, match="inventory upsert rejected"):
            stopped.publish(_inventory("t1"))
        older_retry = executor.submit(worker._publish_affected, {task_id})
        try:
            assert retry_built.wait(timeout=10)
            stopped.evidence = {
                **stopped.evidence, "bindings": [_binding(task_id, "LEAD"), *map(_binding, STOPPED_IDS[1:])],
            }
            with pytest.raises(sqlite3.OperationalError, match="inventory upsert rejected"):
                stopped.publish(inventory)
        finally:
            release.set()
        older_retry.result(timeout=10)

    assert db.get_task_detail(task_id)["writer_maintenance"]["bindings"][0]["role"] == "REVIEW"
    stopped.calls.clear()
    stopped.publish(inventory)
    assert stopped.calls == [task_id]
    assert db.get_task_detail(task_id)["writer_maintenance"]["bindings"][0]["role"] == "LEAD"
    assert not worker._pending_projection_rows
    assert stopped.publish(inventory) == 0


def test_exception_before_adoption_does_not_leave_a_basis_for_the_unadopted_map(stopped, monkeypatch):
    worker = stopped.worker
    stopped.evidence = _role_changed_evidence(stopped)
    real = worker._stale_projection_ids
    state = {"raise": True}

    def flaky(*args, **kwargs):
        if state.pop("raise", False):
            raise RuntimeError("transient")
        return real(*args, **kwargs)

    monkeypatch.setattr(worker, "_stale_projection_ids", flaky)
    with pytest.raises(RuntimeError):
        stopped.publish(_inventory("t1"))
    stopped.publish(_inventory("t2"))
    _equals_fresh_full_build(stopped)


def test_failed_maintenance_recompute_holds_the_sentinel_until_a_real_basis_is_adopted(stopped, monkeypatch):
    original = stopped.evidence
    working = worker_module.writer_maintenance_projections

    def boom(tasks, evidence):
        raise RuntimeError("maintenance exploded")

    stopped.evidence = _role_changed_evidence(stopped)
    monkeypatch.setattr(worker_module, "writer_maintenance_projections", boom)
    stopped.publish(_inventory("t1"))
    assert sorted(stopped.calls) == sorted(STOPPED_IDS)
    monkeypatch.setattr(worker_module, "writer_maintenance_projections", working)
    stopped.evidence = original
    stopped.calls.clear()
    stopped.publish(_inventory("t2"))
    assert sorted(stopped.calls) == sorted(STOPPED_IDS)
    _equals_fresh_full_build(stopped)
    # The sentinel is replaced by the basis of the successful recompute: one
    # catch-up rebuild of the STOPPED rows, then cache hits with no recompute.
    basis = stopped.worker._projection_maintenance_basis
    assert basis is not None and basis is not worker_module._MAINTENANCE_FAILED_BASIS
    stopped.calls.clear()
    recomputes = []

    def counting(tasks, evidence):
        recomputes.append(1)
        return working(tasks, evidence)

    monkeypatch.setattr(worker_module, "writer_maintenance_projections", counting)
    stopped.publish(_inventory("t3"))
    stopped.publish(_inventory("t4"))
    assert stopped.calls == []
    assert recomputes == []
