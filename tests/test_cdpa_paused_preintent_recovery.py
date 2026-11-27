from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from playwright_auto import cdpa_worker as worker_module
from playwright_auto import chatgpt_history_tail as tail_module
from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_commands import command_snapshot
from playwright_auto.cdpa_conversations import ConversationWriterLease
from playwright_auto.chatgpt import ChatGPTState, MessageSnapshot, PageBinding, prompt_digest
from playwright_auto.durable import RequestLedger, RequestStatus
from native_history_tail_fixture import native_tail_for
from test_cdpa_worker import _prepare_sent_waiting_task, ready_client


SAVED_URL = "https://chatgpt.com/c/50b179f2-9671-44e3-8497-10905bf3903c"
OTHER_URL = "https://chatgpt.com/c/91adfa5e-2e2f-4120-835d-fc98240f6a93"


def recovery(tmp_path, monkeypatch, *, paused_state="pre_send", writer_state="active"):
    repository = tmp_path / "product-worktree"
    repository.mkdir()
    store, state, worker, path, previous, receipt, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-paused-preintent", conversation_mode="persistent", repository=repository,
    )
    worker.config = replace(worker.config, workspace_timeout_seconds=1.0)
    # Rebuild this synthetic one-row fixture through the real ledger owner so
    # its immutable source context has the same fields as production.
    ledger_path = Path(previous["ledger_path"])
    assert len(json.loads(ledger_path.read_text())["records"]) == 1
    ledger_path.unlink()
    def accept_exact(item, accepted_receipt):
        ledger = RequestLedger(item["ledger_path"])
        ledger.begin(role=item["physical_role"], prompt=accepted_receipt.prompt,
                     request_id=item["request_id"], render_request_marker=False,
                     source_context=dict(task_id=state["task_id"], team=state["team"],
                                         hop_id=item["hop_id"], manifest=str(path)))
        ledger.update(item["request_id"], status=RequestStatus.SENDING, attempts=1,
                      binding=accepted_receipt.binding, baseline=accepted_receipt.baseline)
        ledger.update(item["request_id"], status=RequestStatus.SENT, accepted_at=1.0,
                      receipt=accepted_receipt.to_dict())
    accept_exact(previous, receipt)
    endpoint = state["browser_endpoint_id"]
    cdp, physical = worker._gate_c_endpoint_evidence(endpoint)
    identity = {"value": (cdp, physical)}
    monkeypatch.setattr(worker, "_gate_c_endpoint_evidence", lambda _id: identity["value"])
    writer = ConversationWriterLease(worker.runtime_db)
    bid = "paused-plan-writer"
    page_id = receipt.binding.page_id
    writer.bind(
        binding_id=bid, provider_id="chatgpt_web", task_id=state["task_id"], role_key="PLAN",
        endpoint_id=endpoint, endpoint_cdp_url=cdp, physical_browser_id=physical,
        page_target_identity=page_id, conversation_url="https://chatgpt.com/",
        temporary_chat=False, temporary_document_id=None, verified_new_chat=True,
    )
    first_lease = writer.acquire(bid)
    for number in range(22):
        older, _ = writer.record_send_intent(
            first_lease, idempotency_key=f"browser-send:older-accepted-{number}",
            text=f"historical accepted prompt {number}", baseline_last_user_message_id=None,
            baseline_user_turn_count=number,
        )
        writer.transition_attempt(older["attempt_id"], "accepted")
    writer.rekey(bid, SAVED_URL)
    writer.finish_turn(bid, assistant_terminal=True, turn_committed=True)
    accepted, _ = writer.record_send_intent(
        writer.acquire(bid), idempotency_key=f"browser-send:{previous['request_id']}",
        text=receipt.prompt, baseline_last_user_message_id=None, baseline_user_turn_count=22,
    )
    writer.transition_attempt(accepted["attempt_id"], "accepted")
    assert writer.get_binding(bid)["lease_epoch"] == 2
    if writer_state == "idle":
        writer.finish_turn(bid, assistant_terminal=True, turn_committed=True)
    role = state["roles"]["PLAN"]
    role.update(page_id=page_id, page_url=SAVED_URL, conversation_generation=1,
                conversation_binding_id=bid, attachments_uploaded_generation=None)
    previous.update(state="routed", conversation_url=SAVED_URL, conversation_generation=1,
                    conversation_binding_id=bid)
    previous.update(route="DEV")
    parent = worker._append_hop(state, source_role="PLAN", target_role="DEV", handoff="previous report")
    report_relative = worker._expected_workflow_report(state, parent)
    report = repository / report_relative
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_bytes(b"Accepted parent report; ROUTE: PLAN\n")
    parent_prompt = "accepted parent DEV prompt"
    parent_receipt = replace(receipt, prompt=parent_prompt, prompt_sha256=prompt_digest(parent_prompt),
                             binding=PageBinding("parent-dev-page", parent["physical_role"]),
                             user_message_id="parent-native-user", user_turn_id="parent-native-turn")
    parent.update(state="routed", route="PLAN", prompt=parent_prompt, prompt_sha256=worker_module._sha(parent_prompt),
                  receipt=parent_receipt.to_dict(), report_path=report_relative, expected_report_path=report_relative,
                  report_sha256=worker_module.hashlib.sha256(report.read_bytes()).hexdigest(), report_size=report.stat().st_size)
    accept_exact(parent, parent_receipt)
    hop = worker._append_hop(state, source_role="DEV", target_role="PLAN", handoff=report_relative)
    hop.update(state="sending", prompt="next substantive prompt", prompt_sha256=worker_module._sha("next substantive prompt"),
               browser_endpoint_id=endpoint, conversation_generation=1, errors=[])
    hop["expected_report_path"] = worker._expected_workflow_report(state, hop)
    worker._prepare_report_result(state, hop, hop["expected_report_path"])
    hop["timestamps"] = {"created_at": "2026-11-27T13:42:53+00:00", "sending_at": "2026-11-27T13:46:25+00:00"}
    state.update(status="RUNNING", active_role="PLAN", active_hop_id=hop["hop_id"], active_action="send")
    snapshot = command_snapshot(state, role="PLAN")
    snapshot.update(hop_state=paused_state, updated_at="2026-11-27T13:43:03+00:00")
    pause = {
        "control_id": 21, "action": "pause", "origin": "operator", "role": "PLAN",
        "status": "applied", "command_state": "APPLIED", "confirmed": True,
        "requested_at": "2026-11-27T13:46:06+00:00", "applied_at": "2026-11-27T13:46:38+00:00",
        "command": {"command_id": "pause-command", "action": "pause", "origin": "operator",
                    "task_id": state["task_id"], "team": state["team"], "role": "PLAN", "snapshot": snapshot},
        "result": {"action": "pause", "outcome": "applied", "postcondition": "task_paused"},
    }
    if paused_state == "sending":
        pause["requested_at"] = "2026-11-27T13:46:30+00:00"
        snapshot["updated_at"] = "2026-11-27T13:46:25+00:00"
    control = {"control_id": 22, "action": "resume", "origin": "operator", "role": "PLAN", "status": "recovering",
               "requested_at": "2026-11-27T13:46:59+00:00", "result": {"before": {**snapshot, "status": "PAUSED", "hop_state": "sending"}}}
    state.update(status="PAUSED", controls=[pause, control])
    # Real saved task and durable parent; only the current request has no ledger row.
    path.write_bytes((json.dumps(state, ensure_ascii=False, sort_keys=True)+"\n").encode())
    client = ready_client(state, "PLAN")
    exact = replace(
        asyncio.run(client.assert_ownership()), url=SAVED_URL,
        session_id=SAVED_URL.rsplit("/", 1)[-1], state=ChatGPTState.WAITING_PROMPT,
        messages=(MessageSnapshot("user", receipt.user_message_id, receipt.user_turn_id, receipt.prompt, ()),),
    )
    observation = {
        "endpoint_id": endpoint, "endpoint_cdp_url": cdp, "physical_browser_id": physical,
        "target_id": "exact-native-target", "observed_at": 1.0, "document_ready_state": "complete",
        "storage_readable": True, "provider_challenge": False,
        "snapshot": exact.to_dict(), "history_tail": native_tail_for(exact.to_dict()),
    }
    target = {"targetId": "exact-native-target", "type": "page", "url": SAVED_URL}
    session = SimpleNamespace(send=AsyncMock(side_effect=lambda *a, **k: {"targetInfo": dict(target)}), detach=AsyncMock())
    page = SimpleNamespace(url=SAVED_URL, is_closed=lambda: False,
                           context=SimpleNamespace(new_cdp_session=AsyncMock(return_value=session)),
                           goto=AsyncMock(), reload=AsyncMock(), close=AsyncMock())
    client.page = page
    client.send = AsyncMock()
    client.set_composer_text = AsyncMock()
    client.wait_until_clean_ready = AsyncMock()
    client.snapshot = AsyncMock(return_value=exact)
    acquired = AcquiredRole(client=client, page_id=page_id, url=SAVED_URL, created=False, new_chat=False)
    actions = SimpleNamespace(locate_owned=AsyncMock(return_value=acquired), reopen=AsyncMock(),
                              acquire=AsyncMock(), fresh_chat=AsyncMock(), restart=AsyncMock(), close_team=AsyncMock())
    worker._acquire_endpoint_admission = AsyncMock()
    collector = AsyncMock(return_value=observation)
    monkeypatch.setattr(tail_module, "collect_stopped_writer_observation", collector)
    restore = Mock()
    original_restore = ConversationWriterLease.restore_persistent_writer
    def spy_restore(self, *a, **kw):
        restore(*a, **kw)
        return original_restore(self, *a, **kw)
    monkeypatch.setattr(ConversationWriterLease, "restore_persistent_writer", spy_restore)
    validate = Mock()
    owner_phase = {"before": None, "after": None}
    original_validate = getattr(ConversationWriterLease, "validate_paused_preintent_writer", None)
    if original_validate is not None:
        def spy_validate(self, *a, **kw):
            validate(*a, **kw)
            if validate.call_count == 2 and owner_phase["before"] is not None:
                owner_phase["before"]()
            result = original_validate(self, *a, **kw)
            if validate.call_count == 2 and owner_phase["after"] is not None:
                owner_phase["after"]()
            return result
        monkeypatch.setattr(ConversationWriterLease, "validate_paused_preintent_writer", spy_validate)
    return SimpleNamespace(**locals())


