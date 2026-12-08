"""BLOCKED report-only observation: recurring checks, no automatic Resume."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from playwright_auto.cdpa_runtime_registry import CDPARuntimeRegistry, held_report_check
from test_cdpa_runtime_registry import task
from test_cdpa_worker import _prepare_sent_waiting_task


def _blocked(*, code: str = "unexpected_error") -> dict:
    state = task("blocked-report", status="BLOCKED", hop_state="waiting")
    state.update(
        blocked_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
        block_code=code,
        block_reason="transient provider response did not complete",
    )
    state["hops"][0]["receipt"] = {"user_message_id": "accepted"}
    state["hops"][0]["report_result"] = {"key": "result-key"}
    return state


def test_report_checks_continue_after_minute_20_without_auto_resumes():
    state = _blocked()
    # Historical data from the removed feature is intentionally inert.
    state["blocked_auto_resume"] = {"hop_id": 1, "attempts": 3}
    observations = state["hops"][0]["report_result"]
    for deadline in (1300, 1600, 2200):
        assert held_report_check(state, deadline - 1) == (1, deadline)
        assert CDPARuntimeRegistry.hydrate([state], now=deadline - 10).next_due_at() == deadline
        observations["checked_at"] = datetime.fromtimestamp(deadline, timezone.utc).isoformat()
    assert held_report_check(state, 2201) == (1, 2800)
    assert CDPARuntimeRegistry.hydrate([state], now=2201).next_due_at() == 2800
    observations["checked_at"] = datetime.fromtimestamp(2800, timezone.utc).isoformat()
    assert held_report_check(state, 2801) == (1, 3400)
    observations.pop("checked_at")
    assert held_report_check(state, 2261) == (1, 2200)


@pytest.mark.parametrize("code", [
    "unexpected_error", "response_terminal_missing", "provider_challenge",
])
def test_report_checks_require_a_durable_accepted_send(code):
    state = _blocked(code=code)
    assert held_report_check(state, 1300) == (1, 1300)
    state["hops"][0]["receipt"] = None
    assert held_report_check(state, 1300) is None
    state["hops"][0]["receipt"] = {"user_message_id": "accepted"}
    state["hops"][0]["report_result"] = None
    assert held_report_check(state, 1300) is None


def _observed_task(tmp_path, *, code="unexpected_error", minutes=6):
    store, state, worker, path, hop, _, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="test-report-only",
    )
    state.update(status="BLOCKED", block_code=code, block_reason="transient failure")
    state = store.save(path, state)
    state["blocked_at"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    state = store.save(path, state)
    return store, state, worker, path, hop


def test_absent_report_keeps_block_and_never_queues_resume(tmp_path):
    store, before, worker, path, hop = _observed_task(tmp_path)
    before_controls = list(before.get("controls") or [])
    ledger_before = Path(hop["ledger_path"]).read_bytes()

    saved = asyncio.run(worker._observe_due_report(path))

    assert saved["status"] == "BLOCKED"
    assert saved["block_code"] == "unexpected_error"
    assert saved.get("controls", []) == before_controls
    assert not saved["hops"][-1].get("report_path")
    assert saved["hops"][-1]["report_result"].get("checked_at")
    assert Path(hop["ledger_path"]).read_bytes() == ledger_before
    assert not hasattr(store, "request_blocked_auto_resume")


@pytest.mark.parametrize("code", ["unexpected_error", "response_terminal_missing"])
def test_verified_report_routes_recoverable_block_without_resume(tmp_path, code):
    _, before, worker, path, hop = _observed_task(tmp_path, code=code)
    expected = hop["expected_report_path"]
    route = json.dumps({"route": "DEV", "handoff": expected})
    (tmp_path / expected).write_text(
        f"# Completed response\n\nCDPA-RESULT {hop['report_result']['key']}: {route}\n",
        encoding="utf-8",
    )
    ledger_before = Path(hop["ledger_path"]).read_bytes()
    controls_before = list(before.get("controls") or [])

    saved = asyncio.run(worker._observe_due_report(path))

    assert saved["status"] == "RUNNING"
    assert saved["block_code"] is None
    assert saved["route_seq"] == before["route_seq"] + 1
    assert saved["route_timeline"][-1]["kind"] == "report_route_recovered"
    assert saved.get("controls", []) == controls_before
    assert Path(hop["ledger_path"]).read_bytes() == ledger_before


@pytest.mark.parametrize("code", ["provider_challenge", "CONVERSATION_IDENTITY_MISMATCH"])
def test_security_or_identity_hold_cannot_be_cleared_by_report_alone(tmp_path, code):
    _, before, worker, path, hop = _observed_task(tmp_path, code=code)
    expected = hop["expected_report_path"]
    route = json.dumps({"route": "DEV", "handoff": expected})
    (tmp_path / expected).write_text(
        f"# Observed report\n\nCDPA-RESULT {hop['report_result']['key']}: {route}\n",
        encoding="utf-8",
    )

    saved = asyncio.run(worker._observe_due_report(path))

    assert saved["status"] == "BLOCKED"
    assert saved["block_code"] == code
    assert saved["route_seq"] == before["route_seq"]
    assert not saved.get("controls")
    assert saved["hops"][-1]["report_path"] == expected


def test_valid_report_arriving_after_twenty_minutes_routes_without_resume(tmp_path):
    _, before, worker, path, hop = _observed_task(tmp_path, minutes=22)
    expected = hop["expected_report_path"]
    route = json.dumps({"route": "DEV", "handoff": expected})
    (tmp_path / expected).write_text(
        f"# Late report after window\n\nCDPA-RESULT {hop['report_result']['key']}: {route}\n",
        encoding="utf-8",
    )
    saved = asyncio.run(worker._observe_due_report(path))
    assert saved["status"] == "RUNNING"
    assert saved["route_seq"] == before["route_seq"] + 1
    assert saved["route_timeline"][-1]["kind"] == "report_route_recovered"
    assert not saved.get("controls")


def test_after_twenty_minutes_absent_report_remains_blocked_but_is_rechecked(tmp_path):
    _, before, worker, path, hop = _observed_task(tmp_path, minutes=22)
    before["blocked_auto_resume"] = {"hop_id": 1, "attempts": 2}
    worker.store.save(path, before)
    ledger_before = Path(hop["ledger_path"]).read_bytes()

    saved = asyncio.run(worker._observe_due_report(path))

    assert saved["status"] == "BLOCKED"
    assert saved["block_code"] == before["block_code"]
    assert saved["blocked_at"] == before["blocked_at"]
    assert saved["hops"][-1]["report_result"].get("checked_at")
    assert saved["blocked_auto_resume"] == before["blocked_auto_resume"]
    assert not saved.get("controls")
    assert Path(hop["ledger_path"]).read_bytes() == ledger_before


@pytest.mark.parametrize("status", ["STOPPED", "PAUSED"])
def test_stopped_and_paused_tasks_are_never_scheduled_for_report_checks(status):
    state = _blocked()
    state["status"] = status
    if status == "STOPPED":
        state["stopped_at"] = state.pop("blocked_at")
    else:
        state["controls"] = [{
            "action": "pause", "status": "applied", "control_id": 1,
            "applied_at": state.pop("blocked_at"),
        }]
    assert held_report_check(state, 1300) is None
    if status == "PAUSED":
        assert CDPARuntimeRegistry.hydrate([state], now=1300).next_due_at() is None


def test_rate_limit_cooldown_is_not_a_blocked_report_poll():
    state = _blocked(code="rate_limit_cooldown")
    assert held_report_check(state, 1300) is None
