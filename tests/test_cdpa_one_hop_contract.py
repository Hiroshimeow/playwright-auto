"""Offline one-hop CDPA contract for a SOLO PLAN task in TEMPORARY mode.

Drives the real worker state machine (_pre_send -> _sending -> response/report
path -> DONE) against a controlled fake browser client. No browser, network or
CDPA process is involved.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker, _active_hop
from playwright_auto.chatgpt_models import ChatGPTState, MessageSnapshot, PageBinding
from playwright_auto.durable import RequestLedger, RequestStatus

from test_cdpa_temporary_workflow import TemporaryWorkflowActions, _TemporaryPage
from test_cdpa_worker import FakeActions, RecordingCDPASendActions, RecordingCDPASendClient, setup_task


class _CrashAfterAcceptedSend(RuntimeError):
    """Simulated process death after the ledger recorded SENT, before manifest save."""


class _CrashingSendClient(RecordingCDPASendClient):
    """Real fake Send, then dies before the worker can persist the hop as sent."""

    async def send(self, text, **kwargs):
        receipt = await super().send(text, **kwargs)
        # DurableSendBlock writes SENT right after send() returns; the worker
        # then reads the page. Dying on that read leaves ledger SENT + stale manifest.
        self.assert_ownership = self._die
        return receipt

    async def _die(self):
        raise _CrashAfterAcceptedSend("process died after accepted Send")


def _solo_plan_task(tmp_path: Path):
    _config, store, state, worker = setup_task(
        tmp_path, task_id="one-hop", roles=("PLAN",), conversation_mode="temporary",
        workflow_mode="solo",
    )
    worker.config = replace(worker.config, response_stream_status_terminal_settle_seconds=0.0)
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, TemporaryWorkflowActions()))
    return store, state, worker, hop


def _solo_client(state, hop, cls=RecordingCDPASendClient):
    """Fake client bound like the real adapter: binding role is the physical role."""
    client = cls(task_id=state["task_id"], team=state["team"])
    client.binding = PageBinding("page-PLAN", hop["physical_role"])
    client.page = _TemporaryPage()  # same temporary document token the generation was created with
    client.current = replace(client.current, page_role=hop["physical_role"])
    return client


def _restart(worker: CDPAWorker, manifest_path: str):
    store = TaskStore(worker.config)
    return store, CDPAWorker(worker.config, store=store), store.load(manifest_path)


def _write_report(tmp_path: Path, hop) -> None:
    expected = hop["expected_report_path"]
    footer = json.dumps({"route": "DONE", "handoff": expected})
    key = hop["report_result"]["key"]
    (tmp_path / expected).write_text(f"# Finished\n\nCDPA-RESULT {key}: {footer}\n", encoding="utf-8")


def _finish_with_report(tmp_path: Path, worker, state, hop, client) -> None:
    worker.role_controller.policy = replace(worker.role_controller.policy, response_stable_seconds=0)
    now = datetime.now(timezone.utc)
    assistant = MessageSnapshot("assistant", "answer-id", "answer-turn", "", ("copy",))
    hop["wait"]["empty_terminal_seen"] = {
        "identity": [assistant.message_id, assistant.turn_id],
        "since": (now - timedelta(seconds=10)).isoformat(),
    }
    # checked_at throttles the active report poll (_poll_running_report_result). Setting it to
    # now routes the controller onto the empty-terminal report-contract path, which reads the
    # report file before any response repair.
    hop["report_result"]["checked_at"] = now.isoformat()
    _write_report(tmp_path, hop)
    snapshot = replace(
        client.current, state=ChatGPTState.NEW_CHAT,
        url="https://chatgpt.com/c/exact?temporary-chat=true",
        messages=(*client.current.messages, assistant),
    )
    client.current = snapshot
    acquired = SimpleNamespace(client=client, page_id=snapshot.page_id)
    decision = asyncio.run(worker.role_controller.run(worker, state, hop, acquired, FakeActions(), snapshot=snapshot))
    assert decision.reason == "verified_report_result"


def _restart_client(state, hop, first):
    """Fresh page after restart: shows the already accepted user message; shares the Send log."""
    client = _solo_client(state, hop)
    client.send_calls = first.send_calls
    user = MessageSnapshot("user", "u1", "t1", hop["prompt"], ())
    client.current = replace(client.current, messages=(user,), state=ChatGPTState.RESPONDING)
    return client


def _ledger_records(hop) -> dict:
    return json.loads(Path(hop["ledger_path"]).read_text(encoding="utf-8"))["records"]


def _assert_single_accepted_request(hop, client) -> None:
    records = _ledger_records(hop)
    assert list(records) == [hop["request_id"]]
    record = records[hop["request_id"]]
    assert record["status"] in {RequestStatus.SENT.value, RequestStatus.COMPLETED.value}
    assert record["attempts"] == 1
    assert client.send_calls == [hop["prompt"]]


def _reload_done(worker, manifest_path):
    _store, _worker, disk = _restart(worker, manifest_path)
    assert disk["status"] == "DONE" and disk["terminal_state"] == "DONE"
    assert len(disk["hops"]) == 1
    assert {h["kind"] for h in disk["hops"]} == {"task"}  # no route/report repair or execution recovery
    return disk


def test_one_hop_send_report_done_is_exactly_once_and_durable(tmp_path: Path, monkeypatch):
    store, state, worker, hop = _solo_plan_task(tmp_path)
    path = state["manifest_path"]
    client = _solo_client(state, hop)

    asyncio.run(worker._sending(state, hop, RecordingCDPASendActions(client)))
    receipt = dict(hop["receipt"])
    _finish_with_report(tmp_path, worker, state, hop, client)
    store.save(path, state)

    assert receipt["attempts"] == 1
    _assert_single_accepted_request(hop, client)
    record = _ledger_records(hop)[hop["request_id"]]
    assert record["receipt"] == receipt  # durable acceptance proof matches the hop receipt
    # Solo tasks have no Gate C writer attempt; acceptance is the ledger SENT receipt.
    worker.runtime_db.ensure_schema()
    assert worker.runtime_db.get_command_by_idempotency_key(f"browser-send:{hop['request_id']}") is None
    expected = hop["expected_report_path"]
    report_bytes = (tmp_path / expected).read_bytes()
    assert report_bytes.decode().rstrip().endswith(
        f'CDPA-RESULT {hop["report_result"]["key"]}: {json.dumps({"route": "DONE", "handoff": expected})}'
    )
    assert [(r["path"], r["sha256"]) for r in state["reports"]] == [
        (expected, hashlib.sha256(report_bytes).hexdigest())
    ]
    disk = _reload_done(worker, path)
    assert disk["reports"] == state["reports"]

    # A further scheduler step on the finished manifest must have no effects.
    _store, restarted, _disk = _restart(worker, path)
    calls: list[str] = []
    for name in ("_pre_send", "_sending", "_waiting"):
        def _spy(*args, _original=getattr(restarted, name), _name=name, **kwargs):
            calls.append(_name)
            return _original(*args, **kwargs)
        monkeypatch.setattr(restarted, name, _spy)
    manifest_before = Path(path).read_bytes()
    ledger_before = Path(hop["ledger_path"]).read_bytes()
    asyncio.run(restarted.advance(
        path, SimpleNamespace(pages=[]), scheduling_tasks=[_disk], endpoint_id=_disk["browser_endpoint_id"],
    ))
    assert calls == []
    assert Path(path).read_bytes() == manifest_before
    assert Path(hop["ledger_path"]).read_bytes() == ledger_before
    _assert_single_accepted_request(hop, client)
    _reload_done(worker, path)


def test_crash_after_accepted_send_restart_reconciles_without_replay(tmp_path: Path):
    store, state, worker, hop = _solo_plan_task(tmp_path)
    path = state["manifest_path"]
    store.save(path, state)  # the last durable manifest: hop still "sending"
    crashing = _solo_client(state, hop, _CrashingSendClient)

    with pytest.raises(_CrashAfterAcceptedSend):
        asyncio.run(worker._sending(state, hop, RecordingCDPASendActions(crashing)))

    # Ledger is durable (SENT) while the manifest is stale.
    _assert_single_accepted_request(hop, crashing)
    store2, restarted, disk = _restart(worker, path)
    stale_hop = _active_hop(disk)
    assert stale_hop["state"] == "sending" and not stale_hop.get("receipt")

    # Restart: the normal Send handler adopts the durable SENT record. No Resume is needed.
    receipt_at_crash = _ledger_records(hop)[hop["request_id"]]["receipt"]
    page = _restart_client(disk, stale_hop, crashing)
    asyncio.run(restarted._sending(disk, _active_hop(disk), RecordingCDPASendActions(page)))
    disk = store2.save(path, disk)
    resumed = _active_hop(disk)
    assert (resumed["state"], resumed["request_id"]) == ("sent", hop["request_id"])
    assert len(disk["hops"]) == 1 and disk["status"] == "RUNNING"
    _assert_single_accepted_request(resumed, crashing)
    assert _ledger_records(resumed)[resumed["request_id"]]["receipt"] == receipt_at_crash  # no provenance rewrite

    _finish_with_report(tmp_path, restarted, disk, resumed, page)
    store2.save(path, disk)

    _assert_single_accepted_request(resumed, crashing)
    _reload_done(worker, path)