def owner_payload(f):
    with f.worker.runtime_db.connection() as connection:
        row = connection.execute("SELECT version,payload_json FROM runtime_snapshot WHERE name='conversation_runtime'").fetchone()
        return row["version"], row["payload_json"]


def invoke(f):
    asyncio.run(f.worker._recover_resume_control(f.state, f.control, f.actions))


def assert_no_browser_mutation(f):
    for name in ["reopen", "acquire", "fresh_chat", "restart", "close_team"]:
        getattr(f.actions, name).assert_not_awaited()
    for method in [f.client.send, f.client.set_composer_text, f.client.wait_until_clean_ready,
                   f.page.goto, f.page.reload, f.page.close]:
        method.assert_not_awaited()


@pytest.mark.parametrize("paused_state", ["pre_send", "sending"])
@pytest.mark.parametrize("writer_state", ["active", "idle"])
def test_applied_pause_rearms_same_pristine_handoff_only_after_exact_tail(tmp_path, monkeypatch, paused_state, writer_state):
    f = recovery(tmp_path, monkeypatch, paused_state=paused_state, writer_state=writer_state)
    owner_before = owner_payload(f)
    parent = copy.deepcopy(f.previous)
    ledger = Path(f.hop["ledger_path"])
    ledger_before = ledger.read_bytes()
    attempt_before = f.worker.runtime_db.get_command(f.accepted["attempt_id"])
    invoke(f)
    assert f.state["status"] == "RUNNING", f.control.get("result", {}).get("reason")
    assert f.control["status"] == "applied"
    assert f.control["result"]["action"] == "observe_paused_preintent"
    assert f.control["result"]["postcondition"] == "paused_preintent_verified"
    assert f.hop["state"] == "sending" and f.hop.get("send_attempt_id") is None
    assert f.state["active_hop_id"] == f.hop["hop_id"] and len(f.state["hops"]) == 3
    assert f.role["conversation_binding_id"] == f.bid
    assert f.writer.get_binding(f.bid)["binding_status"] == writer_state
    assert owner_payload(f) == owner_before
    assert f.validate.call_count == 2
    assert len(f.writer.stopped_writer_maintenance_evidence()["attempts_by_binding"][f.bid]) == 23
    assert f.collector.await_count == 1 and f.actions.locate_owned.await_count == 1
    assert f.restore.call_count == 0 and f.previous == parent
    assert ledger.read_bytes() == ledger_before
    assert f.worker.runtime_db.get_command(f.accepted["attempt_id"]) == attempt_before
    assert RequestLedger(ledger).peek(f.hop["request_id"]) is None
    assert not f.worker._gate_c_has_send_intent(f.hop)
    assert_no_browser_mutation(f)


