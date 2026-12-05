"""A waiting hop must keep its DOM wait tick when the report check is due every cycle.

A RUNNING hop in ``waiting`` has an ``active_report_check`` due every
ACTIVE_REPORT_CHECK_SECONDS. When worker cycles are slower than that interval the
scheduler used to run only the file-only ``_observe_due_report`` and never scheduled
``advance``, so ``_waiting`` -> ``_dispatch_browser_provider`` (DOM observation and the
stall policy) never ran. Time is simulated by ageing ``report_result.checked_at`` before
each cycle; no test sleeps.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import socket
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import playwright_auto.cdpa_runtime_registry as registry_module
import playwright_auto.cdpa_worker as worker_module
from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_worker import _active_hop
from playwright_auto.chatgpt import ChatGPTState, MessageSnapshot
from test_cdpa_worker import (
    _prepare_sent_waiting_task,
    ready_client,
    send_snapshot,
)
from test_cdpa_worker_endpoints import _noop, _pool

CONVERSATION_URL = "https://chatgpt.com/c/6b11aaaa-0000-0000-0000-000000000000"
CYCLES = 5
INTERVAL = registry_module.ACTIVE_REPORT_CHECK_SECONDS


class Harness:
    """One accepted waiting hop driven through the real scheduler."""

    def __init__(self, tmp_path: Path, monkeypatch, *, snapshot_factory=None, locate=None,
                 task_id="cadence"):
        self.monkeypatch = monkeypatch
        self.counts: collections.Counter = collections.Counter()
        (self.store, _state, self.worker, self.path, hop, self.receipt, _sent) = (
            _prepare_sent_waiting_task(tmp_path, task_id=task_id)
        )
        state = self.store.load(self.path)
        _active_hop(state)["conversation_url"] = CONVERSATION_URL
        state["status"] = "RUNNING"
        self.store.save(self.path, state)
        self.ledger_path = Path(hop["ledger_path"])
        self.ledger_before = self.ledger_path.read_bytes()
        self.snapshot_factory = snapshot_factory
        self.locate = locate
        self.client_calls: collections.Counter = collections.Counter()
        self.selected_endpoints: list[str | None] = []
        for name in ("_refresh_rate_limit_cooldown", "_close_idle_independent_tabs",
                     "_maintain_ambient_page_automation"):
            monkeypatch.setattr(self.worker, name, _noop)
        monkeypatch.setattr(worker_module, "CDPATabActions", lambda _ctx, _cfg: self._actions())
        for name in ("advance", "_observe_due_report", "_poll_running_report_result",
                     "_dispatch_browser_provider"):
            self._count(name)

    def _count(self, name):
        original = getattr(self.worker, name)
        if asyncio.iscoroutinefunction(original):
            async def awrapper(*args, **kwargs):
                self.counts[name] += 1
                return await original(*args, **kwargs)
            self.monkeypatch.setattr(self.worker, name, awrapper)
        else:
            def wrapper(*args, **kwargs):
                self.counts[name] += 1
                return original(*args, **kwargs)
            self.monkeypatch.setattr(self.worker, name, wrapper)

    def _actions(self):
        harness = self

        class Actions:
            async def locate_owned(self, state, role):
                record = state["roles"][role]
                client = ready_client(state, role)
                if harness.snapshot_factory is not None:
                    snapshot = harness.snapshot_factory(state)
                    client.wait_snapshot = AsyncMock(return_value=snapshot)
                    for method in ("retry", "click_retry", "send", "send_prompt", "reload"):
                        setattr(client, method, harness._forbidden(method))
                acquired = AcquiredRole(client=client, page_id=f"page-{record['physical_role']}",
                                        url=CONVERSATION_URL, created=False, new_chat=False)
                return acquired if harness.locate is None else harness.locate(acquired)

            async def reopen(self, *_args, **_kwargs):
                # A reopen of the accepted URL must not rebind the role: fail with the
                # explicit ownership block instead of relying on an incidental ``None``.
                from playwright_auto.cdpa_actions import RoleOwnershipError

                harness.client_calls["actions.reopen"] += 1
                raise RoleOwnershipError("reopen refused: the accepted conversation is not owned")

            def __getattr__(self, name):
                return harness._forbidden(f"actions.{name}")

        return Actions()

    def _forbidden(self, name):
        async def call(*_a, **_k):
            self.client_calls[name] += 1
            return None
        return call

    def age_report_check(self):
        """Simulate a cycle that starts a full interval after the previous check."""
        state = self.store.load(self.path)
        result = _active_hop(state)["report_result"]
        old = datetime.now(timezone.utc) - timedelta(seconds=INTERVAL * 2)
        result["checked_at"] = old.isoformat()
        state = self.store.save(self.path, state)
        self.worker.registry.update_task(state, now=old.timestamp())

    async def run_cycles(self, pool, cycles=CYCLES):
        self.worker.hydrate_runtime()
        for _ in range(cycles):
            self.age_report_check()
            await self.worker.run_once_pool(pool)

    async def run_single(self, cycles=CYCLES):
        context = SimpleNamespace(pages=[])
        self.worker.hydrate_runtime()
        for _ in range(cycles):
            self.age_report_check()
            await self.worker.run_once(context, publish_browser=False)
        return self.store.load(self.path)

    def run(self, cycles=CYCLES, *, partition=False, drop_contexts=False):
        async def main():
            pool = await _pool(self.store)
            try:
                if drop_contexts:
                    # Endpoints stay selectable, but no browser context is attached to them.
                    for runtime in pool._runtimes.values():
                        runtime.context = None
                    select_endpoint = pool.select_endpoint

                    def record_selection(*args, **kwargs):
                        selected = select_endpoint(*args, **kwargs)
                        self.selected_endpoints.append(selected)
                        return selected

                    self.monkeypatch.setattr(pool, "select_endpoint", record_selection)
                if partition:
                    for endpoint_id in list(pool.contexts):
                        await pool.mark_unavailable(endpoint_id, "partitioned")
                    assert not pool.contexts
                await self.run_cycles(pool, cycles)
            finally:
                await pool.close()

        asyncio.run(main())
        return self.store.load(self.path)

    def report_polls(self):
        return self.counts["_observe_due_report"] + self.counts["_poll_running_report_result"]

    def ledger_unchanged(self):
        return self.ledger_path.read_bytes() == self.ledger_before


def _responding(state):
    """Stop visible, accepted user turn present, no assistant text yet."""
    receipt = _active_hop(state)["receipt"]
    user = MessageSnapshot("user", receipt["user_message_id"], receipt["user_turn_id"],
                           receipt["prompt"], ())
    return replace(
        send_snapshot(messages=(user,), state=ChatGPTState.RESPONDING,
                      task_id=state["task_id"], team=state["team"]),
        stop_visible=True,
    )


@pytest.mark.parametrize("single_context", [False, True], ids=["pool", "single-context"])
def test_waiting_hop_gets_dom_tick_every_slow_cycle(tmp_path, monkeypatch, single_context):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)

    saved = asyncio.run(h.run_single()) if single_context else h.run()

    assert h.counts["_dispatch_browser_provider"] == CYCLES
    assert h.counts["_poll_running_report_result"] == CYCLES
    assert h.counts["_observe_due_report"] == 0
    wait = _active_hop(saved)["wait"]
    assert wait.get("active_stall_since"), "the first dispatched tick must start the stall clock"
    assert wait.get("controller_progress_at")
    assert h.ledger_unchanged()
    assert not h.client_calls


def test_unusable_endpoint_keeps_report_poll_without_dispatch(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)

    h.run(partition=True)

    assert h.counts["_dispatch_browser_provider"] == 0
    assert h.counts["advance"] == 0
    assert h.counts["_observe_due_report"] >= CYCLES - 1
    assert h.ledger_unchanged()


# --- report cadence on the paths that cannot take an ``advance`` tick ------------------------


def _write_report(h: Harness, tmp_path: Path, *, key=None, route="DEV") -> Path:
    state = h.store.load(h.path)
    hop = _active_hop(state)
    report = tmp_path / hop["expected_report_path"]
    report.parent.mkdir(parents=True, exist_ok=True)
    marker = key or hop["report_result"]["key"]
    body = json.dumps({"route": route, "handoff": hop["expected_report_path"]})
    report.write_text(f"# Result\n\nCDPA-RESULT {marker}: {body}\n", encoding="utf-8")
    return report


def test_unusable_endpoint_still_admits_the_exact_report(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    _write_report(h, tmp_path)

    saved = h.run(1, partition=True)

    assert h.counts["_dispatch_browser_provider"] == 0
    assert h.counts["_observe_due_report"] == 1
    assert saved["route_timeline"][-1]["kind"] == "report_route_recovered"
    assert h.ledger_unchanged()


def test_held_state_report_check_does_not_wait_for_an_advance_tick(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    state = h.store.load(h.path)
    state["status"] = "BLOCKED"
    state["block_code"] = "operator_test_block"
    h.store.save(h.path, state)
    # The store stamps blocked_at on save; age it on disk so the first held check (180 s) is due.
    manifest = json.loads(h.path.read_text(encoding="utf-8"))
    manifest["blocked_at"] = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    h.path.write_text(json.dumps(manifest), encoding="utf-8")
    _write_report(h, tmp_path)

    async def main():
        pool = await _pool(h.store)
        try:
            await h.worker.run_once_pool(pool)  # hydrates the registry itself
        finally:
            await pool.close()

    asyncio.run(main())

    saved = h.store.load(h.path)
    assert h.counts["advance"] == 0
    assert h.counts["_observe_due_report"] == 1
    assert _active_hop(saved)["report_path"] == _active_hop(saved)["expected_report_path"]
    assert saved["status"] == "BLOCKED"
    assert h.ledger_unchanged()


# --- B: Retry visible, Stop absent -----------------------------------------------------------


def _retry_visible(state):
    return replace(_responding(state), stop_visible=False, retry_visible=True,
                   state=ChatGPTState.WAITING_PROMPT)


def test_retry_visible_without_stop_is_observed_but_never_clicked(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_retry_visible)

    saved = h.run()

    wait = _active_hop(saved)["wait"]
    assert h.counts["_dispatch_browser_provider"] >= CYCLES - 1
    assert wait["controller_decision"] in {"wait", "block"}
    assert "provider_retry" not in wait
    assert not h.client_calls  # no Retry click, Send, fresh_chat, new_chat, reload or reopen
    assert h.ledger_unchanged()


# --- C: fail closed --------------------------------------------------------------------------


def _wrong_conversation(acquired):
    return replace(acquired, url="https://chatgpt.com/c/ffffffff-0000-0000-0000-000000000000")


def _ambiguous(_acquired):
    from playwright_auto.cdpa_actions import RoleOwnershipError

    raise RoleOwnershipError("two pages claim the role")


@pytest.mark.parametrize(
    "locate, block_code, block_reason",
    [
        pytest.param(_wrong_conversation, "CONVERSATION_IDENTITY_MISMATCH",
                     "Existing role target changed conversation", id="wrong-conversation"),
        pytest.param(lambda acquired: replace(acquired, page_id="page-intruder"),
                     "role_ownership_ambiguous", "reopen refused", id="wrong-page"),
        pytest.param(_ambiguous, "role_ownership_ambiguous", "two pages claim the role",
                     id="ambiguous-binding"),
    ],
)
def test_ownership_failures_block_without_dispatch_or_side_effects(
    tmp_path, monkeypatch, locate, block_code, block_reason
):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding, locate=locate)

    saved = h.run(2)

    assert h.counts["_dispatch_browser_provider"] == 0
    assert saved["status"] == "BLOCKED"
    assert saved["block_code"] == block_code
    assert block_reason in str(saved.get("block_reason"))
    assert _active_hop(saved)["state"] == "waiting"
    # Only the existing read-only team preflight and a reopen of the accepted conversation
    # URL are reachable; there is no Send, Retry, fresh_chat, new_chat, restart or rebind.
    assert set(h.client_calls) <= {"actions.preflight_team", "actions.reopen"}
    assert h.ledger_unchanged()


def test_stop_visible_past_timeout_waits_as_still_active(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    state = h.store.load(h.path)
    stale = datetime.now(timezone.utc) - timedelta(seconds=h.worker.config.response_refresh_after_seconds + 60)
    _active_hop(state)["wait"]["controller_progress_at"] = stale.isoformat()
    h.store.save(h.path, state)

    saved = h.run(1)  # the WAIT re-arms controller_progress_at, so only the first tick says so

    wait = _active_hop(saved)["wait"]
    assert wait["controller_decision"] == "wait"
    assert wait["controller_reason"] == "response_still_active"
    assert saved["status"] == "RUNNING"
    assert not h.client_calls
    assert h.ledger_unchanged()


@pytest.mark.parametrize("pool_wait", [False, True], ids=["running", "pool-wait"])
def test_stale_execution_lease_blocks_advance_but_not_the_report_poll(tmp_path, monkeypatch, pool_wait):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    if pool_wait:
        _to_pool_wait(h)
    h.worker._execution_leases["cadence"] = {"endpoint_id": "stale", "task_id": "cadence"}

    saved = h.run(1)  # the lease is released once the report-only task completes

    assert h.counts["advance"] == 0
    assert h.counts["_dispatch_browser_provider"] == 0
    assert h.counts["_observe_due_report"] == 1
    assert (saved["status"], saved["waiting"]["reason"]) == (
        ("WAITING", "browser_pool") if pool_wait else ("RUNNING", None)
    )
    assert not h.client_calls
    assert h.ledger_unchanged()


@pytest.mark.parametrize("unverified", ["wrong_key", "prior_sha256_unchanged"])
def test_unverified_report_is_not_routed(tmp_path, monkeypatch, unverified):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    if unverified == "wrong_key":
        _write_report(h, tmp_path, key="some-other-request")
    else:
        report = _write_report(h, tmp_path)
        state = h.store.load(h.path)
        _active_hop(state)["report_result"]["prior_sha256"] = hashlib.sha256(
            report.read_bytes()
        ).hexdigest()
        h.store.save(h.path, state)

    saved = h.run(2)

    hop = _active_hop(saved)
    assert hop["hop_id"] == 1 and hop["state"] == "waiting"
    assert not hop.get("report_path")
    assert all(item.get("kind") != "report_route_recovered" for item in saved["route_timeline"])
    assert not h.client_calls
    assert h.ledger_unchanged()


# --- D: a stalled waiting hop is observed, never refreshed ------------------------------------


@pytest.mark.parametrize("stop_visible", [True, False])
def test_stalled_waiting_hop_never_produces_refresh_or_repair(tmp_path, monkeypatch, stop_visible):
    def snapshot(state):
        return replace(_responding(state), stop_visible=stop_visible)

    h = Harness(tmp_path, monkeypatch, snapshot_factory=snapshot)
    state = h.store.load(h.path)
    stale = datetime.now(timezone.utc) - timedelta(seconds=h.worker.config.response_refresh_after_seconds * 2)
    _active_hop(state)["wait"]["controller_progress_at"] = stale.isoformat()
    h.store.save(h.path, state)

    saved = h.run(3)

    # The fixture already holds ``controller_decision``; observing proves the DOM tick ran.
    assert h.counts["_dispatch_browser_provider"] >= 1
    wait = _active_hop(saved)["wait"]
    assert wait.get("controller_decision") in {"wait", "block"}
    assert not wait.get("refresh_count") and not wait.get("last_refresh_at")
    assert saved["active_hop_id"] == 1  # no format or route repair hop was queued
    assert len(saved["hops"]) == 1
    assert not h.client_calls
    assert h.ledger_unchanged()


# --- E: a browser_pool wait is a waiting hop too ----------------------------------------------


def _to_pool_wait(h: Harness) -> None:
    state = h.store.load(h.path)
    state["waiting"] = {
        "reason": "browser_pool", "since": datetime.now(timezone.utc).isoformat(),
        "waiting_on": [], "stopped": [], "missing": [],
        "resume_status": "RUNNING", "resume_column": state["kanban_column"],
        "resume_action": state["active_action"],
    }
    state.update(status="WAITING", kanban_column="WAITING", active_action="waiting_browser_capacity",
                 waiting_code="browser_pool", waiting_reason="pool")
    h.store.save(h.path, state)


def test_pool_wait_ends_and_gets_dom_tick_when_endpoint_is_usable_on_slow_cycles(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    _to_pool_wait(h)

    saved = h.run()

    assert saved["status"] == "RUNNING"
    assert (saved.get("waiting") or {}).get("reason") is None
    assert h.counts["_dispatch_browser_provider"] == CYCLES
    assert h.counts["_poll_running_report_result"] == CYCLES
    assert h.counts["_observe_due_report"] == 0
    assert h.ledger_unchanged()
    assert not h.client_calls


def test_pool_wait_with_unusable_endpoint_keeps_report_poll_without_dispatch(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    _to_pool_wait(h)

    saved = h.run(partition=True)

    assert saved["status"] == "WAITING"
    assert saved["waiting"]["reason"] == "browser_pool"
    assert h.counts["_dispatch_browser_provider"] == 0
    assert h.counts["advance"] == 0
    assert h.counts["_observe_due_report"] >= CYCLES - 1
    assert h.ledger_unchanged()


@pytest.mark.parametrize("with_report", [True, False], ids=["exact-report", "no-report"])
def test_single_context_pool_wait_polls_report_without_advance(tmp_path, monkeypatch, with_report):
    h = Harness(tmp_path, monkeypatch)
    _to_pool_wait(h)
    before = h.store.load(h.path)
    accepted = _active_hop(before)
    ledger = worker_module.RequestLedger(h.ledger_path).peek(accepted["request_id"])
    assert ledger.status is worker_module.RequestStatus.SENT
    assert ledger.attempts == h.receipt.attempts == 1
    assert before["endpoint_pinned"]
    if with_report:
        report = _write_report(h, tmp_path)
        verified = h.worker._read_completed_report_result(before, accepted)
        assert verified is not None and verified[0].route == "DEV"
        assert verified[1].path == report.relative_to(tmp_path).as_posix()
    h._count("_read_completed_report_result")

    class NoBrowserActions:
        def __getattr__(self, name):
            h.client_calls[name] += 1
            pytest.fail(f"Unexpected browser action: {name}")

    def reject_network(*_args, **_kwargs):
        h.client_calls["network"] += 1
        pytest.fail("Unexpected network access")

    async def run():
        # Patch after creating the event loop, which uses a local wakeup socket.
        monkeypatch.setattr(socket, "getaddrinfo", reject_network)
        monkeypatch.setattr(socket.socket, "connect", reject_network)
        monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
        return await h.run_single(cycles)

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda _ctx, _cfg: NoBrowserActions())
    cycles = 1 if with_report else CYCLES
    saved = asyncio.run(run())

    if with_report:
        assert saved["hops"][0]["state"] == "routed"
        assert saved["route_timeline"][-1]["kind"] == "report_route_recovered"
        assert _active_hop(saved)["target_role"] == "DEV"
        assert _active_hop(saved)["state"] == "pre_send"
        assert _active_hop(saved)["receipt"] is None
    else:
        assert (saved["status"], saved["waiting"]["reason"]) == ("WAITING", "browser_pool")
        assert saved["hops"][0]["state"] == "waiting"
    assert h.counts["_observe_due_report"] == cycles
    assert h.counts["_read_completed_report_result"] == cycles
    assert h.counts["advance"] == 0
    assert h.counts["_dispatch_browser_provider"] == 0
    assert not h.client_calls
    assert saved["hops"][0]["receipt"] == accepted["receipt"]
    assert saved["endpoint_pinned"] and saved["browser_endpoint_id"] == before["browser_endpoint_id"]
    assert h.ledger_unchanged()


# --- E2: an endpoint is selected but has no browser context ----------------------------------


@pytest.mark.parametrize("pool_wait", [False, True], ids=["running", "pool-wait"])
def test_selected_endpoint_without_context_keeps_report_poll_without_dispatch(
    tmp_path, monkeypatch, pool_wait
):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    if pool_wait:
        _to_pool_wait(h)
    pinned_endpoint = h.store.load(h.path)["browser_endpoint_id"]

    saved = h.run(drop_contexts=True)

    assert h.selected_endpoints == [pinned_endpoint] * CYCLES
    assert h.counts["advance"] == 0
    assert h.counts["_dispatch_browser_provider"] == 0
    assert h.counts["_observe_due_report"] == CYCLES
    assert (saved["status"], saved["waiting"]["reason"]) == (
        ("WAITING", "browser_pool") if pool_wait else ("RUNNING", None)
    )
    assert h.ledger_unchanged()
    assert not h.client_calls


# --- F: a queued control is never starved by the report-only path -----------------------------


def test_queued_resume_control_on_held_task_is_not_starved_by_report_only_path(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, snapshot_factory=_responding)
    state = h.store.load(h.path)
    state["status"] = "BLOCKED"
    state["block_code"] = "operator_test_block"
    h.store.save(h.path, state)
    manifest = json.loads(h.path.read_text(encoding="utf-8"))
    manifest["blocked_at"] = (datetime.now(timezone.utc) - timedelta(seconds=200)).isoformat()
    h.path.write_text(json.dumps(manifest), encoding="utf-8")
    h.store.request_control(h.path, "resume", reason="operator resume")
    queued = h.store.load(h.path)
    assert any(c.get("action") == "resume" and c.get("status") == "requested" for c in queued["controls"])
    assert held_report_check_due(queued)

    async def main():
        pool = await _pool(h.store)
        try:
            await h.worker.run_once_pool(pool)
        finally:
            await pool.close()

    asyncio.run(main())

    assert h.counts["advance"] >= 1
    assert h.counts["_observe_due_report"] == 0
    saved = h.store.load(h.path)
    assert not any(c.get("action") == "resume" and c.get("status") == "requested" for c in saved["controls"])


def held_report_check_due(state) -> bool:
    check = registry_module.held_report_check(state, datetime.now(timezone.utc).timestamp())
    return check is not None and check[1] <= datetime.now(timezone.utc).timestamp()
