"""Regression for browser endpoint capacity and board task-state convergence."""
from __future__ import annotations

import asyncio

from test_cdpa_worker_endpoints import _noop, _pool, _setup


def test_board_refreshes_completed_task_before_other_inflight_task_drains(tmp_path, monkeypatch):
    worker, store, first, second, _tasks = _setup(tmp_path, task_count=2)
    store.endpoints.update(first["endpoint_id"], max_active_tabs=2)
    store.endpoints.remove(second["endpoint_id"], has_nonterminal_tasks=True)
    both_started = asyncio.Event()
    release_second = asyncio.Event()
    started: set[str] = set()

    async def advance(path, _context, *, scheduling_tasks=None, endpoint_id=None):
        task_id = store.load(path)["task_id"]
        started.add(task_id)
        if len(started) == 2:
            both_started.set()
        if task_id == "task-1":
            await release_second.wait()
            return store.load(path)
        await both_started.wait()

        def pause(state):
            state["status"] = "PAUSED"
            state["active_action"] = "paused"
            state["pause_reason"] = "synthetic test transition"
            return state

        return store.update(path, pause)

    async def scenario():
        pool = await _pool(store)
        monkeypatch.setattr(worker, "advance", advance)
        monkeypatch.setattr(worker, "_maintain_ambient_page_automation", _noop)
        monkeypatch.setattr(worker, "_refresh_rate_limit_cooldown", _noop)
        monkeypatch.setattr(worker, "_close_idle_independent_tabs", _noop)
        cycle = asyncio.create_task(worker.run_once_pool(pool))
        try:
            await asyncio.wait_for(both_started.wait(), 5)
            deadline = asyncio.get_running_loop().time() + 4.0
            while asyncio.get_running_loop().time() < deadline:
                detail = worker.runtime_db.get_task_detail("task-0")
                if detail and detail.get("status") == "PAUSED":
                    break
                await asyncio.sleep(0.025)
            else:
                raise AssertionError("board stayed stale while another task held endpoint capacity")
            assert not cycle.done(), "the concurrent task must still be running"
            assert "task-1" in worker._execution_leases
        finally:
            release_second.set()
            await asyncio.wait_for(cycle, 5)
            await pool.close()

    asyncio.run(scenario())