@pytest.mark.parametrize("change", [
    "no_pause", "pause_not_applied", "pause_role_origin", "command_origin", "command_task", "snapshot_request",
    "snapshot_hop", "snapshot_role", "snapshot_generation", "snapshot_page", "snapshot_canonical", "snapshot_handoff",
    "snapshot_receipt", "sending_after_pause", "missing_sending_time", "prior_not_routed", "prior_binding",
    "receipt_present", "accepted_timestamp", "attachment_generation", "gate_intent", "ledger_alias",
    "parent_missing", "parent_route", "parent_handoff", "parent_receipt", "parent_report_changed",
    "parent_escape", "parent_file_missing", "contract_key", "contract_path", "contract_prior", "contract_accepted",
])
def test_pause_does_not_authorize_unknown_or_crossed_handoff(tmp_path, monkeypatch, change):
    f = recovery(tmp_path, monkeypatch)
    p, s = f.pause, f.pause["command"]["snapshot"]
    if change == "no_pause": f.state["controls"].remove(p)
    elif change == "pause_not_applied": p["status"] = "pending"
    elif change == "pause_role_origin": p["origin"] = "role"
    elif change == "command_origin": p["command"]["origin"] = "role"
    elif change == "command_task": p["command"]["task_id"] = "other"
    elif change.startswith("snapshot_"):
        key = {"request": "active_request_id", "hop": "active_hop_id", "role": "active_role",
               "generation": "conversation_generation", "page": "page_id", "canonical": "conversation_id",
               "handoff": "handoff_sha256", "receipt": "receipt_sha256"}[change[9:]]
        s[key] = "different"
    elif change == "sending_after_pause": f.hop["timestamps"]["sending_at"] = "2026-11-27T13:47:00+00:00"
    elif change == "missing_sending_time": f.hop["timestamps"].pop("sending_at")
    elif change == "prior_not_routed": f.previous["state"] = "waiting"
    elif change == "prior_binding": f.previous["conversation_binding_id"] = "foreign"
    elif change == "parent_missing": f.hop["parent_hop_id"] = 999
    elif change == "parent_route": f.parent["route"] = "TEST"
    elif change == "parent_handoff": f.hop["handoff"] = "unrelated handoff"
    elif change == "parent_receipt": f.parent["receipt"] = None
    elif change == "parent_report_changed": f.report.write_bytes(b"changed report")
    elif change == "parent_escape":
        f.parent["report_path"] = f.parent["expected_report_path"] = f.hop["handoff"] = "../escaped-report.md"
        s["handoff_sha256"] = worker_module._sha(f.hop["handoff"])
    elif change == "parent_file_missing": f.report.unlink()
    elif change == "contract_key": f.hop["report_result"]["key"] = "different"
    elif change == "contract_path": f.hop["expected_report_path"] = "wrong/report.md"
    elif change == "contract_prior": f.hop["report_result"]["prior_sha256"] = "existing-report"
    elif change == "contract_accepted": f.hop["report_result"]["checked_at"] = "2026-11-27T13:46:25+00:00"
    elif change == "receipt_present": f.hop["receipt"] = copy.deepcopy(f.receipt.to_dict())
    elif change == "accepted_timestamp": f.hop["timestamps"]["sent_at"] = "2026-11-27T13:46:26+00:00"
    elif change == "attachment_generation": f.role["attachments_uploaded_generation"] = 1
    elif change == "gate_intent":
        f.writer.record_send_intent(f.writer.acquire(f.bid), idempotency_key=f"browser-send:{f.hop['request_id']}",
                                  text=f.hop["prompt"], baseline_last_user_message_id=f.receipt.user_message_id,
                                  baseline_user_turn_count=1)
    elif change == "ledger_alias":
        raw = json.loads(Path(f.hop["ledger_path"]).read_text())
        raw["records"][f.previous["request_id"]]["source_context"]["hop_id"] = f.hop["hop_id"]
        Path(f.hop["ledger_path"]).write_text(json.dumps(raw))
        RequestLedger(f.hop["ledger_path"]).get(f.previous["request_id"])
    before = Path(f.hop["ledger_path"]).read_bytes()
    invoke(f)
    assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert f.restore.call_count == 0 and f.collector.await_count == 0
    assert Path(f.hop["ledger_path"]).read_bytes() == before
    assert_no_browser_mutation(f)


