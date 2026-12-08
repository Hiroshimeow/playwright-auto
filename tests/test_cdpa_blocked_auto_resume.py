"""Four bounded five-minute BLOCKED recoveries using the existing Resume owner."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from playwright_auto.cdpa_runtime_registry import (
    BLOCKED_AUTO_RESUME_INTERVAL_SECONDS,
    BLOCKED_AUTO_RESUME_MAX_ATTEMPTS,
    CDPARuntimeRegistry,
    blocked_auto_resume_check,
)
from test_cdpa_runtime_registry import task
from test_cdpa_worker import _prepare_sent_waiting_task, setup_task
from test_cdpa_worker_endpoints import _noop, _pool, _setup


def _blocked(*, code="unexpected_error", reason="Error in message stream Retry"):
    state = task("auto-resume", status="BLOCKED", hop_state="sending")
    state.update(
        block_code=code,
        block_reason=reason,
        blocked_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
    )
    return state


def test_four_five_minute_attempts_survive_registry_restarts():
    state = _blocked()
    assert BLOCKED_AUTO_RESUME_INTERVAL_SECONDS == 300
    assert BLOCKED_AUTO_RESUME_MAX_ATTEMPTS == 4
    for attempt in range(1, 5):
        due = 1000 + 300 * attempt
        check = blocked_auto_resume_check(state, due - 1)
        assert check == (1, due)
        registry = CDPARuntimeRegistry.hydrate([state], now=due - 10)
        assert registry.next_due_at() == due
        state["blocked_auto_resume"] = {
            "blocked_at": state["blocked_at"],
            "hop_id": 1,
            "attempts": attempt,
            "last_attempt_at": datetime.fromtimestamp(due, timezone.utc).isoformat(),
        }
    assert blocked_auto_resume_check(state, 100000) is None
    assert CDPARuntimeRegistry.hydrate([state], now=2200).next_due_at() is None


@pytest.mark.parametrize("code,reason", [
    ("provider_challenge", "Cloudflare challenge"),
    ("unexpected_error", "Cloudflare challenge blocked fresh page"),
    ("unexpected_error", "Captcha verification required"),
    ("model_verification_blocked", "unavailable selected model"),
    ("authentication_required", "Sign in is required"),
    ("autonomous_execution_budget_exhausted", "operator approval required"),
    ("sending_provenance_ambiguous", "durable evidence requires intervention"),
    ("not_a_known_block", "unknown irreversible state"),
])
def test_nonresumable_blocks_are_never_automatically_retried(code, reason):
    state = _blocked(code=code, reason=reason)
    assert blocked_auto_resume_check(state, 9000) is None
    assert CDPARuntimeRegistry.hydrate([state], now=9000).next_due_at() is None


def test_auto_resume_stops_when_active_or_operator_control_pending():
    state = _blocked()
    state["controls"] = [{"action": "resume", "status": "requested", "control_id": 1}]
    assert blocked_auto_resume_check(state, 1300) is None
    state["controls"] = []
    state["status"] = "RUNNING"
    assert blocked_auto_resume_check(state, 1300) is None
    state["status"] = "PAUSED"
    assert blocked_auto_resume_check(state, 1300) is None
    state["status"] = "BLOCKED"
    state["hops"][0]["state"] = "routed"
    assert blocked_auto_resume_check(state, 1300) is None


def test_reblocked_same_hop_cannot_reset_four_attempt_limit():
    state = _blocked()
    state["blocked_auto_resume"] = {
        "blocked_at": state["blocked_at"],
        "hop_id": 1,
        "attempts": 1,
        "last_attempt_at": datetime.fromtimestamp(1300, timezone.utc).isoformat(),
    }
    state["status"] = "RUNNING"
    assert blocked_auto_resume_check(state, 10000) is None
    state["status"] = "BLOCKED"
    state["blocked_at"] = datetime.fromtimestamp(1400, timezone.utc).isoformat()
    assert blocked_auto_resume_check(state, 1500) == (1, 1700)
    state["blocked_auto_resume"]["attempts"] = 4
    assert blocked_auto_resume_check(state, 10000) is None
    state["active_hop_id"] = 2
    state["hops"].append({"hop_id": 2, "state": "waiting"})
    assert blocked_auto_resume_check(state, 1700) == (2, 1700)


def test_atomic_worker_resume_count_is_durable_and_does_not_requeue(tmp_path):
    _config, store, state, _worker = setup_task(tmp_path, task_id="task-auto-resume")
    path = Path(state["manifest_path"])

    def block(current):
        current["status"] = "BLOCKED"
        current["block_code"] = "unexpected_error"
        current["block_reason"] = "Error in message stream Retry"
        return current

    state = store.update(path, block)
    blocked_at = datetime.fromisoformat(state["blocked_at"]).timestamp()
    for attempt in range(1, 5):
        now = blocked_at + 300 * attempt
        state = store.request_blocked_auto_resume(path, now=now)
        latest = state["controls"][-1]
        assert latest["action"] == "resume"
        assert latest["origin"] == "worker"
        assert latest["auto_resume_attempt"] == attempt
        assert state["blocked_auto_resume"]["attempts"] == attempt
        assert store.request_blocked_auto_resume(path, now=now)["controls"] == state["controls"]
        assert blocked_auto_resume_check(state, now + 300) is None

        def conclude_blocked(current):
            current["controls"][-1]["status"] = "recovery_required"
            return current

        state = store.update(path, conclude_blocked)
    assert blocked_auto_resume_check(store.load(path), blocked_at + 5000) is None
    assert len(store.load(path)["controls"]) == 4


def test_worker_observes_block_without_browser_and_queues_original_resume(tmp_path):
    _config, store, state, worker = setup_task(tmp_path, task_id="task-auto-observe")
    path = Path(state["manifest_path"])
    ago = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()

    def block(current):
        current["status"] = "BLOCKED"
        current["block_code"] = "unexpected_error"
        current["block_reason"] = "Error in message stream Retry"
        return current

    state = store.update(path, block)
    state["blocked_at"] = ago
    state = store.save(path, state)
    result = asyncio.run(worker._observe_due_report(path))
    assert result["status"] == "BLOCKED"
    assert result["controls"][-1]["action"] == "resume"
    assert result["controls"][-1]["origin"] == "worker"
    assert result["blocked_auto_resume"]["attempts"] == 1
    assert asyncio.run(worker._observe_due_report(path))["controls"] == result["controls"]


@pytest.mark.parametrize("code,should_poll", [
    ("unexpected_error", True),
    ("provider_challenge", False),
])
def test_pool_scheduler_checks_due_block_without_browser_send(
    tmp_path, monkeypatch, code, should_poll,
):
    worker, store, _first, _second, tasks = _setup(tmp_path)
    path = Path(tasks[0]["manifest_path"])

    def block(current):
        current["status"] = "BLOCKED"
        current["block_code"] = code
        current["block_reason"] = (
            "Cloudflare challenge" if code == "provider_challenge" else "Error in message stream Retry"
        )
        return current

    state = store.update(path, block)
    state["blocked_at"] = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    state = store.save(path, state)
    worker.registry.update_task(state, now=0.0)
    polled = []

    async def observe(manifest):
        polled.append(str(manifest))
        return store.load(manifest)

    async def forbid_browser_advance(*_args, **_kwargs):
        pytest.fail("BLOCKED periodic report check must not Send via browser")

    async def scenario():
        pool = await _pool(store)
        monkeypatch.setattr(worker, "_observe_due_report", observe)
        monkeypatch.setattr(worker, "advance", forbid_browser_advance)
        monkeypatch.setattr(worker, "_maintain_ambient_page_automation", _noop)
        monkeypatch.setattr(worker, "_refresh_rate_limit_cooldown", _noop)
        monkeypatch.setattr(worker, "_close_idle_independent_tabs", _noop)
        try:
            await worker.run_once_pool(pool)
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert bool(polled) is should_poll


def test_verified_late_report_can_route_blocked_transient_task(tmp_path):
    store, state, worker, path, hop, _, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-late-auto-report",
    )
    state["status"] = "BLOCKED"
    state["block_code"] = "unexpected_error"
    state["block_reason"] = "Error in message stream Retry"
    state = store.save(path, state)
    state["blocked_at"] = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    store.save(path, state)
    expected = hop["expected_report_path"]
    route = json.dumps({"route": "DEV", "handoff": expected})
    (tmp_path / expected).write_text(
        f"# Verified report after transient block\n\nCDPA-RESULT {hop['report_result']['key']}: {route}\n",
        encoding="utf-8",
    )
    original_ledger = Path(hop["ledger_path"]).read_bytes()

    result = asyncio.run(worker._observe_due_report(path))

    assert result["status"] == "RUNNING"
    assert result["block_code"] is None
    assert result["route_seq"] == state["route_seq"] + 1
    assert result["route_timeline"][-1]["kind"] == "report_route_recovered"
    assert Path(hop["ledger_path"]).read_bytes() == original_ledger
    assert not result.get("blocked_auto_resume")