@pytest.mark.parametrize("change", [
    "newer_user", "prefix_text", "turn_id", "missing_tail", "old_window_tail", "loading", "draft", "attachment",
    "responding", "transport", "login", "challenge", "composer", "dialog", "foreign_task", "foreign_role",
    "foreign_page", "wrong_url", "missing_page", "physical_browser",
])
def test_exact_pause_still_requires_latest_idle_native_transcript(tmp_path, monkeypatch, change):
    f = recovery(tmp_path, monkeypatch)
    s, tail = f.observation["snapshot"], f.observation["history_tail"]
    if change == "newer_user": s["messages"].append({**s["messages"][-1], "message_id": "new-user", "text": "operator input"})
    elif change == "prefix_text": s["messages"][-1]["text"] = s["messages"][-1]["text"][:30]
    elif change == "turn_id": s["messages"][-1]["turn_id"] = "other-turn"
    elif change == "missing_tail": f.observation["history_tail"] = {}
    elif change == "old_window_tail": tail["geometry"]["list"]["bottom"] -= 400
    elif change == "loading": tail["loaders"] = [{"kind": "unknown"}]
    elif change == "draft": s["composer_text"] = "private draft"
    elif change == "attachment": s["attachment_markers"] = ["private-file.txt"]
    elif change == "responding": s["stop_visible"] = True
    elif change == "transport": s["response_projection_active"] = True
    elif change == "login": s["requires_login"] = True
    elif change == "challenge": f.observation["provider_challenge"] = True
    elif change == "composer": s["composer_editable"] = False
    elif change == "dialog": s["blocking_dialogs"] = ["dialog"]
    elif change.startswith("foreign_"): s[{"task": "page_task_id", "role": "page_role", "page": "page_id"}[change[8:]]] = "foreign"
    elif change == "wrong_url": f.page.url = OTHER_URL
    elif change == "missing_page": f.actions.locate_owned.return_value = None
    elif change == "physical_browser": f.identity["value"] = (f.cdp, "foreign-browser")
    before = Path(f.hop["ledger_path"]).read_bytes()
    parent = copy.deepcopy(f.previous)
    invoke(f)
    assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert f.restore.call_count == 0
    if change not in {"wrong_url", "missing_page", "physical_browser"}:
        assert f.collector.await_count == 1
    assert f.previous == parent and Path(f.hop["ledger_path"]).read_bytes() == before
    assert_no_browser_mutation(f)


@pytest.mark.parametrize("change", ["task", "role", "pause", "ledger", "gate_intent", "physical", "page_url", "target", "manifest"])
def test_proof_is_rechecked_after_await_before_writer_restore(tmp_path, monkeypatch, change):
    f = recovery(tmp_path, monkeypatch)
    async def observe(*args, **kwargs):
        if change == "task": f.state["active_hop_id"] += 1
        elif change == "role": f.role["page_url"] = OTHER_URL
        elif change == "pause": f.pause["command"]["snapshot"]["handoff_sha256"] = "changed"
        elif change == "ledger":
            raw = json.loads(Path(f.hop["ledger_path"]).read_text())
            raw["records"][f.previous["request_id"]]["source_context"]["hop_id"] = f.hop["hop_id"]
            Path(f.hop["ledger_path"]).write_text(json.dumps(raw))
        elif change == "gate_intent":
            f.writer.record_send_intent(f.writer.acquire(f.bid), idempotency_key=f"browser-send:{f.hop['request_id']}",
                                      text=f.hop["prompt"], baseline_last_user_message_id=f.receipt.user_message_id,
                                      baseline_user_turn_count=1)
        elif change == "physical": f.identity["value"] = (f.cdp, "changed-browser")
        elif change == "page_url": f.page.url = OTHER_URL
        elif change == "target": f.target["targetId"] = "changed-target"
        elif change == "manifest": f.path.write_bytes(f.path.read_bytes()+b"\n")
        return f.observation
    f.collector.side_effect = observe
    invoke(f)
    assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert f.collector.await_count == 1 and f.restore.call_count == 0
    assert RequestLedger(f.hop["ledger_path"]).peek(f.hop["request_id"]) is None
    assert_no_browser_mutation(f)


@pytest.mark.parametrize("mode", ["timeout", "late_return", "cancel"])
def test_paused_proof_is_bounded_and_cancellation_does_not_restore(tmp_path, monkeypatch, mode):
    f = recovery(tmp_path, monkeypatch)
    f.worker.config = replace(f.worker.config, workspace_timeout_seconds=0.1)
    clock = {"now": 0.0}
    if mode == "late_return": monkeypatch.setattr(worker_module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    async def observe(*args, **kwargs):
        if mode == "timeout": await asyncio.sleep(2)
        elif mode == "late_return": clock["now"] = 2.0
        else: raise asyncio.CancelledError()
        return f.observation
    f.collector.side_effect = observe
    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError): invoke(f)
    else:
        invoke(f)
        assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert f.collector.await_count == 1 and f.restore.call_count == 0
    assert_no_browser_mutation(f)


@pytest.mark.parametrize("change", ["new_terminal_attempt", "current_terminal_attempt", "foreign_lease", "epoch", "reserved", "page_claim", "quarantine", "unknown_leases"])
def test_final_owner_transaction_rejects_new_authority_or_attempts(tmp_path, monkeypatch, change):
    f = recovery(tmp_path, monkeypatch)
    captured = {}
    def mutate_before_final_validation():
        if change in {"new_terminal_attempt", "current_terminal_attempt"}:
            key = f"browser-send:{f.hop['request_id']}" if change == "current_terminal_attempt" else "browser-send:other-new-terminal"
            attempt, _ = f.writer.record_send_intent(
                f.writer.acquire(f.bid), idempotency_key=key, text="late accepted request",
                baseline_last_user_message_id=f.receipt.user_message_id, baseline_user_turn_count=23,
            )
            f.writer.transition_attempt(attempt["attempt_id"], "accepted")
        else:
            # Deliberately corrupt only this disposable owner's row to exercise
            # the transaction's fail-closed raw-authority checks.
            with f.worker.runtime_db.connection() as connection:
                row = connection.execute("SELECT version,payload_json FROM runtime_snapshot WHERE name='conversation_runtime'").fetchone()
                state = json.loads(row["payload_json"])
                binding = state["bindings"][f.bid]
                key = binding["writer_identity_key"]
                if change == "foreign_lease": state["leases"][key]["owner_binding_id"] = "foreign"
                elif change == "epoch": state["leases"][key]["lease_epoch"] += 1
                elif change == "reserved": state["leases"][key]["state"] = "reserved_async_wait"
                elif change == "page_claim":
                    page_key = next(k for k,v in state["page_claims"].items() if v == f.bid)
                    state["page_claims"][page_key] = "foreign"
                elif change == "quarantine": state["quarantine"][key] = {"reason_code": "manual_hold"}
                elif change == "unknown_leases": state["leases"] = None
                connection.execute("UPDATE runtime_snapshot SET version=?,payload_json=? WHERE name='conversation_runtime'",
                                   (row["version"]+1, json.dumps(state)))
                connection.commit()
        captured["owner"] = owner_payload(f)
    f.owner_phase["before"] = mutate_before_final_validation
    ledger_before = Path(f.hop["ledger_path"]).read_bytes()
    invoke(f)
    assert f.validate.call_count == 2
    assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert owner_payload(f) == captured["owner"]
    assert Path(f.hop["ledger_path"]).read_bytes() == ledger_before
    assert f.restore.call_count == 0
    assert_no_browser_mutation(f)


def test_owner_read_cannot_admit_after_observation_deadline(tmp_path, monkeypatch):
    f = recovery(tmp_path, monkeypatch)
    clock = {"now": 0.0}
    monkeypatch.setattr(worker_module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    f.owner_phase["after"] = lambda: clock.update(now=2.0)
    before = owner_payload(f)
    invoke(f)
    assert f.validate.call_count == 2
    assert f.state["status"] == "BLOCKED" and f.control["status"] == "recovery_required"
    assert owner_payload(f) == before and f.restore.call_count == 0
    assert_no_browser_mutation(f)


def test_pause_recovery_admission_is_owned_and_released_by_the_advancing_task(tmp_path, monkeypatch):
    f = recovery(tmp_path, monkeypatch)
    f.worker._acquire_endpoint_admission = type(f.worker)._acquire_endpoint_admission.__get__(f.worker)
    before = owner_payload(f)
    async def run():
        task = asyncio.current_task()
        try:
            await f.worker._recover_resume_control(f.state, f.control, f.actions)
            assert f.state["status"] == "RUNNING", f.control.get("result", {}).get("reason")
            assert list(f.worker._endpoint_admission_holds) == [task]
            f.worker._release_endpoint_admission()
            assert not f.worker._endpoint_admission_holds
            assert not f.worker._endpoint_admission_locks[f.endpoint].locked()
            await f.worker._acquire_endpoint_admission(f.state, "PLAN")
            assert task in f.worker._endpoint_admission_holds
        finally:
            f.worker._release_endpoint_admission()
            # Clean up disposable admission locks if an assertion fails.
            for _, lock in f.worker._endpoint_admission_holds.values():
                if lock.locked(): lock.release()
            f.worker._endpoint_admission_holds.clear()
    asyncio.run(run())
    assert owner_payload(f) == before
    assert_no_browser_mutation(f)
