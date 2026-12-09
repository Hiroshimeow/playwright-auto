from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import playwright_auto.cdpa_actions as actions_module
from playwright_auto.cdpa_actions import AcquiredRole, BranchBootstrapError, CDPATabActions
from playwright_auto.cdpa_bootstraps import BootstrapCatalog
from playwright_auto.cdpa_commands import workflow_control_eligibility
from playwright_auto.chatgpt import (
    ChatGPTPage,
    ChatGPTSnapshot,
    ChatGPTState,
    ComposerConflictError,
    PageOwnershipError,
    ManualInputPendingError,
    RateLimitBlockedError,
    MessageBaseline,
    MessageSnapshot,
    PageBinding,
    SendReceipt,
    capture_message_baseline,
    prompt_digest,
    StableMalformedResponseError,
    UnsafePageStateError,
    capture_message_baseline,
)
from playwright_auto.cdpa_runtime_db import RuntimeDB
from playwright_auto.cdpa_conversations import ConversationLeaseError, ConversationWriterLease
from playwright_auto.chatgpt_errors import ModelVerificationError
from playwright_auto.cdpa_store import utc_now
from playwright_auto.durable import RequestLedger, RequestStatus
from playwright_auto.upload import UploadReceipt, collect_file_identities

import playwright_auto.cdpa_worker as worker_module
from playwright_auto.cdpa_worker import _active_hop

from test_dashboard_api import request, start_api
from test_cdpa_stop_writer_cleanup import StopActions, stop
from test_cdpa_worker import (
    FakeActions,
    RecordingCDPASendActions,
    RecordingCDPASendClient,
    _accept_test_hop,
    _backend_graph,
    _bootstrap_graph,
    _prepare_sent_waiting_task,
    ready_client,
    setup_task,
)


def _queue_blocked_resume(store, state, *, code="response_timeout", reason="expired wait"):
    path = Path(state["manifest_path"])
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = code
    state["block_retryable"] = False
    state["block_reason"] = reason
    store.save(path, state)
    return store.request_resume(path, reason="operator resume")


def _accepted_snapshot(receipt: SendReceipt, *, response: MessageSnapshot | None = None, retry=False):
    messages = [
        MessageSnapshot(
            "user",
            str(receipt.user_message_id),
            str(receipt.user_turn_id),
            receipt.prompt,
            (),
        )
    ]
    if response is not None:
        messages.append(response)
    return SimpleNamespace(
        state=ChatGPTState.ERROR if retry else ChatGPTState.WAITING_PROMPT,
        stop_visible=False,
        retry_visible=retry,
        composer_empty=True,
        composer_text="",
        manual_input_pending=False,
        attachment_markers=(),
        send_enabled=False,
        error_texts=("Something went wrong",) if retry else (),
        blocking_dialogs=(),
        messages=tuple(messages),
        response_activity_length=0,
        response_activity_turn_id=None,
        conversation_url="https://chatgpt.com/c/exact",
        url="https://chatgpt.com/c/exact",
        page_id=receipt.binding.page_id,
        page_role=receipt.binding.role,
        page_task_id=None,
        page_team=None,
    )


@pytest.mark.parametrize(
    "mode, completion, recovery",
    [
        ("persistent", "blank", "repair"),
        ("temporary", "blank", "repair"),
        ("temporary", "blank", "repair_malformed"),
        ("persistent", "timeout", "completion_later"),
        ("persistent", "timeout", "timeout"),
        ("persistent", "timeout", "idle"),
        ("persistent", "timeout", "idle_late_report"),
        ("persistent", "timeout", "idle_late_after_send"),
        ("persistent", "timeout", "idle_prepared_draft"),
        ("persistent", "timeout", "idle_prepared_changed"),
        ("persistent", "timeout", "idle_prepared_attachment"),
        ("persistent", "timeout", "idle_prepared_original_attachment"),
        ("persistent", "timeout", "idle_draft"),
        ("persistent", "timeout", "idle_active"),
        ("persistent", "timeout", "idle_retry"),
        ("persistent", "timeout", "idle_error"),
        ("persistent", "timeout", "idle_foreign"),
        ("persistent", "timeout", "idle_duplicate"),
        ("persistent", "timeout", "idle_page_changed"),
        ("persistent", "timeout", "idle_unproven_route"),
        ("persistent", "timeout", "valid_report"),
        ("temporary", "blank", "valid_report"),
        ("temporary", "blank", "wrong_nonce"),
        ("temporary", "blank", "wrong_path"),
        ("temporary", "blank", "wrong_role"),
        ("temporary", "blank", "wrong_user"),
        ("temporary", "blank", "wrong_user_result"),
        ("persistent", "blank", "wrong_page"),
        ("persistent", "blank", "ledger_conflict"),
        ("temporary", "blank", "draft"),
        ("temporary", "blank", "budget"),
    ],
)
def test_accepted_dev_terminal_recovery_through_worker(tmp_path, monkeypatch, mode, completion, recovery):
    from test_cdpa_temporary_workflow import TemporaryWorkflowActions

    store, state, worker, path, plan, _, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-dev-terminal", conversation_mode=mode,
    )
    plan_path = plan["expected_report_path"]
    plan_result = json.dumps({"route": "DEV", "handoff": plan_path})
    (tmp_path / plan_path).write_text(
        f"# PLAN handoff\n\nCDPA-RESULT {plan['report_result']['key']}: {plan_result}\n", encoding="utf-8",
    )
    asyncio.run(worker._waiting(state, plan, None, path))
    hop = _active_hop(state)
    assert hop["target_role"] == "DEV"
    if recovery.startswith("idle"):
        hop.update(hop_id=19, turn=6, request_id=f"{state['task_id']}-hop19")
        state.update(active_hop_id=19)
        state["roles"]["DEV"]["turn"] = 6
        # Exercise idle recovery only after this accepted hop's live request
        # was seen open and later closed, not from a quiet DOM alone.
        hop["wait"]["network_open_seen_for_hop"] = True
    original_attachment_metadata = None
    if recovery == "idle_prepared_original_attachment":
        attachment = tmp_path / "original-task-context.txt"
        attachment.write_text("Original task context already retained by the role.", encoding="utf-8")
        original_attachment_metadata = [item.to_dict() for item in collect_file_identities([attachment])]
        state["attachments"] = original_attachment_metadata
        # Report-only repair must not reupload task context, even without a legacy upload marker.
        state["roles"]["DEV"]["attachments_uploaded_generation"] = None
    prepare = TemporaryWorkflowActions() if mode == "temporary" else FakeActions()
    asyncio.run(worker._pre_send(state, hop, prepare))
    receipt, _ = _accept_test_hop(state, hop)
    original_url = "https://chatgpt.com/c/dev-exact" + ("?temporary-chat=true" if mode == "temporary" else "")
    hop["conversation_url"] = original_url
    role = state["roles"]["DEV"]
    role["page_url"] = original_url
    worker._start_wait_budget_from_sent(hop)
    now = datetime.now(timezone.utc)
    if completion == "timeout":
        hop["wait"].update(
            controller_progress_at=(now - timedelta(hours=1)).isoformat(),
            deadline_at=(now - timedelta(minutes=1)).isoformat(),
        )
        if recovery == "timeout":
            # Prove a request actually ended, unlike an unobservable provider
            # that may still be computing without DOM progress.
            hop["wait"].update(
                network_open_seen_for_hop=True, timeout_refreshed=True,
            )
    original = store.save(path, state)
    request = Path(hop["ledger_path"])
    accepted = request.read_bytes()
    hop_id = hop["hop_id"]
    request_id = hop["request_id"]
    report_path = hop["expected_report_path"]
    client = ready_client(state, "DEV")
    if recovery == "timeout" or recovery.startswith("idle"):
        client.page_observation = lambda: {
            "listener_attached": True, "active_live_request_count": 0,
            "live_request_seen": True,
        }
    template = client.assert_ownership.return_value
    user = MessageSnapshot("user", receipt.user_message_id, receipt.user_turn_id, receipt.prompt, ())
    assistant = MessageSnapshot(
        "assistant", "blank-assistant", "blank-turn", "", ("copy",) if completion == "blank" else (),
    )
    snapshot = replace(template, url=original_url, messages=(user, assistant))
    reads = []
    cleanup = []
    repair_sends = []
    composer_writes = []

    async def wait_snapshot(_receipt, **_kwargs):
        reads.append(_receipt.binding.page_id)
        return snapshot

    async def assert_ownership():
        return snapshot

    async def set_text(text):
        nonlocal snapshot
        composer_writes.append(text)
        snapshot = replace(snapshot, composer_text=text)

    async def send_repair(text, *, after_send_click, max_attempts, recovery_reload, **kwargs):
        nonlocal snapshot
        assert max_attempts == 1 and not recovery_reload
        assert kwargs["expected_attachment_count"] == 0
        assert text != receipt.prompt
        repair_sends.append(text)
        after_send_click()
        repair_receipt = replace(
            receipt, prompt=text, prompt_sha256=prompt_digest(text),
            baseline=capture_message_baseline(snapshot.messages),
            user_message_id="repair-user", user_turn_id="repair-turn",
        )
        snapshot = replace(
            snapshot, composer_text="",
            messages=(*snapshot.messages, MessageSnapshot("user", "repair-user", "repair-turn", text, ())),
        )
        return repair_receipt

    async def temporary_document(_script, create):
        assert not create, "Recovery must preserve the existing Temporary document"
        return role.get("temporary_document_id")

    client.wait_snapshot = wait_snapshot
    client.assert_ownership = assert_ownership
    client.binding = receipt.binding
    client.set_text = set_text
    client.send = send_repair
    client.page = SimpleNamespace(evaluate=temporary_document)
    acquired = AcquiredRole(client, receipt.binding.page_id, original_url, False, False)

    class Actions:
        async def locate_owned(self, _state, target):
            assert target == "DEV"
            return acquired

        async def preflight_team(self, *_args):
            cleanup.append("preflight")
            return []

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())
    monkeypatch.setattr(worker.role_controller, "policy", replace(worker.role_controller.policy, response_stable_seconds=0))
    browser = SimpleNamespace(pages=[])
    if completion == "timeout":
        # This matrix verifies recovery of historical BLOCKED tasks. Current
        # timeout policy queues repair without creating such a block.
        legacy = store.load(path)
        _active_hop(legacy)["wait"]["controller_reason"] = "response_terminal_missing"
        legacy.update(
            status="BLOCKED", kanban_column="BLOCKED", active_action="blocked",
            block_code="response_terminal_missing", block_retryable=True,
            block_reason="historical accepted turn had no terminal result",
            blocked_at=utc_now(),
        )
        blocked = store.save(path, legacy)
    else:
        blocked = asyncio.run(worker.advance(path, browser))
        assert _active_hop(blocked)["wait"]["controller_reason"] == "empty_terminal_observing"
        blocked = asyncio.run(worker.advance(path, browser))
    expected_code = "empty_terminal_response" if completion == "blank" else "response_terminal_missing"
    assert blocked["status"] == "BLOCKED"
    assert blocked["block_code"] == expected_code
    assert _active_hop(blocked)["wait"]["controller_reason"] == expected_code
    assert _active_hop(blocked)["request_id"] == request_id

    if recovery in {"valid_report", "wrong_nonce", "wrong_path", "wrong_role"}:
        key = hop["report_result"]["key"] if recovery != "wrong_nonce" else "other-request"
        handoff = plan_path if recovery == "wrong_path" else report_path
        route = "DONE" if recovery == "wrong_role" else "REVIEW"
        result = json.dumps({"route": route, "handoff": handoff})
        (tmp_path / report_path).write_text(f"# DEV result\n\nCDPA-RESULT {key}: {result}\n", encoding="utf-8")
    elif recovery in {"wrong_user", "wrong_user_result"}:
        other_user = replace(user, message_id="different", turn_id="different")
        reply = assistant
        if recovery == "wrong_user_result":
            (tmp_path / report_path).write_text("# Partial DEV report\n", encoding="utf-8")
            reply = replace(assistant, text=json.dumps({"route": "REVIEW", "handoff": report_path}))
        snapshot = replace(snapshot, messages=(user, other_user, reply))
    elif recovery == "wrong_page":
        acquired = replace(acquired, page_id="other-page")
    elif recovery == "draft":
        snapshot = replace(snapshot, composer_text="operator draft")
    elif recovery == "ledger_conflict":
        RequestLedger(request).update(request_id, receipt=replace(receipt, user_message_id="different").to_dict())
        accepted = request.read_bytes()
    elif recovery == "budget":
        blocked["route_repair_count"] = blocked["max_route_repairs"]
        blocked = store.save(path, blocked)
    elif recovery == "completion_later":
        snapshot = replace(snapshot, messages=(user, replace(assistant, actions=("copy",))))
    elif recovery.startswith("idle"):
        snapshot = replace(snapshot, state=ChatGPTState.WAITING_PROMPT, send_enabled=False, messages=(user,))
        if recovery == "idle_draft":
            snapshot = replace(snapshot, composer_text="operator draft")
        elif recovery == "idle_active":
            snapshot = replace(snapshot, stop_visible=True)
        elif recovery == "idle_retry":
            snapshot = replace(snapshot, retry_visible=True)
        elif recovery == "idle_error":
            snapshot = replace(snapshot, error_texts=("Provider error",))
        elif recovery == "idle_foreign":
            snapshot = replace(snapshot, messages=(user, replace(user, message_id="other", turn_id="other")))
        elif recovery == "idle_duplicate":
            snapshot = replace(snapshot, messages=(user, user))
    if recovery in {"repair", "repair_malformed", "completion_later", "wrong_nonce", "wrong_path", "wrong_role", "budget", "timeout"}:
        snapshot = replace(snapshot, state=ChatGPTState.WAITING_PROMPT, send_enabled=False)

    _queue_blocked_resume(store, blocked, code=expected_code, reason=blocked["block_reason"])
    # A second worker loads the persisted block and Resume. Fake only the provider surface.
    reloaded = type(worker)(worker.config, store=store)
    reloaded.role_controller.policy = worker.role_controller.policy
    reads_before = len(reads)
    resumed = asyncio.run(reloaded.advance(path, browser))
    if recovery == "completion_later" and resumed["controls"][-1]["status"] == "recovering":
        reloaded = type(worker)(worker.config, store=store)
        reloaded.role_controller.policy = worker.role_controller.policy
        resumed = asyncio.run(reloaded.advance(path, browser))

    control = resumed["controls"][-1]
    parent = next(item for item in resumed["hops"] if item["hop_id"] == hop_id)
    assert parent["receipt"] == receipt.to_dict()
    assert parent["wait"]["deadline_at"] == _active_hop(blocked)["wait"]["deadline_at"]
    assert request.read_bytes() == accepted
    children = [item for item in resumed["hops"] if item["parent_hop_id"] == hop_id]
    if recovery == "valid_report":
        assert len(reads) == reads_before
        assert control["result"]["postcondition"] == "report_route_recovered"
        assert parent["report_path"] == report_path
        assert [(child["kind"], child["target_role"]) for child in children] == [("handoff", "REVIEW")]
        assert sum(item.get("kind") == "report_route_recovered" and item["hop_id"] == hop_id
                   for item in store.load(path)["route_timeline"]) == 1
    elif recovery in {
        "idle", "idle_late_report", "idle_late_after_send", "idle_page_changed", "idle_unproven_route",
        "idle_prepared_draft", "idle_prepared_changed", "idle_prepared_attachment",
        "idle_prepared_original_attachment",
    }:
        assert control["result"]["postcondition"] == "route_repair_queued"
        repair, = children
        assert repair["kind"] == "route_repair" and repair["receipt"] is None
        assert repair["request_id"] != request_id and repair["physical_role"] == parent["physical_role"]
        if recovery == "idle_late_report":
            result = json.dumps({"route": "REVIEW", "handoff": report_path})
            (tmp_path / report_path).write_text(
                f"# Late DEV report\n\nCDPA-RESULT {hop['report_result']['key']}: {result}\n",
                encoding="utf-8",
            )
        elif recovery == "idle_page_changed":
            snapshot = replace(snapshot, messages=(user, replace(user, message_id="other", turn_id="other")))
        prepared = asyncio.run(reloaded.advance(path, browser))
        repair = next(item for item in prepared["hops"] if item["hop_id"] == repair["hop_id"])
        if recovery == "idle_late_report":
            assert repair["state"] == "abandoned"
            assert _active_hop(prepared)["target_role"] == "REVIEW"
            assert sum(item.get("kind") == "report_route_recovered" and item["hop_id"] == 19
                       for item in prepared["route_timeline"]) == 1
        elif recovery == "idle_page_changed":
            assert prepared["block_code"] == "accepted_report_latest_turn_unverified"
            assert repair["state"] == "pre_send"
        else:
            assert repair["state"] == "sending"
            assert report_path in repair["prompt"]
            assert receipt.prompt not in repair["prompt"]
            assert "REPORT_UNAVAILABLE" in repair["prompt"]
            assert "Do not choose a new route" in repair["prompt"]
            if recovery.startswith("idle_prepared_"):
                ledger = RequestLedger(repair["ledger_path"])
                constructor = worker_module.task_workflow_definitions(
                    prepared, reloaded.config
                )["DEV"]["system_prompt"]
                record = ledger.begin(
                    role=repair["physical_role"],
                    prompt=repair["prompt"],
                    source_context={
                        "task_id": prepared["task_id"],
                        "team": prepared["team"],
                        "hop_id": repair["hop_id"],
                        "manifest": prepared["manifest_path"],
                    },
                    role_prompt_hash=worker_module._sha(str(constructor)),
                    request_id=repair["request_id"],
                    render_request_marker=False,
                )
                assert record.status is RequestStatus.NEW and record.attempts == 0
                assert record.files == ()
                assert reloaded._is_pristine_preboundary_sending_record(prepared, repair, record)
                parent_record = ledger.peek(request_id).to_dict()
                draft = record.rendered_prompt
                if recovery == "idle_prepared_changed":
                    draft += "\nOperator amendment: preserve this draft."
                markers = ("operator-note.txt",) if recovery == "idle_prepared_attachment" else ()
                snapshot = replace(
                    snapshot, state=ChatGPTState.DRAFT, composer_text=draft,
                    send_enabled=True, attachment_markers=markers,
                )
                writes_before = list(composer_writes)
                client.clear = AsyncMock(side_effect=AssertionError("Do not clear the prepared or manual draft"))
                client.upload_files = AsyncMock(side_effect=AssertionError("Report-only repair must not upload files"))
                result = asyncio.run(reloaded.advance(path, browser))
                if recovery in {"idle_prepared_draft", "idle_prepared_original_attachment"}:
                    assert _active_hop(result)["state"] == "sent"
                    assert repair_sends == [record.rendered_prompt]
                    sent_record = ledger.peek(repair["request_id"])
                    assert sent_record.status is RequestStatus.SENT and sent_record.attempts == 1
                    asyncio.run(reloaded.advance(path, browser))
                    assert repair_sends == [record.rendered_prompt]
                    assert ledger.peek(repair["request_id"]).attempts == 1
                else:
                    assert result["status"] == "BLOCKED"
                    assert result["block_code"] == "accepted_report_draft_present"
                    assert _active_hop(result)["hop_id"] == repair["hop_id"]
                    assert repair_sends == []
                    assert ledger.peek(repair["request_id"]).to_dict() == record.to_dict()
                    assert snapshot.composer_text == draft
                    assert snapshot.attachment_markers == markers
                assert composer_writes == writes_before
                client.clear.assert_not_awaited()
                client.upload_files.assert_not_awaited()
                assert ledger.peek(request_id).to_dict() == parent_record
                if original_attachment_metadata is not None:
                    persisted = store.load(path)
                    assert persisted["attachments"] == original_attachment_metadata
                    assert persisted["roles"]["DEV"]["attachments_uploaded_generation"] is None
                    assert collect_file_identities([attachment])[0].to_dict() == original_attachment_metadata[0]
            elif recovery in {"idle_late_after_send", "idle_unproven_route"}:
                sent = asyncio.run(reloaded.advance(path, browser))
                assert _active_hop(sent)["state"] == "sent"
                assert repair_sends == [repair["prompt"]]
                if recovery == "idle_late_after_send":
                    result = json.dumps({"route": "REVIEW", "handoff": report_path})
                    (tmp_path / report_path).write_text(
                        f"# Late DEV report\n\nCDPA-RESULT {hop['report_result']['key']}: {result}\n",
                        encoding="utf-8",
                    )
                reply = replace(assistant, text=json.dumps({"route": "REVIEW", "handoff": report_path}))
                snapshot = replace(snapshot, messages=(*snapshot.messages, reply))
                asyncio.run(reloaded.advance(path, browser))
                prepared = asyncio.run(reloaded.advance(path, browser))
                if recovery == "idle_unproven_route":
                    assert prepared["block_code"] == "route_repair_invalid_response"
                    assert _active_hop(prepared)["hop_id"] == repair["hop_id"]
                else:
                    assert _active_hop(prepared)["target_role"] == "REVIEW"
                    assert sum(item.get("kind") == "report_route_recovered" and item["hop_id"] == 19
                               for item in prepared["route_timeline"]) == 1
                assert repair_sends == [repair["prompt"]]
            else:
                assert repair_sends == []
        assert RequestLedger(request).peek(request_id).receipt == receipt.to_dict()
    elif recovery in {"repair", "repair_malformed", "completion_later", "wrong_nonce", "wrong_path", "wrong_role"}:
        assert control["status"] == "applied"
        assert control["result"]["postcondition"] == "route_repair_queued"
        assert parent["report_path"] is None
        assert [(child["kind"], child["target_role"], child["turn"]) for child in children] == [
            ("route_repair", "DEV", parent["turn"]),
        ]
        assert children[0]["request_id"] != request_id and children[0]["receipt"] is None
        if recovery in {"repair", "repair_malformed"}:
            repair = children[0]
            if mode == "persistent":
                result = json.dumps({"route": "REVIEW", "handoff": report_path})
                (tmp_path / report_path).write_text(
                    f"# Late DEV result\n\nCDPA-RESULT {hop['report_result']['key']}: {result}\n", encoding="utf-8",
                )
            reloaded = type(worker)(worker.config, store=store)
            reloaded.role_controller.policy = worker.role_controller.policy
            after_reload = asyncio.run(reloaded.advance(path, browser))
            if mode == "persistent":
                assert _active_hop(after_reload)["target_role"] == "REVIEW"
                assert next(item for item in after_reload["hops"] if item["hop_id"] == repair["hop_id"])["state"] == "abandoned"
                assert request.read_bytes() == accepted
            else:
                repair = _active_hop(after_reload)
                assert repair["state"] == "sending"
                assert repair["expected_report_path"] == report_path
                assert f"CDPA-RESULT {repair['report_result']['key']}: " in repair["prompt"]
                assert repair["prompt"] != receipt.prompt
                repair_receipt, _ = _accept_test_hop(after_reload, repair)
                reloaded._start_wait_budget_from_sent(repair)
                reply = replace(assistant, text="I saved the report and chose REVIEW.") if recovery == "repair_malformed" else assistant
                snapshot = replace(snapshot, messages=(replace(user, text=repair_receipt.prompt), reply))
                store.save(path, after_reload)
                repair_block = asyncio.run(reloaded.advance(path, browser))
                if recovery == "repair":
                    repair_block = asyncio.run(reloaded.advance(path, browser))
                if recovery == "repair_malformed":
                    # With a signed-file route, malformed DOM prose alone cannot
                    # close the turn; uncertain backend state remains observable.
                    assert repair_block["status"] == "RUNNING"
                    assert repair_block["block_code"] is None
                    assert _active_hop(repair_block)["kind"] == "route_repair"
                    assert _active_hop(repair_block)["state"] == "waiting"
                else:
                    assert repair_block["block_code"] == "empty_terminal_response"
                    _queue_blocked_resume(store, repair_block, code=repair_block["block_code"], reason=repair_block["block_reason"])
                    repair_resume = asyncio.run(reloaded.advance(path, browser))
                    assert repair_resume["controls"][-1]["status"] == "recovery_required"
                    assert [item["hop_id"] for item in repair_resume["hops"] if item["kind"] == "route_repair"] == [repair["hop_id"]]
    elif recovery == "timeout":
        # Explicit Resume after observing a closed live request may queue a
        # distinct route-only repair; it never replays the original Send.
        assert resumed["status"] == "RUNNING"
        assert control["status"] == "applied"
        assert len(children) == 1 and children[0]["kind"] == "route_repair"
        assert children[0]["receipt"] is None
        assert children[0]["request_id"] != request_id
        assert parent["report_path"] is None
    else:
        assert resumed["status"] == "BLOCKED"
        assert control["status"] == "recovery_required"
        assert control["result"]["next_safe_action"]
        assert children == []
        assert parent["report_path"] is None
        if recovery.startswith("idle"):
            assert control["result"]["reason_code"] == {
                "idle_draft": "accepted_report_draft_present",
                "idle_active": "accepted_report_generation_active",
                "idle_retry": "accepted_report_retry_present",
                "idle_error": "accepted_report_page_not_clean",
                "idle_foreign": "accepted_report_latest_turn_unverified",
                "idle_duplicate": "accepted_report_latest_turn_unverified",
            }[recovery]
        if recovery == "budget":
            assert "repair exhausted" in resumed["block_reason"]
            result = json.dumps({"route": "REVIEW", "handoff": report_path})
            (tmp_path / report_path).write_text(
                f"# DEV result\n\nCDPA-RESULT {hop['report_result']['key']}: {result}\n", encoding="utf-8",
            )
            store.request_resume(path, reason="Recheck completed report")
            resumed = asyncio.run(reloaded.advance(path, browser))
            assert resumed["controls"][-1]["result"]["postcondition"] == "report_route_recovered"
            assert _active_hop(resumed)["target_role"] == "REVIEW"
            assert request.read_bytes() == accepted
    assert cleanup == [], "worker must preserve the accepted role's recoverable page on block"


@pytest.mark.parametrize("dom_permission", [False, True])
def test_resume_pending_mcp_permission_hands_back_to_shared_controller(tmp_path: Path, dom_permission: bool):
    store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-mcp-permission"
    )
    hop["conversation_url"] = "https://chatgpt.com/c/resume-mcp"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    snapshot = _accepted_snapshot(receipt)
    if dom_permission:
        snapshot.mcp_permission_node_count = 1
        snapshot.mcp_permission_allow_count = 1
        snapshot.mcp_permission_surface_key = "current-dom-surface"
    permission = {
        "type": "allow",
        "target_message_id": "resume-mcp-call",
        "remember_answer": True,
    }
    hop["wait"].update(
        mcp_allow_seen_at=(datetime.now(timezone.utc) - timedelta(seconds=6)).isoformat(),
        mcp_allow_seen_target="current-dom-surface" if dom_permission else "resume-mcp-call",
    )
    calls = []

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

        def page_observation(self):
            return {"permission_action": permission}

        async def auto_allow_mcp_permission(self, *, passive_action=None, **_identity):
            calls.append(("allow", _identity.get("expected_surface_key")))
            return {"method": "dom_click_once", "target_message_id": "", "remember_answer": "false"}

        def clear_permission_action(self):
            calls.append(("clear",))

    acquired = AcquiredRole(
        Client(), receipt.binding.page_id, hop["conversation_url"], False, False
    )

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired

        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("exact owned page should be reused")

        async def backend_stream_status(self, *_args, **_kwargs):
            raise AssertionError("resume permission handoff must not require backend status")

    control = {
        "control_id": 1,
        "action": "resume",
        "role": "PLAN",
        "status": "recovering",
        "result": {"before": None},
    }
    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    # A LISTEN-only approval is never executable. Only the exact current DOM
    # surface may be approved, with one-shot semantics, after Resume.
    assert calls == ([("allow", "current-dom-surface"), ("clear",)] if dom_permission else [])
    assert state["status"] == "RUNNING"
    assert state["active_action"] == ("wait_mcp_allow_continuation" if dom_permission else "wait_response")
    assert state["block_code"] is None
    assert control["status"] == "applied"
    assert control["result"]["action"] == "resume_role_controller"
    assert control["result"]["postcondition"] == "observation_rearmed"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1



def test_legacy_missing_terminal_block_cannot_queue_repair_without_exact_page_ownership(tmp_path: Path):
    store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-missing-terminal-result"
    )
    hop["conversation_url"] = "https://chatgpt.com/c/exact"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    now = datetime.now(timezone.utc)
    hop["wait"].update(
        controller_progress_at=(now - timedelta(seconds=worker.role_controller.policy.timeout_seconds + 1)).isoformat(),
        deadline_at=(now - timedelta(seconds=1)).isoformat(),
        timeout_refreshed=True,
        timeout_status_checked=True,
        timeout_status="COMPLETE",
    )
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = "response_without_terminal_result"
    state["block_retryable"] = False
    state["block_reason"] = "accepted execution has no terminal result"

    snapshot = _accepted_snapshot(receipt)

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

    acquired = AcquiredRole(
        Client(), receipt.binding.page_id, hop["conversation_url"], False, False
    )

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired

        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("exact owned page should be reused")

    control = {
        "control_id": 1,
        "action": "resume",
        "role": "PLAN",
        "status": "recovering",
        "result": {"before": None},
    }
    deadline = hop["wait"]["deadline_at"]

    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    assert _active_hop(state) is hop and hop["state"] == "waiting"
    assert hop["wait"]["deadline_at"] == deadline
    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "accepted_report_latest_turn_unverified"
    assert control["status"] == "recovery_required"
    assert control["result"]["next_safe_action"]
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


def test_resume_control_stays_recovering_until_verified_postcondition(tmp_path: Path):
    _config, store, state, worker = setup_task(tmp_path, task_id="task-resume-recovering")
    path = Path(state["manifest_path"])
    state = _queue_blocked_resume(store, state)

    applied = asyncio.run(worker._apply_control(state, FakeActions(), path))

    assert applied is True
    control = state["controls"][-1]
    assert control["status"] == "recovering"
    assert control["command_state"] == "RUNNING"
    assert control["result"]["outcome"] == "recovering"
    assert control["result"]["before"]["block_code"] == "response_timeout"
    assert control["applied_at"] is None








def test_resume_preserves_manual_composer_and_never_uses_graph(tmp_path: Path):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-manual-composer"
    )
    canonical = replace(receipt, conversation_id="resume-manual")
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=canonical.to_dict())
    hop["receipt"] = canonical.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/c/resume-manual"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    hop["wait"]["stream_status_next_poll_at"] = (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()
    base_snapshot = _accepted_snapshot(canonical)
    snapshot = SimpleNamespace(
        **{
            **vars(base_snapshot),
            "manual_input_pending": True,
            "composer_empty": False,
            "composer_text": "operator draft",
        }
    )

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

        async def refresh(self):
            raise AssertionError("manual composer must never be destroyed by refresh")

    acquired = AcquiredRole(Client(), canonical.binding.page_id, hop["conversation_url"], False, False)
    calls = {"status": 0, "graph": 0}

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            calls["status"] += 1
            return {"status": "COMPLETE"}
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("Resume must never fetch full conversation graph")
        async def locate_owned(self, *_args, **_kwargs):
            return acquired
        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("exact owned page should be reused")

    control = {"control_id": 1, "action": "resume", "role": "PLAN", "status": "recovering", "result": {"before": None}}
    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    assert calls == {"status": 0, "graph": 0}
    assert hop["wait"]["manual_draft_present"] is True
    assert control["status"] == "applied"
    assert control["result"]["action"] == "resume_role_controller"
    assert control["result"]["postcondition"] == "observation_rearmed"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


def test_resume_stream_status_rearms_exact_request_without_graph_or_replay(tmp_path: Path):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-streaming-local"
    )
    canonical = replace(receipt, conversation_id="resume-streaming")
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=canonical.to_dict())
    hop["receipt"] = canonical.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/c/resume-streaming"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    hop["wait"]["stream_status_next_poll_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    snapshot = SimpleNamespace(**{**vars(_accepted_snapshot(canonical)), "stop_visible": True})

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

    acquired = AcquiredRole(Client(), canonical.binding.page_id, hop["conversation_url"], False, False)
    calls = {"status": 0, "graph": 0, "tab": 0}

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            calls["status"] += 1
            raise AssertionError("Resume must observe the exact page before any timeout diagnostic")
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("streaming Resume must not fetch graph")
        async def locate_owned(self, *_args, **_kwargs):
            calls["tab"] += 1
            return acquired
        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("Resume must not reopen while the exact page is owned")

    control = {"control_id": 1, "action": "resume", "role": "PLAN", "status": "recovering", "result": {"before": None}}
    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    assert calls == {"status": 0, "graph": 0, "tab": 1}
    assert control["status"] == "applied"
    assert control["result"]["action"] == "resume_role_controller"
    assert control["result"]["postcondition"] == "observation_rearmed"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


def test_resume_status_unavailable_falls_back_to_exact_local_progress_without_graph(tmp_path: Path):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-status-unavailable"
    )
    canonical = replace(receipt, conversation_id="resume-unavailable")
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=canonical.to_dict())
    hop["receipt"] = canonical.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/c/resume-unavailable"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    hop["wait"]["stream_status_next_poll_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    base_snapshot = _accepted_snapshot(canonical)
    snapshot = SimpleNamespace(**{**vars(base_snapshot), "stop_visible": True})

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

    acquired = AcquiredRole(Client(), canonical.binding.page_id, hop["conversation_url"], False, False)
    calls = {"graph": 0}

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            raise AssertionError("Resume must not depend on stream status before local observation")
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("status recovery must not fetch graph")
        async def locate_owned(self, *_args, **_kwargs):
            return acquired
        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("exact local page is already owned")

    control = {"control_id": 1, "action": "resume", "role": "PLAN", "status": "recovering", "result": {"before": None}}
    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    assert calls["graph"] == 0
    assert control["status"] == "applied"
    assert control["result"]["action"] == "resume_role_controller"
    assert control["result"]["postcondition"] == "observation_rearmed"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


def test_resume_unknown_stream_status_fails_closed_before_dom_or_graph(tmp_path: Path):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-status-unknown"
    )
    canonical = replace(receipt, conversation_id="resume-unknown")
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=canonical.to_dict())
    hop["receipt"] = canonical.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/c/resume-unknown"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    hop["wait"]["stream_status_next_poll_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    snapshot = _accepted_snapshot(canonical)

    class Client:
        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

    acquired = AcquiredRole(Client(), canonical.binding.page_id, hop["conversation_url"], False, False)
    calls = {"status": 0, "graph": 0, "tab": 0}

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            calls["status"] += 1
            raise AssertionError("Resume must not consult stream status before local observation")
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("Resume must never trigger graph lookup")
        async def locate_owned(self, *_args, **_kwargs):
            calls["tab"] += 1
            return acquired

    control = {"control_id": 1, "action": "resume", "role": "PLAN", "status": "recovering", "result": {"before": None}}
    asyncio.run(worker._recover_resume_waiting(state, hop, control, Actions()))

    assert calls == {"status": 0, "graph": 0, "tab": 1}
    assert control["status"] == "applied"
    assert control["result"]["action"] == "resume_role_controller"
    assert control["result"]["postcondition"] == "observation_rearmed"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


def test_resume_immutable_receipt_divergence_fails_before_backend_or_dom(
    tmp_path: Path, monkeypatch
):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-receipt-divergence"
    )
    ledger_receipt = replace(receipt, conversation_id="ledger-canonical")
    hop_receipt = replace(receipt, conversation_id="hop-canonical")
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=ledger_receipt.to_dict())
    hop["receipt"] = hop_receipt.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/c/hop-canonical"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    state = store.save(path, state)
    hop = _active_hop(state)

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            raise AssertionError("receipt divergence must fail before backend reads")

        async def backend_conversation(self, *_args, **_kwargs):
            raise AssertionError("receipt divergence must fail before backend reads")

        async def locate_owned(self, *_args, **_kwargs):
            raise AssertionError("receipt divergence must fail before DOM")

        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("receipt divergence must fail before reopen")

    _queue_blocked_resume(store, state)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())

    recovered = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = recovered["controls"][-1]
    record = RequestLedger(hop["ledger_path"]).get(hop["request_id"])
    assert control["status"] == "failed"
    assert control["result"]["reason_code"] == "resume_recovery_failed"
    assert "conversation identity" in control["result"]["reason"]
    assert recovered["status"] == "BLOCKED"
    assert record is not None
    assert record.attempts == 1


def test_resume_different_accepted_binding_fails_before_backend_or_rebind(
    tmp_path: Path, monkeypatch
):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-binding-divergence"
    )
    canonical_id = "resume-binding-divergence"
    hop_receipt = replace(receipt, conversation_id=canonical_id)
    ledger_receipt = replace(
        hop_receipt,
        binding=PageBinding("different-accepted-page", hop_receipt.binding.role),
    )
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=ledger_receipt.to_dict())
    hop["receipt"] = hop_receipt.to_dict()
    hop["conversation_url"] = f"https://chatgpt.com/c/{canonical_id}"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    state = store.save(path, state)
    hop = _active_hop(state)

    class Actions:
        async def backend_stream_status(self, *_args, **_kwargs):
            raise AssertionError("binding divergence must fail before backend reads")

        async def backend_conversation(self, *_args, **_kwargs):
            raise AssertionError("binding divergence must fail before backend reads")

        async def locate_owned(self, *_args, **_kwargs):
            raise AssertionError("binding divergence must not inspect or rebind DOM ownership")

        async def reopen(self, *_args, **_kwargs):
            raise AssertionError("binding divergence must not reopen another page")

    _queue_blocked_resume(store, state)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())

    recovered = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = recovered["controls"][-1]
    record = RequestLedger(hop["ledger_path"]).get(hop["request_id"])
    assert control["status"] == "failed"
    assert control["result"]["reason_code"] == "resume_recovery_failed"
    assert "immutable receipt diverged" in control["result"]["reason"]
    assert recovered["status"] == "BLOCKED"
    assert record is not None
    assert record.attempts == 1


@pytest.mark.parametrize("resume_code", ["response_timeout", "response_without_terminal_result"])
def test_resume_routes_valid_local_report_response_without_replay(tmp_path: Path, monkeypatch, resume_code):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-path-only"
    )
    hop["conversation_url"] = "https://chatgpt.com/c/exact"
    state["roles"]["PLAN"]["page_url"] = hop["conversation_url"]
    state = store.save(path, state)
    hop = _active_hop(state)
    handoff = str(hop["expected_report_path"])
    report = tmp_path / handoff
    report.parent.mkdir(parents=True, exist_ok=True)
    footer = json.dumps({"route": "TEST", "handoff": handoff})
    report_bytes = (
        "# PLAN report\n\n"
        "## Evidence\n"
        "- Verified durable accepted request and exact report.\n"
        f"CDPA-RESULT {hop['report_result']['key']}: {footer}\n"
    ).encode("utf-8")
    report.write_bytes(report_bytes)
    response = MessageSnapshot(
        "assistant",
        "a-path-only",
        "ta-path-only",
        json.dumps({"route": "TEST", "handoff": handoff}),
        (),
    )
    snapshot = _accepted_snapshot(receipt, response=response)
    hop["wait"].update(
        result_seen_key=worker_module.hashlib.sha256(response.text.encode()).hexdigest(),
        result_seen_at=(datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(),
        result_samples=1,
    )
    state = store.save(path, state)
    hop = _active_hop(state)
    original = {
        "task_id": state["task_id"],
        "team": state["team"],
        "request_id": hop["request_id"],
        "receipt": json.loads(json.dumps(hop["receipt"])),
        "conversation_url": hop["conversation_url"],
        "page_id": receipt.binding.page_id,
        "physical_role": hop["physical_role"],
        "user_message_id": receipt.user_message_id,
        "user_turn_id": receipt.user_turn_id,
    }

    class Client:
        def __init__(self):
            self.send_calls = 0
            self.retry_calls = 0

        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

        async def send(self, *_args, **_kwargs):
            self.send_calls += 1
            raise AssertionError("accepted request must not be sent again")

        async def retry_generation(self, *_args, **_kwargs):
            self.retry_calls += 1
            raise AssertionError("accepted response must not trigger Retry or Regenerate")

    client = Client()
    acquired = AcquiredRole(client, receipt.binding.page_id, snapshot.url, False, False)

    class Actions:
        async def locate_owned(self, _state, _role):
            return acquired

    _queue_blocked_resume(store, state, code=resume_code)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())

    recovered = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = recovered["controls"][-1]
    completed = recovered["hops"][0]
    child = _active_hop(recovered)
    record = RequestLedger(completed["ledger_path"]).get(original["request_id"])

    assert control["status"] == "applied"
    assert control["result"]["outcome"] == "continued"
    assert control["result"]["action"] == "recover_report_route"
    assert control["result"]["postcondition"] == "report_route_recovered"
    assert completed["response"] is None
    assert completed.get("validation_error") is None
    assert completed["state"] == "routed"
    assert completed["report_path"] == handoff
    assert completed["report_sha256"] == worker_module.hashlib.sha256(report_bytes).hexdigest()
    assert completed["report_size"] == len(report_bytes)
    assert child["kind"] == "handoff"
    assert child["target_role"] == "TEST"
    assert child["parent_hop_id"] == completed["hop_id"]
    assert child["handoff"] == handoff
    assert client.send_calls == 0
    assert client.retry_calls == 0
    assert record is not None
    assert record.status is RequestStatus.SENT
    assert record.attempts == 1
    assert completed["request_id"] == original["request_id"]
    assert completed["receipt"] == original["receipt"]
    assert completed["conversation_url"] == original["conversation_url"]
    assert completed["receipt"]["binding"]["page_id"] == original["page_id"]
    assert completed["physical_role"] == original["physical_role"]
    assert completed["receipt"]["user_message_id"] == original["user_message_id"]
    assert completed["receipt"]["user_turn_id"] == original["user_turn_id"]
    assert recovered["task_id"] == original["task_id"]
    assert recovered["team"] == original["team"]


def test_resume_missing_ledger_after_pre_send_requires_reconciliation(tmp_path: Path):
    _config, store, state, worker = setup_task(
        tmp_path, task_id="task-resume-pre-durable-send"
    )
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]) is None

    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="operator_recovery",
        reason="resume arrived between pre_send and durable send",
    )

    applied = asyncio.run(worker._apply_control(state, FakeActions(), path))
    assert applied is True
    control = state["controls"][-1]
    actions = FakeActions()
    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "durable_send_provenance_missing"
    assert _active_hop(state)["state"] == "sending"
    assert actions.located_roles == []
    assert control["status"] == "recovery_required"
    assert control["result"]["outcome"] == "recovery_required"
    assert control["result"]["reason_code"] == "durable_send_provenance_missing"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]) is None


@pytest.mark.parametrize("conflict", [
    None, "intent", "unresolved_writer", "different_page", "new_browser", "missing_previous_prompt",
    "other_writer", "rendered_previous_prompt", "different_previous_message",
])
def test_resume_preintent_binding_mismatch_on_existing_conversation(tmp_path, monkeypatch, conflict):
    from unittest.mock import AsyncMock

    from playwright_auto.cdpa_conversations import ConversationLeaseError, ConversationWriterLease

    _, state, worker, _, previous, receipt, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-existing-writer", conversation_mode="persistent",
    )
    role = state["roles"]["PLAN"]
    page_id = receipt.binding.page_id
    conversation_id = "50b179f2-9671-44e3-8497-10905bf3903c"
    saved_url = f"https://chatgpt.com/c/{conversation_id}"
    project_url = f"https://chatgpt.com/g/g-p-test/c/{conversation_id}"
    binding_id = "saved-plan-writer"
    endpoint = state["browser_endpoint_id"]
    cdp_url, physical = worker._gate_c_endpoint_evidence(endpoint)
    observed = dict(
        endpoint_id=endpoint, endpoint_cdp_url=cdp_url, physical_browser_id=physical,
        page_target_identity=page_id, conversation_url=saved_url,
        temporary_chat=False, temporary_document_id=None,
    )
    writer = ConversationWriterLease(worker.runtime_db)
    previous_browser = conflict in {
        "new_browser", "missing_previous_prompt", "other_writer", "rendered_previous_prompt",
        "different_previous_message",
    }
    writer.bind(
        binding_id=binding_id, provider_id="chatgpt_web", task_id=state["task_id"],
        role_key="PLAN", verified_new_chat=previous_browser,
        **({**observed, "conversation_url": "https://chatgpt.com/"} if previous_browser else observed),
    )
    role.update(page_url=project_url, conversation_generation=1, conversation_binding_id=binding_id)
    previous.update(state="routed", conversation_url=saved_url, conversation_generation=1,
                    conversation_binding_id=binding_id)
    hop = worker._append_hop(state, source_role="DEV", target_role="PLAN", handoff="next")
    hop.update(state="sending", prompt="next prompt", prompt_sha256=worker_module._sha("next prompt"),
               conversation_generation=1, browser_endpoint_id=endpoint,
               errors=["CONVERSATION_IDENTITY_MISMATCH: binding evidence changed before browser send"])
    if conflict in {"intent", "unresolved_writer"}:
        key = hop["request_id"] if conflict == "intent" else "previous-unconfirmed-request"
        writer.record_send_intent(
            writer.acquire(binding_id), idempotency_key=f"browser-send:{key}",
            text=hop["prompt"], baseline_last_user_message_id="u1", baseline_user_turn_count=1,
        )
    if previous_browser:
        accepted, _ = writer.record_send_intent(
            writer.acquire(binding_id), idempotency_key=f"browser-send:{previous['request_id']}",
            text=receipt.prompt, baseline_last_user_message_id=None, baseline_user_turn_count=0,
        )
        accepted = writer.transition_attempt(accepted["attempt_id"], "accepted")
        monkeypatch.setattr(worker, "_gate_c_endpoint_evidence", lambda _endpoint: (cdp_url, "new-browser"))
    if conflict == "other_writer":
        writer.bind(
            binding_id="other-writer", provider_id="chatgpt_web", task_id="other-task",
            role_key="DEV", verified_new_chat=False,
            **{**observed, "physical_browser_id": "new-browser", "page_target_identity": "other-page"},
        )
        writer.acquire("other-writer")
    with pytest.raises(ConversationLeaseError, match="binding evidence changed"):
        writer.validate_binding(binding_id, {**observed, "physical_browser_id": "different-browser"})

    client = ready_client(state, "PLAN")
    observed_page = "foreign-page" if conflict == "different_page" else page_id
    rendered_prompt = receipt.prompt
    if conflict in {"rendered_previous_prompt", "different_previous_message"}:
        rendered_prompt = rendered_prompt.replace("`", "") + " Show less"
    snapshot = replace(
        asyncio.run(client.assert_ownership()), page_id=observed_page, url=project_url,
        messages=() if conflict == "missing_previous_prompt" else (
            MessageSnapshot(
                "user", "other-user" if conflict == "different_previous_message" else "u1",
                "t1", rendered_prompt, (),
            ),
        ),
    )
    client.wait_until_clean_ready = AsyncMock(return_value=snapshot)
    client.snapshot = AsyncMock(return_value=snapshot)
    actions = SimpleNamespace(reopen=AsyncMock(return_value=AcquiredRole(
        client=client, page_id=observed_page, url=project_url, created=True, new_chat=False,
    )))
    control = {"action": "resume", "role": "PLAN", "status": "recovering"}
    ledger = Path(hop["ledger_path"])
    before = ledger.read_bytes()

    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert ledger.read_bytes() == before
    assert hop["state"] == "sending"
    if conflict not in {None, "new_browser", "rendered_previous_prompt"}:
        assert control["status"] == "recovery_required"
        assert state["status"] == "BLOCKED"
        assert writer.get_binding(binding_id)["binding_status"] == "blocked"
        if conflict == "intent":
            actions.reopen.assert_not_awaited()
        if conflict == "other_writer":
            assert writer.get_binding("other-writer")["binding_status"] == "active"
    else:
        assert control["status"] == "applied"
        assert control["result"]["postcondition"] == "ownership_reacquired_before_send"
        assert state["status"] == "RUNNING"
        restored = writer.get_binding(role["conversation_binding_id"])
        assert restored["binding_status"] == "idle"
        assert hop.get("send_attempt_id") is None
        if previous_browser:
            assert restored["physical_browser_id"] == "new-browser"
            assert restored["canonical_conversation_id"] == conversation_id
            assert restored["binding_id"] != binding_id
            assert writer.get_binding(binding_id)["binding_status"] == "sealed"
            assert previous["conversation_binding_id"] == binding_id
            saved_attempt = worker.runtime_db.get_command(accepted["attempt_id"])
            assert saved_attempt["payload"]["send_attempt"] == accepted
            # The worker can retry if the writer transaction committed first.
            assert writer.restore_persistent_writer(
                binding_id, {**observed, "physical_browser_id": "new-browser", "conversation_url": project_url},
                saved_url=saved_url,
            ) == restored["binding_id"]
            assert writer.acquire(restored["binding_id"])["owner_binding_id"] == restored["binding_id"]


def test_workflow_create_rejects_split_browser_endpoints(tmp_path: Path):
    _config, store, _fixture_state, _worker = setup_task(
        tmp_path, task_id="task-split-endpoint-fixture-owner"
    )
    source_endpoint = store.endpoints.resolve()["endpoint_id"]
    target_endpoint = store.endpoints.add("9212")["endpoint_id"]

    with pytest.raises(ValueError, match="one endpoint"):
        store.create_task(
            "Reject split workflow endpoint",
            requested_team="split-endpoint",
            task_id="task-split-endpoint-rejected",
            temporary=True,
            browser_endpoint_id=source_endpoint,
            required_browser_endpoint_id=target_endpoint,
        )


def test_workflow_resume_cannot_target_another_endpoint(tmp_path: Path):
    _config, store, state, worker = setup_task(
        tmp_path, task_id="task-no-cross-endpoint-resume"
    )
    source_endpoint = state["browser_endpoint_id"]
    target_endpoint = store.endpoints.add("9212")["endpoint_id"]

    assert worker._prepare_cross_endpoint_recovery(
        state,
        target_endpoint,
        reason="target another endpoint",
    ) is False
    assert state["browser_endpoint_id"] == source_endpoint
    assert state["status"] == "WAITING"
    assert state["waiting_code"] == "team_endpoint_unavailable"


def test_resume_failed_attachment_upload_reuses_same_request_and_owned_page(tmp_path: Path):
    config, store, state, worker = setup_task(
        tmp_path, task_id="task-resume-failed-upload"
    )
    attachment = tmp_path / "resume-context.txt"
    attachment.write_text("stable attachment", encoding="utf-8")
    identities = collect_file_identities([attachment])
    state["attachments"] = [item.to_dict() for item in identities]
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))

    class FailingOnceUploadClient(RecordingCDPASendClient):
        def __init__(self):
            super().__init__(task_id=state["task_id"], team=state["team"])
            self.binding = PageBinding(
                self.binding.page_id, state["roles"]["PLAN"]["physical_role"]
            )
            self.current = replace(self.current, page_role=self.binding.role)
            self.upload_calls = 0

        async def upload_files(self, paths, *, request_marker, **_options):
            self.upload_calls += 1
            if self.upload_calls == 1:
                raise RuntimeError("synthetic upload failure before readiness")
            uploaded = collect_file_identities(paths)
            self.current = replace(
                self.current,
                attachment_markers=tuple(item.name for item in uploaded),
                state=ChatGPTState.DRAFT,
            )
            return UploadReceipt(
                request_marker=request_marker,
                method="input",
                files=uploaded,
                attachment_count=len(uploaded),
                ownership_token="resume-owned-attachment",
            )

    client = FailingOnceUploadClient()
    actions = RecordingCDPASendActions(client)
    worker._record_acquired(
        state,
        "PLAN",
        AcquiredRole(
            client=client,
            page_id=client.binding.page_id,
            url=client.current.url,
            created=False,
            new_chat=False,
        ),
    )
    original_hop_id = hop["hop_id"]
    original_request_id = hop["request_id"]

    asyncio.run(worker._sending(state, hop, actions))

    ledger = RequestLedger(hop["ledger_path"])
    failed = ledger.get(original_request_id)
    assert failed is not None
    assert failed.status is RequestStatus.UPLOADING
    assert failed.attempts == 0
    assert failed.binding is None
    assert failed.baseline is None
    assert failed.receipt is None
    assert failed.accepted_at is None
    assert failed.upload_receipt is None
    assert client.upload_calls == 1
    assert client.send_calls == []
    assert state["block_code"] == "attachment_upload_failed"

    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="attachment_upload_failed",
        reason="retry same pre-acceptance upload",
    )
    hop = _active_hop(state)
    control = state["controls"][-1]
    fresh_worker = worker_module.CDPAWorker(config, store=store)

    asyncio.run(fresh_worker._recover_resume_sending(state, hop, control, actions))

    authorized = ledger.get(original_request_id)
    assert authorized is not None
    assert authorized.error == (
        f"{worker_module.DurableSendBlock.UPLOAD_RETRY_AUTHORIZATION}:"
        f"{control['control_id']}"
    )
    assert control["status"] == "applied", control["result"]["reason"]
    assert control["result"]["action"] == "continue_failed_upload"
    assert control["result"]["postcondition"] == "same_request_upload_recovery_ready"
    assert state["active_action"] == "send"
    assert state["block_code"] is None
    assert hop["hop_id"] == original_hop_id
    assert hop["request_id"] == original_request_id
    assert client.upload_calls == 1
    assert client.send_calls == []

    repeated = {"role": "PLAN", "result": {"before": {}}}
    asyncio.run(fresh_worker._recover_resume_sending(state, hop, repeated, actions))
    repeated_record = ledger.get(original_request_id)
    assert repeated["status"] == "applied"
    assert repeated_record is not None
    assert repeated_record.error == authorized.error
    assert client.upload_calls == 1
    assert client.send_calls == []

    asyncio.run(fresh_worker._sending(state, hop, actions))

    sent = ledger.get(original_request_id)
    assert sent is not None
    assert sent.request_id == original_request_id
    assert sent.status is RequestStatus.SENT
    assert sent.attempts == 1
    assert hop["hop_id"] == original_hop_id
    assert hop["request_id"] == original_request_id
    assert client.upload_calls == 2
    assert len(client.send_calls) == 1


def test_resume_interrupted_upload_without_failure_evidence_stays_fail_closed(tmp_path: Path):
    config, store, state, worker = setup_task(
        tmp_path, task_id="task-resume-interrupted-upload"
    )
    attachment = tmp_path / "resume-context.txt"
    attachment.write_text("stable attachment", encoding="utf-8")
    identities = collect_file_identities([attachment])
    state["attachments"] = [item.to_dict() for item in identities]
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    constructor = worker_module.task_workflow_definitions(state, config)["PLAN"][
        "system_prompt"
    ]
    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": state["manifest_path"],
        },
        role_prompt_hash=worker_module._sha(str(constructor)),
        files=identities,
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    record = ledger.update(record.request_id, status=RequestStatus.PROMPT_SET)
    ledger.update(record.request_id, status=RequestStatus.UPLOADING, error=None)

    client = RecordingCDPASendClient(task_id=state["task_id"], team=state["team"])
    client.binding = PageBinding(client.binding.page_id, hop["physical_role"])
    client.current = replace(
        client.current,
        page_role=client.binding.role,
        composer_text=record.rendered_prompt,
        state=ChatGPTState.DRAFT,
    )
    actions = RecordingCDPASendActions(client)
    worker._record_acquired(
        state,
        "PLAN",
        AcquiredRole(client, client.binding.page_id, client.current.url, False, False),
    )
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="attachment_upload_failed",
        reason="worker died during upload before outcome was durable",
    )
    hop = _active_hop(state)
    control = state["controls"][-1]

    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(record.request_id)
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "attachment_upload_outcome_ambiguous"
    assert state["status"] == "BLOCKED"
    assert current is not None and current.error is None
    assert client.send_calls == []


def test_sending_boundary_classifier_uses_durable_evidence_not_hop_label(tmp_path: Path):
    _config, _store, state, worker = setup_task(
        tmp_path, task_id="task-sending-boundary-evidence"
    )
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"
    assert worker._sending_hop_durable_boundary_state(hop) == "preboundary"

    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    assert worker._sending_hop_durable_boundary_state(hop) == "preboundary"

    ledger.update(
        record.request_id,
        status=RequestStatus.SENDING,
        attempts=1,
        binding=PageBinding("page-boundary", hop["physical_role"]),
        baseline=MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset()),
        session_id_before="boundary-session",
    )
    assert worker._sending_hop_durable_boundary_state(hop) == "crossed"


def _prepare_pristine_new_sending_record(tmp_path: Path, *, task_id: str):
    donor = {
        "conversation_id": "11111111-1111-4111-8111-111111111111",
        "assistant_message_id": "22222222-2222-4222-8222-222222222222",
    }
    bootstrap = BootstrapCatalog(tmp_path).upsert(
        {
            "bootstrap_id": "general-team-bootstrap",
            "name": "General Team Bootstrap",
            "description": "Reusable task-neutral context",
            "source_conversation_id": donor["conversation_id"],
            "prewarm_prompt": None,
            "max_backups": 7,
            "donors": [dict(donor)],
            "enabled": True,
            "tags": ["general"],
            "created_at": "2026-08-06T00:00:00+00:00",
            "updated_at": "2026-08-06T00:00:00+00:00",
        }
    )
    _config, store, state, worker = setup_task(
        tmp_path, task_id=task_id, bootstrap=bootstrap
    )
    path = Path(state["manifest_path"])
    role = state["roles"]["PLAN"]
    role.update(
        context_source="bootstrap_donor",
        bootstrap_source_donor=dict(donor),
        conversation_generation=1,
        page_id="WEB:presend-live",
        page_url="https://chatgpt.com/c/WEB:presend-live",
        online=True,
        status="active",
    )
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"
    constructor = worker_module.task_workflow_definitions(state, worker.config)["PLAN"][
        "system_prompt"
    ]
    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": state["manifest_path"],
        },
        role_prompt_hash=worker_module._sha(str(constructor)),
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    assert record.status is RequestStatus.NEW
    assert record.attempts == 0
    role.update(
        page_id="WEB:presend-lost",
        page_url="https://chatgpt.com/c/WEB:presend-lost",
        online=False,
        status="offline",
        last_error="page_missing",
    )
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="role_offline",
        reason="temporary WEB role disappeared before durable SENDING",
    )
    return store, state, worker, path, _active_hop(state), ledger, donor


def _prepare_legacy_donorless_pristine_new(tmp_path: Path, *, task_id: str):
    store, state, worker, path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id=task_id
    )
    BootstrapCatalog(worker.config.repository_root).upsert(dict(state["bootstrap"]))
    role = state["roles"]["PLAN"]
    role["context_source"] = None
    role["bootstrap_source_donor"] = None
    role["conversation_generation"] = 0
    state["bootstrap"] = None
    state["context_policy"] = "fresh"
    return store, state, worker, path, hop, ledger, donor


def test_resume_legacy_donorless_pristine_new_does_not_rebase_to_current_default_bootstrap(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, donor = _prepare_legacy_donorless_pristine_new(
        tmp_path, task_id="task-resume-legacy-donorless"
    )
    original = {
        "task_id": state["task_id"],
        "team": state["team"],
        "hop_id": hop["hop_id"],
        "request_id": hop["request_id"],
        "turn": hop["turn"],
        "prompt": hop["prompt"],
        "prompt_sha256": hop["prompt_sha256"],
        "generation": state["roles"]["PLAN"]["conversation_generation"],
    }

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, conversation_id):
            self.backend_calls.append(conversation_id)
            return _bootstrap_graph(donor["assistant_message_id"])

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return AcquiredRole(
                client=SimpleNamespace(),
                page_id="WEB:legacy-replacement",
                url="https://chatgpt.com/c/WEB:legacy-replacement",
                created=True,
                new_chat=True,
            )

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(original["request_id"])
    role = state["roles"]["PLAN"]
    assert actions.backend_calls == []
    assert actions.branch_calls == []
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "preboundary_context_unrecoverable"
    assert state["active_action"] == "blocked"
    assert role["page_id"] == "WEB:presend-lost"
    assert role["conversation_generation"] == original["generation"] == 0
    assert role["context_source"] is None
    assert role["bootstrap_source_donor"] is None
    assert state["bootstrap"] is None
    assert state["task_id"] == original["task_id"]
    assert state["team"] == original["team"]
    assert hop["hop_id"] == original["hop_id"]
    assert hop["request_id"] == original["request_id"]
    assert hop["turn"] == original["turn"]
    assert hop["prompt"] == original["prompt"]
    assert hop["prompt_sha256"] == original["prompt_sha256"]
    assert current is not None
    assert current.status is RequestStatus.NEW
    assert current.attempts == 0
    assert current.binding is None
    assert current.baseline is None
    assert current.receipt is None
    assert current.accepted_at is None


@pytest.mark.parametrize(
    ("error", "reason_code"),
    [
        (ManualInputPendingError("manual bootstrap composer"), "manual_composer_conflict"),
    ],
)
def test_resume_legacy_donorless_stops_on_bootstrap_safety_signal(
    tmp_path: Path, monkeypatch, error, reason_code
):
    _store, state, worker, _path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id=f"task-resume-{reason_code}"
    )

    class Actions:
        def __init__(self):
            self.branch_calls = 0
            self.locate_calls = 0

        async def locate_owned(self, _state, _role):
            self.locate_calls += 1
            return None

        async def backend_conversation(self, conversation_id):
            assert conversation_id == donor["conversation_id"]
            return _bootstrap_graph(donor["assistant_message_id"])

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise error

    monkeypatch.setattr(worker, "_publish_heartbeat", lambda *args, **kwargs: None)
    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert actions.branch_calls == 1
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == reason_code
    assert state["block_code"] == reason_code
    assert current is not None
    assert current.status is RequestStatus.NEW
    assert current.attempts == 0


def _prepare_operator_new_chat_pristine_sending(
    tmp_path: Path, *, task_id: str, empty_ledger: bool = False
):
    _config, store, state, worker = setup_task(tmp_path, task_id=task_id)
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"

    constructor = worker_module.task_workflow_definitions(state, worker.config)["PLAN"][
        "system_prompt"
    ]
    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": state["manifest_path"],
        },
        role_prompt_hash=worker_module._sha(str(constructor)),
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    assert record.status is RequestStatus.NEW
    assert record.attempts == 0

    role = state["roles"]["PLAN"]
    old_page_id = "WEB:operator-fresh-lost"
    role.update(
        context_source="fresh",
        conversation_generation=1,
        page_id=old_page_id,
        page_url="https://chatgpt.com/",
        online=False,
        status="offline",
        last_error="page_missing",
    )
    before = {
        "status": "BLOCKED",
        "updated_at": "2026-09-05T12:46:03+00:00",
        "active_hop_id": hop["hop_id"],
        "active_role": "PLAN",
        "active_request_id": hop["request_id"],
        "hop_state": "pre_send",
        "hop_turn": hop["turn"],
        "handoff_sha256": worker_module._sha(str(hop["handoff"])),
        "role": "PLAN",
        "physical_role": hop["physical_role"],
        "page_id": None,
        "conversation_id": None,
        "conversation_generation": 0,
        "receipt_sha256": None,
        "block_code": "resume_progress_unverified",
    }
    state["controls"] = [
        {
            "control_id": 1,
            "action": "new_chat",
            "role": "PLAN",
            "reason": "Create the first exact PLAN conversation before Send.",
            "confirmed": False,
            "origin": "operator",
            "command": {
                "command_id": "cmd-operator-fresh",
                "origin": "operator",
                "action": "new_chat",
                "reason": "Create the first exact PLAN conversation before Send.",
                "task_id": state["task_id"],
                "team": state["team"],
                "repository": state["repository"],
                "role": "PLAN",
                "source_task_id": None,
                "source_event_key": None,
                "snapshot": before,
            },
            "command_state": "APPLIED",
            "status": "applied",
            "requested_at": "2026-09-05T12:46:03+00:00",
            "applied_at": "2026-09-05T12:46:19+00:00",
            "result": {"page_id": old_page_id, "new_chat": True},
            "external_command_id": None,
        }
    ]
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="preboundary_context_unrecoverable",
        reason="lost operator fresh page before durable Send",
    )
    if empty_ledger:
        ledger.path.write_text(
            json.dumps({"version": RequestLedger.VERSION, "records": {}}),
            encoding="utf-8",
        )
    donor = {
        "conversation_id": "unused-fresh-context",
        "assistant_message_id": "unused-fresh-context",
    }
    return store, state, worker, path, _active_hop(state), ledger, donor


@pytest.mark.parametrize("empty_ledger", [False, True])
def test_resume_reacquires_proven_operator_new_chat_generation_one_before_send(
    tmp_path: Path, monkeypatch, empty_ledger: bool
):
    _store, state, worker, _path, hop, ledger, donor = (
        _prepare_operator_new_chat_pristine_sending(
            tmp_path,
            task_id=f"task-resume-operator-fresh-{int(empty_ledger)}",
            empty_ledger=empty_ledger,
        )
    )
    original = {
        "task_id": state["task_id"],
        "hop_id": hop["hop_id"],
        "request_id": hop["request_id"],
        "turn": hop["turn"],
        "prompt": hop["prompt"],
        "prompt_sha256": hop["prompt_sha256"],
        "generation": state["roles"]["PLAN"]["conversation_generation"],
    }
    client = SimpleNamespace(send_calls=0)

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.restart_calls = []
            self.fresh_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, conversation_id):
            self.backend_calls.append(conversation_id)
            raise AssertionError("proven fresh-context recovery must not depend on a bootstrap donor")

        async def fresh_chat(self, _state, role, *, url, clean_for_send=False):
            self.fresh_calls.append((role, url, clean_for_send))
            return AcquiredRole(
                client=client,
                page_id="WEB:operator-fresh-recovered",
                url=url,
                created=True,
                new_chat=True,
            )

        async def restart(self, _state, role, *, known_automated_draft=None):
            self.restart_calls.append((role, known_automated_draft))
            raise AssertionError("Fresh policy must not use persistent restart")

        async def branch_from_anchor(self, *_args, **_kwargs):
            raise AssertionError("proven fresh-context recovery must not branch from a donor")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    assert actions.backend_calls == []
    assert client.send_calls == 0
    assert state["task_id"] == original["task_id"]
    assert hop["hop_id"] == original["hop_id"]
    assert hop["request_id"] == original["request_id"]
    assert hop["turn"] == original["turn"]
    assert hop["prompt"] == original["prompt"]
    assert hop["prompt_sha256"] == original["prompt_sha256"]
    assert state["roles"]["PLAN"]["conversation_generation"] == original["generation"]
    current = ledger.get(original["request_id"])
    if empty_ledger:
        assert actions.restart_calls == []
        assert current is None
        assert control["status"] == "recovery_required"
        assert control["result"]["reason_code"] == "durable_send_provenance_missing"
        assert state["status"] == "BLOCKED"
        assert state["block_code"] == "durable_send_provenance_missing"
    else:
        assert actions.restart_calls == []
        assert actions.fresh_calls == [("PLAN", "https://chatgpt.com/", True)]
        assert control["status"] == "applied"
        assert control["result"]["action"] == "reacquire_preboundary_role"
        assert state["status"] == "RUNNING"
        assert state["block_code"] is None
        assert current is not None
        assert current.status is RequestStatus.NEW
        assert current.attempts == 0


def test_resume_operator_new_chat_provenance_mismatch_stays_fail_closed(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, _donor = (
        _prepare_operator_new_chat_pristine_sending(
            tmp_path, task_id="task-resume-operator-fresh-mismatch"
        )
    )
    state["controls"][0]["command"]["snapshot"]["active_request_id"] = "other-request"

    class Actions:
        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, *_args, **_kwargs):
            raise AssertionError("mismatched provenance must not inspect bootstrap context")

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "preboundary_context_unrecoverable"
    assert current is not None
    assert current.status is RequestStatus.NEW
    assert current.attempts == 0


def test_resume_operator_new_chat_with_crossed_durable_evidence_never_reacquires_fresh_context(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, ledger, _donor = (
        _prepare_operator_new_chat_pristine_sending(
            tmp_path, task_id="task-resume-operator-fresh-crossed"
        )
    )
    ledger.update(
        hop["request_id"],
        status=RequestStatus.SENDING,
        attempts=1,
        binding=PageBinding("WEB:crossed", hop["physical_role"]),
        baseline=MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset()),
        session_id_before="WEB:crossed",
    )

    class Actions:
        def __init__(self):
            self.bootstrap_calls = 0

        async def locate_owned(self, *_args, **_kwargs):
            return None

        async def backend_conversation(self, *_args, **_kwargs):
            self.bootstrap_calls += 1
            raise AssertionError("crossed durable evidence must not enter fresh-context bootstrap")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    assert actions.bootstrap_calls == 0
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"


def test_resume_operator_new_chat_with_attachments_never_transfers_preboundary_ownership(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, ledger, _donor = (
        _prepare_operator_new_chat_pristine_sending(
            tmp_path,
            task_id="task-resume-operator-fresh-attachment",
            empty_ledger=True,
        )
    )
    state["attachments"] = [
        {
            "path": "/tmp/operator-owned.txt",
            "name": "operator-owned.txt",
            "size": 1,
            "sha256": "0" * 64,
            "mime_type": "text/plain",
        }
    ]

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return None

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    assert ledger.get(hop["request_id"]) is None
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "durable_send_provenance_missing"


@pytest.mark.parametrize(
    ("context_source", "generation"),
    [("task_reuse", 0), (None, 1)],
)
def test_resume_donorless_fallback_rejects_nonlegacy_role_context(
    tmp_path: Path, context_source, generation
):
    _store, state, worker, _path, hop, ledger, _donor = _prepare_legacy_donorless_pristine_new(
        tmp_path, task_id=f"task-resume-nonlegacy-{generation}"
    )
    role = state["roles"]["PLAN"]
    role["context_source"] = context_source
    role["conversation_generation"] = generation

    class Actions:
        def __init__(self):
            self.backend_calls = 0
            self.branch_calls = 0

        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, _conversation_id):
            self.backend_calls += 1
            raise AssertionError("non-legacy role context must not use current bootstrap")

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("non-legacy role context must not branch")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    record = ledger.get(hop["request_id"])
    assert actions.backend_calls == 0
    assert actions.branch_calls == 0
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "preboundary_context_unrecoverable"
    assert record is not None
    assert record.status is RequestStatus.NEW
    assert record.attempts == 0


def test_resume_exact_selected_donor_failure_does_not_rebase_to_new_catalog_donor(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-donorless-bounded"
    )
    second = {
        "conversation_id": "33333333-3333-4333-8333-333333333333",
        "assistant_message_id": "44444444-4444-4444-8444-444444444444",
    }
    current = BootstrapCatalog(worker.config.repository_root).get("general-team-bootstrap")
    assert current is not None
    BootstrapCatalog(worker.config.repository_root).upsert({**current, "donors": [donor, second]})

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.branch_calls = []
            self.restart_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, conversation_id):
            self.backend_calls.append(conversation_id)
            raise AssertionError("Resume donor recovery should branch directly without full-history preflight")

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            raise BranchBootstrapError("direct branch unavailable")

        async def restart(self, _state, role, *, known_automated_draft=None):
            self.restart_calls.append((role, known_automated_draft))
            return AcquiredRole(
                client=SimpleNamespace(),
                page_id="WEB:resume-restart-fallback",
                url="https://chatgpt.com/",
                created=True,
                new_chat=True,
            )

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    record = ledger.get(hop["request_id"])
    child = _active_hop(state)
    assert actions.backend_calls == []
    assert actions.branch_calls == [
        ("PLAN", donor["conversation_id"], donor["assistant_message_id"]),
    ]
    assert all(call[1] != second["conversation_id"] for call in actions.branch_calls)
    assert actions.restart_calls == [("PLAN", hop["prompt"])]
    assert control["status"] == "applied"
    assert control["result"]["action"] == "restart_role_fallback"
    assert control["result"]["postcondition"] == "child_hop_appended"
    assert hop["state"] == "abandoned"
    assert child["hop_id"] == hop["hop_id"] + 1
    assert child["target_role"] == "PLAN"
    assert child["kind"] == "role_restart"
    assert state["roles"]["PLAN"]["constructor_sent_generation"] is None
    assert record is not None
    assert record.status is RequestStatus.FAILED_FINAL
    assert record.attempts == 0


def test_resume_unresolved_native_branch_falls_back_to_role_restart_before_blocking(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-unresolved-native"
    )
    unresolved_type = getattr(
        worker_module, "BranchTargetUnresolvedError", BranchBootstrapError
    )

    class Actions:
        def __init__(self):
            self.branch_calls = []
            self.restart_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def backend_conversation(self, conversation_id):
            assert conversation_id == donor["conversation_id"]
            return _bootstrap_graph(donor["assistant_message_id"])

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            raise unresolved_type("branch target remained provisional WEB identity")

        async def restart(self, _state, role, *, known_automated_draft=None):
            self.restart_calls.append((role, known_automated_draft))
            return AcquiredRole(
                client=SimpleNamespace(),
                page_id="WEB:unresolved-restart-fallback",
                url="https://chatgpt.com/",
                created=True,
                new_chat=True,
            )

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    record = ledger.get(hop["request_id"])
    child = _active_hop(state)
    assert actions.branch_calls == [
        ("PLAN", donor["conversation_id"], donor["assistant_message_id"])
    ]
    assert actions.restart_calls == [("PLAN", hop["prompt"])]
    assert control["status"] == "applied"
    assert control["result"]["action"] == "restart_role_fallback"
    assert state["block_code"] is None
    assert hop["state"] == "abandoned"
    assert child["kind"] == "role_restart"
    assert child["target_role"] == "PLAN"
    assert record is not None
    assert record.status is RequestStatus.FAILED_FINAL
    assert record.attempts == 0
    assert record.binding is None
    assert record.baseline is None
    assert record.receipt is None
    assert record.accepted_at is None


@pytest.mark.parametrize("model_ready", [False, True])
def test_resume_existing_online_tab_does_not_recheck_model(tmp_path: Path, model_ready):
    store, state, worker, path, hop, ledger, _ = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-model-gate",
    )
    state["controls"] = []
    state = _queue_blocked_resume(store, state, code="model_verification_blocked")
    request_id = hop["request_id"]
    record_before = ledger.get(request_id)
    role = state["roles"]["PLAN"]
    client = SimpleNamespace(verify_model_effort=AsyncMock(
        return_value="High",
        side_effect=None if model_ready else ModelVerificationError("Picker remains unavailable"),
    ))
    actions = FakeActions()
    actions.locate_owned = AsyncMock(return_value=AcquiredRole(
        client=client, page_id=role["page_id"], url=role["page_url"], created=False, new_chat=False,
    ))

    assert asyncio.run(worker._apply_control(state, actions, path)) is True
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_control(state, control, actions))

    # Whether the old picker would have succeeded is irrelevant: route to an
    # online tab must not open or verify model at each Resume/Send.
    client.verify_model_effort.assert_not_awaited()
    assert ledger.get(request_id) == record_before
    assert _active_hop(state)["request_id"] == request_id
    assert control["status"] == "applied"
    assert state["status"] == "RUNNING"
    assert state["block_code"] is None


def test_resume_reacquires_lost_bootstrap_role_for_pristine_new_request(tmp_path: Path):
    store, state, worker, path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-pristine-new"
    )
    original = {
        "task_id": state["task_id"],
        "team": state["team"],
        "hop_id": hop["hop_id"],
        "request_id": hop["request_id"],
        "turn": hop["turn"],
        "prompt": hop["prompt"],
        "prompt_sha256": hop["prompt_sha256"],
        "generation": state["roles"]["PLAN"]["conversation_generation"],
        "donor": dict(state["roles"]["PLAN"]["bootstrap_source_donor"]),
    }

    class Actions:
        def __init__(self):
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return AcquiredRole(
                client=SimpleNamespace(),
                page_id="WEB:presend-replacement",
                url="https://chatgpt.com/c/WEB:presend-replacement",
                created=True,
                new_chat=True,
            )

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(original["request_id"])
    role = state["roles"]["PLAN"]
    assert actions.branch_calls == [
        ("PLAN", donor["conversation_id"], donor["assistant_message_id"])
    ]
    assert control["status"] == "applied"
    assert control["result"]["outcome"] == "continued"
    assert control["result"]["action"] == "reacquire_preboundary_role"
    assert control["result"]["postcondition"] == "ownership_reacquired_before_send"
    assert state["status"] == "RUNNING"
    assert state["block_code"] is None
    assert role["page_id"] == "WEB:presend-replacement"
    assert role["page_url"] == "https://chatgpt.com/c/WEB:presend-replacement"
    assert role["online"] is True
    assert role["conversation_generation"] == original["generation"]
    assert role["bootstrap_source_donor"] == original["donor"]
    assert state["task_id"] == original["task_id"]
    assert state["team"] == original["team"]
    assert hop["hop_id"] == original["hop_id"]
    assert hop["request_id"] == original["request_id"]
    assert hop["turn"] == original["turn"]
    assert hop["prompt"] == original["prompt"]
    assert hop["prompt_sha256"] == original["prompt_sha256"]
    assert current is not None
    assert current.status is RequestStatus.NEW
    assert current.attempts == 0
    assert current.binding is None
    assert current.baseline is None
    assert current.receipt is None
    assert current.accepted_at is None



def test_resume_empty_ledger_dead_page_fails_closed_without_relocation_or_send(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-empty-ledger-dead-page"
    )
    ledger.path.write_text(
        json.dumps({"version": RequestLedger.VERSION, "records": {}}, indent=2),
        encoding="utf-8",
    )
    assert ledger.get(hop["request_id"]) is None
    original = {
        "task_id": state["task_id"],
        "team": state["team"],
        "hop_id": hop["hop_id"],
        "request_id": hop["request_id"],
        "turn": hop["turn"],
        "prompt": hop["prompt"],
        "prompt_sha256": hop["prompt_sha256"],
        "generation": state["roles"]["PLAN"]["conversation_generation"],
        "donor": dict(state["roles"]["PLAN"]["bootstrap_source_donor"]),
    }

    class Client:
        def __init__(self):
            self.binding = PageBinding("WEB:empty-ledger-replacement", hop["physical_role"])
            self.send_calls = 0
            self.current = SimpleNamespace(
                state=ChatGPTState.NEW_CHAT,
                page_id=self.binding.page_id,
                page_role=self.binding.role,
                page_task_id=state["task_id"],
                page_team=state["team"],
                composer_text="",
                composer_empty=True,
                manual_input_pending=False,
                attachment_markers=(),
                send_enabled=False,
                stop_visible=False,
                retry_visible=False,
                blocking_dialogs=(),
                messages=(),
                session_id="empty-ledger-session",
                conversation_url="https://chatgpt.com/c/WEB:empty-ledger-replacement",
                url="https://chatgpt.com/c/WEB:empty-ledger-replacement",
            )

        async def assert_ownership(self):
            return self.current

        async def set_text(self, text):
            self.current.composer_text = text
            self.current.composer_empty = False
            self.current.send_enabled = True
            self.current.state = ChatGPTState.DRAFT

        async def send(self, text, **kwargs):
            self.send_calls += 1
            assert kwargs["expected_task_id"] == state["task_id"]
            assert kwargs["expected_team"] == state["team"]
            baseline = capture_message_baseline(self.current.messages)
            self.current.messages = (
                MessageSnapshot("user", "u-empty-ledger", "t-empty-ledger", text, ()),
            )
            self.current.composer_text = ""
            self.current.composer_empty = True
            self.current.send_enabled = False
            self.current.state = ChatGPTState.SUBMITTING
            return SendReceipt(
                prompt=text,
                prompt_sha256=worker_module._sha(text),
                binding=self.binding,
                baseline=baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before="empty-ledger-session",
                user_message_id="u-empty-ledger",
                user_turn_id="t-empty-ledger",
            )

    client = Client()
    acquired = AcquiredRole(
        client=client,
        page_id=client.binding.page_id,
        url=client.current.url,
        created=True,
        new_chat=True,
    )

    class Actions:
        def __init__(self):
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            role = state["roles"]["PLAN"]
            if role.get("page_id") == client.binding.page_id and role.get("online") is True:
                return AcquiredRole(client, client.binding.page_id, client.current.url, False, False)
            return None

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return acquired

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    assert actions.branch_calls == []
    assert client.send_calls == 0
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "durable_send_provenance_missing"
    assert ledger.get(original["request_id"]) is None
    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "durable_send_provenance_missing"
    assert state["task_id"] == original["task_id"]
    assert state["team"] == original["team"]
    assert hop["hop_id"] == original["hop_id"]
    assert hop["request_id"] == original["request_id"]
    assert hop["turn"] == original["turn"]
    assert hop["prompt"] == original["prompt"]
    assert hop["prompt_sha256"] == original["prompt_sha256"]
    assert state["roles"]["PLAN"]["conversation_generation"] == original["generation"]
    assert state["roles"]["PLAN"]["bootstrap_source_donor"] == original["donor"]



def test_reacquired_pristine_request_crosses_send_boundary_exactly_once(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-pristine-send-once"
    )

    class Client:
        def __init__(self):
            self.binding = PageBinding("WEB:presend-replacement", "alpha-plan")
            self.send_calls = 0
            self.current = SimpleNamespace(
                state=ChatGPTState.NEW_CHAT,
                page_id=self.binding.page_id,
                page_role=self.binding.role,
                page_task_id=state["task_id"],
                page_team=state["team"],
                composer_text="",
                composer_empty=True,
                manual_input_pending=False,
                attachment_markers=(),
                send_enabled=False,
                stop_visible=False,
                retry_visible=False,
                blocking_dialogs=(),
                messages=(),
                logical_turn_ids=(),
                session_id="presend-session",
                conversation_url="https://chatgpt.com/c/WEB:presend-replacement",
                url="https://chatgpt.com/c/WEB:presend-replacement",
            )

        async def snapshot(self):
            return self.current

        async def assert_ownership(self):
            return self.current

        async def set_text(self, text):
            self.current.composer_text = text
            self.current.composer_empty = False
            self.current.send_enabled = True
            self.current.state = ChatGPTState.DRAFT

        async def send(self, text, **kwargs):
            self.send_calls += 1
            assert kwargs["expected_task_id"] == state["task_id"]
            assert kwargs["expected_team"] == state["team"]
            baseline = capture_message_baseline(self.current.messages)
            self.current.messages = (
                MessageSnapshot("user", "u-pristine", "t-pristine", text, ()),
            )
            self.current.composer_text = ""
            self.current.composer_empty = True
            self.current.send_enabled = False
            self.current.state = ChatGPTState.SUBMITTING
            return SendReceipt(
                prompt=text,
                prompt_sha256=worker_module._sha(text),
                binding=self.binding,
                baseline=baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before="presend-session",
                user_message_id="u-pristine",
                user_turn_id="t-pristine",
            )

    client = Client()
    acquired = AcquiredRole(
        client=client,
        page_id=client.binding.page_id,
        url=client.current.url,
        created=True,
        new_chat=True,
    )

    class Actions:
        def __init__(self):
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            role = state["roles"]["PLAN"]
            if role.get("page_id") == client.binding.page_id and role.get("online") is True:
                return AcquiredRole(client, client.binding.page_id, client.current.url, False, False)
            return None

        async def backend_conversation(self, conversation_id):
            assert conversation_id == donor["conversation_id"]
            return _bootstrap_graph(donor["assistant_message_id"])

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return acquired

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))
    before_send = ledger.get(hop["request_id"])
    assert before_send is not None
    assert before_send.status is RequestStatus.NEW
    assert before_send.attempts == 0

    asyncio.run(worker._sending(state, hop, actions))

    after_send = ledger.get(hop["request_id"])
    assert actions.branch_calls == [("PLAN", donor["conversation_id"], donor["assistant_message_id"])]
    assert client.send_calls == 1
    assert after_send is not None
    assert after_send.status is RequestStatus.SENT
    assert after_send.attempts == 1
    assert hop["state"] == "sent"
    assert hop["request_id"] == before_send.request_id
    assert state["roles"]["PLAN"]["conversation_generation"] == 1



def test_pristine_preboundary_recovery_survives_worker_restart(tmp_path: Path, monkeypatch):
    store, state, worker, path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-pristine-restart"
    )
    original_request_id = hop["request_id"]
    original_generation = state["roles"]["PLAN"]["conversation_generation"]

    class Actions:
        def __init__(self):
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return AcquiredRole(
                SimpleNamespace(),
                "WEB:restart-replacement",
                "https://chatgpt.com/c/WEB:restart-replacement",
                True,
                True,
            )

    actions = Actions()
    fresh_worker = worker_module.CDPAWorker(worker.config, store=store)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)

    recovered = asyncio.run(fresh_worker.advance(path, SimpleNamespace(pages=[])))

    recovered_hop = _active_hop(recovered)
    record = ledger.get(original_request_id)
    assert actions.branch_calls == [
        ("PLAN", donor["conversation_id"], donor["assistant_message_id"])
    ]
    assert recovered["controls"][-1]["status"] == "applied"
    assert recovered["controls"][-1]["result"]["postcondition"] == "ownership_reacquired_before_send"
    assert recovered_hop["request_id"] == original_request_id
    assert recovered_hop["state"] == "sending"
    assert recovered["roles"]["PLAN"]["conversation_generation"] == original_generation
    assert record is not None
    assert record.status is RequestStatus.NEW
    assert record.attempts == 0


def test_pristine_preboundary_recovery_without_any_ledger_record(tmp_path: Path, monkeypatch):
    store, state, worker, path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-pristine-no-ledger"
    )
    original_request_id = hop["request_id"]
    original_generation = state["roles"]["PLAN"]["conversation_generation"]
    Path(hop["ledger_path"]).unlink()
    assert ledger.get(original_request_id) is None
    state["block_code"] = "CONVERSATION_IDENTITY_MISMATCH"
    hop["errors"] = [
        "CONVERSATION_IDENTITY_MISMATCH: canonical conversation id is unavailable"
    ]
    state = store.save(path, state)
    hop = _active_hop(state)

    class Actions:
        def __init__(self):
            self.branch_calls = []

        async def locate_owned(self, _state, _role):
            return None

        async def branch_from_anchor(
            self, _state, role, *, source_conversation_id, assistant_message_id
        ):
            self.branch_calls.append((role, source_conversation_id, assistant_message_id))
            return AcquiredRole(
                SimpleNamespace(),
                "WEB:no-ledger-replacement",
                "https://chatgpt.com/c/WEB:no-ledger-replacement",
                True,
                True,
            )

    actions = Actions()
    fresh_worker = worker_module.CDPAWorker(worker.config, store=store)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)

    recovered = asyncio.run(fresh_worker.advance(path, SimpleNamespace(pages=[])))

    recovered_hop = _active_hop(recovered)
    assert actions.branch_calls == [
        ("PLAN", donor["conversation_id"], donor["assistant_message_id"])
    ]
    assert recovered["controls"][-1]["status"] == "applied"
    assert recovered["controls"][-1]["result"]["postcondition"] == "ownership_reacquired_before_send"
    assert recovered_hop["request_id"] == original_request_id
    assert recovered_hop["state"] == "sending"
    assert recovered["roles"]["PLAN"]["conversation_generation"] == original_generation


def test_pristine_preboundary_without_ledger_stays_closed_with_receipt(tmp_path: Path, monkeypatch):
    store, state, worker, path, hop, ledger, donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-no-ledger-with-receipt"
    )
    Path(hop["ledger_path"]).unlink()
    hop["receipt"] = {"user_message_id": "u-hidden", "user_turn_id": "t-hidden"}
    state = store.save(path, state)

    class Actions:
        async def locate_owned(self, _state, _role):
            raise AssertionError("fail-closed recovery must not touch pages")

    actions = Actions()
    fresh_worker = worker_module.CDPAWorker(worker.config, store=store)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)

    recovered = asyncio.run(fresh_worker.advance(path, SimpleNamespace(pages=[])))

    assert recovered["status"] == "BLOCKED"
    assert recovered["controls"][-1]["status"] == "recovery_required"
    assert recovered["controls"][-1]["result"]["reason_code"] == "durable_send_provenance_missing"


def test_manifest_pristine_pre_send_classifier(tmp_path: Path):
    _config, _store, state, worker = setup_task(
        tmp_path, task_id="task-manifest-pristine-classifier"
    )
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"
    role = state["roles"]["PLAN"]

    # No recorded pre-Send failure class yet: absence of evidence is not proof.
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    state["block_code"] = "CONVERSATION_IDENTITY_MISMATCH"
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is True

    hop["state"] = "sent"
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    hop["state"] = "sending"

    state["route_timeline"] = [{"hop_id": 99, "route": "DEV", "handoff": "prior work"}]
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    state["route_timeline"] = [{"hop_id": 1, "route": "PLAN", "kind": "role_restart"}]
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is True
    state["route_timeline"] = [{"hop_id": 1, "route": "PLAN", "kind": "resume_role_restart"}]
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is True
    state["route_timeline"] = [{"hop_id": 1, "route": "PLAN", "kind": "route_repair"}]
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    state["route_timeline"] = ["not-a-mapping"]
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    state["route_timeline"] = []

    prior = dict(hop)
    prior["hop_id"] = 99
    prior["receipt"] = {"user_message_id": "u-prior"}
    state["hops"].append(prior)
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    state["hops"].pop()
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is True

    hop["receipt"] = {"user_message_id": "u-1"}
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    hop["receipt"] = None

    hop["message_identity"] = {"user_message_id": "u-1"}
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    hop["message_identity"] = None

    original_hash = hop["prompt_sha256"]
    hop["prompt_sha256"] = "0" * 64
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    hop["prompt_sha256"] = original_hash

    role["page_url"] = "https://chatgpt.com/c/11111111-1111-4111-8111-111111111111"
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is False
    role["page_url"] = "https://chatgpt.com/"
    assert worker._manifest_proves_pristine_pre_send(state, hop, role) is True


def test_resume_missing_ledger_with_reissued_hop_record_fails_closed(tmp_path: Path):
    _config, store, state, worker = setup_task(
        tmp_path, task_id="task-resume-reissued-hop-record"
    )
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["state"] == "sending"
    constructor = worker_module.task_workflow_definitions(state, worker.config)["PLAN"][
        "system_prompt"
    ]
    ledger = RequestLedger(hop["ledger_path"])
    ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": state["manifest_path"],
        },
        role_prompt_hash=worker_module._sha(str(constructor)),
        request_id="reissued-request-id",
        render_request_marker=False,
    )
    assert ledger.get(hop["request_id"]) is None
    assert worker._ledger_records_exist_for_hop(hop["ledger_path"], hop) is True

    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="CONVERSATION_IDENTITY_MISMATCH",
        reason="identity verification failed before durable send",
    )
    applied = asyncio.run(worker._apply_control(state, FakeActions(), path))
    assert applied is True
    control = state["controls"][-1]
    actions = FakeActions()
    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert state["status"] == "BLOCKED"
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "durable_send_provenance_missing"
    assert actions.located_roles == []


@pytest.mark.parametrize("caller", ["sent_projection", "timeout_recovery"])
@pytest.mark.parametrize("evidence", ["new", "prompt_set", "missing", "unreadable", "ambiguous", "accepted"])
def test_preboundary_recovery_requires_exact_pristine_ledger(tmp_path, caller, evidence):
    _store, state, worker, _path, hop, ledger, _donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-preboundary-ledger-proof"
    )
    if evidence == "prompt_set":
        ledger.update(hop["request_id"], status=RequestStatus.PROMPT_SET)
    elif evidence in {"ambiguous", "accepted"}:
        binding = PageBinding("WEB:presend-live", hop["physical_role"])
        baseline = MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset())
        ledger.update(hop["request_id"], status=RequestStatus.SENDING, attempts=1,
                      binding=binding, baseline=baseline)
        if evidence == "accepted":
            receipt = SendReceipt(
                prompt=hop["prompt"], prompt_sha256=hop["prompt_sha256"], binding=binding,
                baseline=baseline, attempts=1, accepted_via="user_message_identity",
                session_id_before=None, user_message_id="u1", user_turn_id="t1",
            )
            ledger.update(hop["request_id"], status=RequestStatus.SENT, accepted_at=1.0,
                          receipt=receipt.to_dict())
    elif evidence == "missing":
        ledger.path.unlink()
    elif evidence == "unreadable":
        ledger.path.write_text("{", encoding="utf-8")
    ledger_before = ledger.path.read_bytes() if ledger.path.exists() else None
    action_before = state["active_action"]
    pristine = evidence in {"new", "prompt_set"}

    if caller == "sent_projection":
        hop["state"] = "sending"
        assert worker._reconcile_pristine_sent_projection(state, hop) is False
        hop["state"] = "sent"
        assert worker._reconcile_pristine_sent_projection(state, hop) is pristine
        assert bool(hop.get("pristine_sent_projection_reconciled_at")) is pristine
        assert hop["state"] == ("sending" if pristine else "sent")
        assert state["active_action"] == ("send" if pristine else action_before)
    else:
        hop["state"] = "sending"
        for exc in (RuntimeError("unrelated"), TimeoutError("connection closed")):
            assert worker._queue_preboundary_recovery(state, hop, exc) is False
            assert "preboundary_recovery" not in hop
        assert worker._queue_preboundary_recovery(state, hop, TimeoutError("composer")) is pristine
        assert (hop.get("preboundary_recovery") or {}).get("phase") == ("pending" if pristine else None)
        assert state["active_action"] == ("recover_preboundary" if pristine else action_before)
    assert (ledger.path.read_bytes() if ledger.path.exists() else None) == ledger_before

def test_pristine_resume_late_ledger_read_fault_fails_closed_before_owner_actions(tmp_path, monkeypatch):
    store, state, worker, path, hop, ledger, _donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-late-ledger-read-fault"
    )
    state = _queue_blocked_resume(
        store, store.save(path, state), code="CONVERSATION_IDENTITY_MISMATCH",
        reason="identity verification failed before durable send",
    )
    assert asyncio.run(worker._apply_control(state, FakeActions(), path)) is True
    control = state["controls"][-1]
    request_id = hop["request_id"]
    real_peek = RequestLedger.peek

    def faulty_peek(self, rid):
        if rid == request_id:
            raise OSError("injected late ledger read fault")
        return real_peek(self, rid)

    monkeypatch.setattr(RequestLedger, "peek", faulty_peek)
    ledger_before = ledger.path.read_bytes()
    actions = FakeActions()
    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert state["status"] == "BLOCKED"
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "request_ledger_unreadable"
    assert control["result"]["reason"] == "Resume could not read the exact durable Send request record."
    assert actions.located_roles == []
    assert ledger.path.read_bytes() == ledger_before
    assert (record := ledger.get(request_id)).status == RequestStatus.NEW and not record.attempts
    assert hop["request_id"] == request_id



def test_resume_holds_approval_evidence_on_otherwise_pristine_request(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, _donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-approval-evidence"
    )
    request_id = hop["request_id"]
    prepared = ledger.peek(request_id)
    assert prepared.pristine_before_dispatch()
    ledger.update(request_id, approval={"state": "pending", "request_id": request_id})
    ledger_before = ledger.path.read_bytes()
    control = state["controls"][-1]
    actions = FakeActions()

    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "durable_send_provenance_missing"
    assert state["status"] == "BLOCKED"
    assert _active_hop(state)["request_id"] == request_id
    assert actions.located_roles == []
    assert ledger.path.read_bytes() == ledger_before


def test_preboundary_classifier_rejects_nonpristine_and_crossed_records(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, _donor = _prepare_pristine_new_sending_record(
        tmp_path, task_id="task-resume-preboundary-negative"
    )
    pristine = ledger.get(hop["request_id"])
    assert pristine is not None
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is True
    assert worker._is_pristine_preboundary_sending_record(
        state, hop, replace(pristine, attempts=1)
    ) is False
    assert worker._is_pristine_preboundary_sending_record(
        state,
        hop,
        replace(pristine, binding=PageBinding("WEB:unexpected", hop["physical_role"])),
    ) is False
    assert worker._is_pristine_preboundary_sending_record(
        state, hop, replace(pristine, idempotency_key="0" * 64)
    ) is False
    original_mode = state.get("task_mode")
    state["task_mode"] = "independent"
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is False
    if original_mode is None:
        state.pop("task_mode", None)
    else:
        state["task_mode"] = original_mode
    original_prompt_hash = hop["prompt_sha256"]
    hop["prompt_sha256"] = "0" * 64
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is False
    hop["prompt_sha256"] = original_prompt_hash
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is True

    malformed_path = tmp_path / "malformed-ledger.json"
    malformed_ledger = RequestLedger(malformed_path)
    malformed = malformed_ledger.begin(
        role=hop["physical_role"],
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": "wrong-manifest",
        },
        role_prompt_hash=pristine.role_prompt_hash,
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    assert worker._is_pristine_preboundary_sending_record(state, hop, malformed) is False

    state["attachments"] = [
        {
            "path": "/tmp/unexpected.txt",
            "name": "unexpected.txt",
            "size": 1,
            "sha256": "a" * 64,
            "mime_type": "text/plain",
        }
    ]
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is False
    role = state["roles"][hop["target_role"]]
    generation = int(role.get("conversation_generation") or 0)
    role["attachments_uploaded_generation"] = generation
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is True
    role["attachments_uploaded_generation"] = generation + 1
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is False
    role["attachments_uploaded_generation"] = None
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is False
    state["attachments"] = []
    assert worker._is_pristine_preboundary_sending_record(state, hop, pristine) is True

    ledger.update(
        hop["request_id"],
        status=RequestStatus.SENDING,
        attempts=1,
        binding=PageBinding("WEB:bound", hop["physical_role"]),
        baseline=MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset()),
        session_id_before="session",
    )
    sending = ledger.get(hop["request_id"])
    assert sending is not None
    assert worker._is_pristine_preboundary_sending_record(state, hop, sending) is False

    ledger.update(
        hop["request_id"],
        status=RequestStatus.SENT,
        accepted_at=1.0,
        receipt=SendReceipt(
            prompt=sending.rendered_prompt,
            prompt_sha256=worker_module._sha(sending.rendered_prompt),
            binding=sending.binding,
            baseline=sending.baseline,
            attempts=1,
            accepted_via="user_message_identity",
            session_id_before="session",
            user_message_id="u-negative",
            user_turn_id="t-negative",
        ).to_dict(),
    )
    sent = ledger.get(hop["request_id"])
    assert sent is not None
    assert worker._is_pristine_preboundary_sending_record(state, hop, sent) is False

    ledger.update(
        hop["request_id"],
        status=RequestStatus.COMPLETED,
        response=MessageSnapshot(
            "assistant", "a-negative", "ta-negative", "done", ()
        ).to_dict(),
    )
    completed = ledger.get(hop["request_id"])
    assert completed is not None
    assert worker._is_pristine_preboundary_sending_record(state, hop, completed) is False


def _prepare_sending_record(tmp_path: Path, *, task_id: str, bootstrap=None, conversation_mode=None):
    _config, store, state, worker = setup_task(
        tmp_path, task_id=task_id, bootstrap=bootstrap, conversation_mode=conversation_mode,
    )
    path = Path(state["manifest_path"])
    hop = _active_hop(state)
    actions = FakeActions()
    if conversation_mode == "temporary":
        from test_cdpa_temporary_workflow import TemporaryWorkflowActions

        actions = TemporaryWorkflowActions()
    asyncio.run(worker._pre_send(state, hop, actions))
    baseline = MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset())
    binding = PageBinding("page-alpha-plan", "alpha-plan")
    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role="alpha-plan",
        prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"],
            "team": state["team"],
            "hop_id": hop["hop_id"],
            "manifest": state["manifest_path"],
        },
        role_prompt_hash="",
        request_id=hop["request_id"],
        render_request_marker=False,
    )
    ledger.update(
        record.request_id,
        status=RequestStatus.SENDING,
        attempts=1,
        binding=binding,
        baseline=baseline,
        session_id_before="exact",
    )
    state["roles"]["PLAN"].update(
        page_id=binding.page_id,
        page_url="https://chatgpt.com/c/exact",
        online=True,
    )
    hop["conversation_url"] = "https://chatgpt.com/c/exact"
    state = store.save(path, state)
    hop = _active_hop(state)
    return store, state, worker, path, hop, ledger, binding, baseline


def _resume_writer_attempt(
    worker, state, hop, page_id, attempt_state, *, text=None, task_id=None, role_key="PLAN", provisional=False,
    baseline_users=(),
):
    writer = ConversationWriterLease(worker.runtime_db)
    endpoint = state["browser_endpoint_id"]
    cdp_url, physical = worker._gate_c_endpoint_evidence(endpoint)
    binding_id = worker._gate_c_task_binding_id(state, "PLAN")
    document_id = state["roles"]["PLAN"].get("temporary_document_id")
    writer.bind(
        binding_id=binding_id, provider_id="chatgpt_web", endpoint_id=endpoint,
        endpoint_cdp_url=cdp_url, physical_browser_id=physical,
        page_target_identity=page_id,
        conversation_url=(
            "https://chatgpt.com/?temporary-chat=true" if document_id
            else "https://chatgpt.com/" if provisional else "https://chatgpt.com/c/exact"
        ),
        temporary_chat=bool(document_id), temporary_document_id=document_id,
        verified_new_chat=provisional, task_id=task_id or state["task_id"], role_key=role_key,
    )
    lease = writer.acquire(binding_id)
    key = f"browser-send:{hop['request_id']}"
    predecessor = None
    if attempt_state in {"successor", "ambiguous"}:
        previous, _ = writer.record_send_intent(
            lease, idempotency_key=key, text=hop["prompt"],
            baseline_last_user_message_id=None, baseline_user_turn_count=0,
        )
        predecessor = previous["attempt_id"]
        writer.transition_attempt(
            predecessor, "reconciled_absent" if attempt_state == "successor" else "submitted",
        )
        key += f":after:{predecessor}"
        attempt_state = "submitted"
    attempt, _ = writer.record_send_intent(
        lease, idempotency_key=key, text=text if text is not None else hop["prompt"],
        baseline_last_user_message_id=baseline_users[-1] if baseline_users else None,
        baseline_user_turn_count=len(baseline_users),
    )
    attempt_id = attempt["attempt_id"]
    if attempt_state != "intent_recorded":
        writer.transition_attempt(attempt_id, attempt_state)
    return writer, lease, attempt_id, predecessor


def _resume_test_receipt(record):
    return SendReceipt(
        prompt=record.rendered_prompt,
        prompt_sha256=worker_module._sha(record.rendered_prompt),
        binding=record.binding,
        baseline=record.baseline,
        attempts=1,
        accepted_via="exact_user_message",
        session_id_before=record.session_id_before,
        user_message_id="sent-user-message",
        user_turn_id="sent-user-turn",
    )


class _ResumeAcceptedPage(StopActions):
    def __init__(self, state, receipt):
        super().__init__()
        snapshot = _accepted_snapshot(receipt)
        snapshot.page_task_id = state["task_id"]
        snapshot.page_team = state["team"]
        snapshot.response_projection_active = False
        self.client = SimpleNamespace(
            binding=receipt.binding,
            assert_ownership=AsyncMock(return_value=snapshot),
            send=AsyncMock(side_effect=AssertionError("must never resend")),
        )
        self.page = AcquiredRole(
            self.client, receipt.binding.page_id, "https://chatgpt.com/c/exact",
            False, False,
        )

    async def locate_owned(self, *_args):
        return self.page


@pytest.mark.parametrize("attempt_state", ["intent_recorded", "submitted", "unconfirmed", "successor"])
def test_resume_settles_exact_durable_send_attempt_and_stop_releases(tmp_path, attempt_state):
    store, state, worker, path, hop, ledger, binding, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-writer-settlement",
    )
    writer, lease, attempt_id, predecessor = _resume_writer_attempt(
        worker, state, hop, binding.page_id, attempt_state, provisional=attempt_state == "unconfirmed",
    )
    if attempt_state != "successor":
        hop.update(send_attempt_id=attempt_id, conversation_binding_id=lease["binding_id"])
        state["roles"]["PLAN"]["conversation_binding_id"] = lease["binding_id"]
    request_id = hop["request_id"]
    receipt = _resume_test_receipt(ledger.peek(request_id))
    if attempt_state == "unconfirmed":
        receipt = replace(receipt, conversation_id="exact")
    payload = {**receipt.to_dict(), "legacy_metadata": "keep"}
    ledger.update(request_id, status=RequestStatus.SENT, accepted_at=1.0, receipt=payload)
    ledger_before = ledger.path.read_bytes()
    ledger_mtime = ledger.path.stat().st_mtime_ns
    before_predecessor = writer.db.get_command(predecessor) if predecessor else None
    state = _queue_blocked_resume(store, state, code="durable_send_provenance_missing")
    no_browser = SimpleNamespace(locate_owned=AsyncMock(side_effect=AssertionError("durable receipt is enough")))
    control = state["controls"][-1]

    asyncio.run(worker._recover_resume_control(state, control, no_browser))

    command = writer.db.get_command(attempt_id)
    assert command["payload"]["send_attempt"]["state"] == "reconciled_accepted"
    assert control["status"] == "applied"
    assert _active_hop(state)["send_attempt_id"] == attempt_id
    assert _active_hop(state)["conversation_binding_id"] == lease["binding_id"]
    assert _active_hop(state)["receipt"] == payload
    assert writer.get_binding(lease["binding_id"])["canonical_conversation_id"] == "exact"
    assert ledger.path.read_bytes() == ledger_before
    assert ledger.path.stat().st_mtime_ns == ledger_mtime
    no_browser.locate_owned.assert_not_awaited()
    if predecessor:
        assert writer.db.get_command(predecessor) == before_predecessor
    attempt_count = len(writer.list_binding_attempt_records(lease["binding_id"]))

    store.save(path, state)
    stop_actions = _ResumeAcceptedPage(state, receipt)
    stopped = stop(store, state, worker, stop_actions)
    assert stopped["cleanup"]["state"] == "STOP_RELEASED", stopped["cleanup"]["last_error"]
    stop_actions.client.send.assert_not_awaited()
    assert writer.db.get_command(attempt_id) == command
    assert len(writer.list_binding_attempt_records(lease["binding_id"])) == attempt_count
    assert ledger.path.read_bytes() == ledger_before


def test_resume_retries_writer_settlement_after_durable_acceptance(tmp_path, monkeypatch):
    store, state, worker, path, hop, ledger, binding, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-writer-crash-seam",
    )
    writer, _, attempt_id, _ = _resume_writer_attempt(worker, state, hop, binding.page_id, "submitted")
    request_id = hop["request_id"]
    actions = _ResumeAcceptedPage(state, _resume_test_receipt(ledger.peek(request_id)))
    state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
    control = state["controls"][-1]

    def fail_settlement(*_args, **_kwargs):
        assert ledger.peek(request_id).status is RequestStatus.SENT
        raise ConversationLeaseError("WRITER_LEASE_BUSY", "simulated settlement interruption")

    with monkeypatch.context() as patch:
        patch.setattr(ConversationWriterLease, "transition_attempt", fail_settlement)
        asyncio.run(worker._recover_resume_control(state, control, actions))
    actions.client.send.assert_not_awaited()
    assert control["result"]["reason_code"] == "WRITER_LEASE_BUSY"
    assert _active_hop(state)["state"] == "sending"
    assert ledger.peek(request_id).receipt["user_message_id"] == "sent-user-message"
    assert writer.db.get_command(attempt_id)["payload"]["send_attempt"]["state"] == "submitted"
    ledger_before = ledger.path.read_bytes()

    no_browser = SimpleNamespace(locate_owned=AsyncMock(side_effect=AssertionError("durable receipt is enough")))
    resumed = _queue_blocked_resume(store, state, code="WRITER_LEASE_BUSY")
    control = resumed["controls"][-1]
    restarted = worker_module.CDPAWorker(worker.config, store=store)
    asyncio.run(restarted._recover_resume_control(resumed, control, no_browser))

    no_browser.locate_owned.assert_not_awaited()
    assert control["status"] == "applied"
    assert writer.db.get_command(attempt_id)["payload"]["send_attempt"]["state"] == "reconciled_accepted"
    assert ledger.path.read_bytes() == ledger_before


def test_resume_preintent_lease_error_is_a_failed_recovery(tmp_path, monkeypatch):
    store, state, worker, _, _, ledger, _, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-preintent-lease-error",
    )
    ledger.path.unlink()
    state = _queue_blocked_resume(store, state)
    control = state["controls"][-1]
    monkeypatch.setattr(worker, "_recover_preintent_writer_mismatch", AsyncMock(
        side_effect=ConversationLeaseError("WRITER_LEASE_QUARANTINED", "pre-intent writer is quarantined"),
    ))

    asyncio.run(worker._recover_resume_control(state, control, FakeActions()))

    assert control["result"]["outcome"] == "failed"
    assert control["result"]["reason_code"] == "resume_recovery_failed"


def test_resume_settlement_resolves_quarantine_and_requires_winner_baseline(tmp_path):
    store, state, worker, _, hop, ledger, binding, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-quarantine-settlement",
    )
    writer, loser, attempt_id, _ = _resume_writer_attempt(
        worker, state, hop, binding.page_id, "submitted", provisional=True,
    )
    binding_id = loser["binding_id"]
    url = "https://chatgpt.com/c/exact"
    writer.bind(
        binding_id="winner", provider_id="chatgpt_web", endpoint_id=loser["endpoint_id"],
        endpoint_cdp_url=writer.get_binding(binding_id)["endpoint_cdp_url"],
        physical_browser_id=writer.get_binding(binding_id)["physical_browser_id"],
        page_target_identity="winner-page", conversation_url=url, verified_new_chat=False,
        task_id="winner-task", role_key="PLAN",
    )
    winner = writer.acquire("winner")
    assert writer.get_binding("winner")["baseline_required"] is False
    with pytest.raises(ConversationLeaseError, match="collided"):
        writer.rekey(binding_id, url)
    receipt = replace(_resume_test_receipt(ledger.peek(hop["request_id"])), conversation_id="exact")
    ledger.update(hop["request_id"], status=RequestStatus.SENT, accepted_at=1.0, receipt=receipt.to_dict())
    state = _queue_blocked_resume(store, state)
    control = state["controls"][-1]

    asyncio.run(worker._recover_resume_control(state, control, FakeActions()))

    assert control["status"] == "applied", control["result"]
    assert writer.db.get_command(attempt_id)["payload"]["send_attempt"]["state"] == "reconciled_accepted"
    assert writer.get_binding(binding_id)["binding_status"] == "sealed"
    assert writer.get_binding("winner")["baseline_required"] is True
    assert writer.acquire("winner")["lease_epoch"] == winner["lease_epoch"]


def test_resume_same_page_continuation_settles_intent_recorded(tmp_path):
    store, state, worker, _, hop, ledger, binding, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-writer-owned-draft",
    )
    writer, _, attempt_id, _ = _resume_writer_attempt(
        worker, state, hop, binding.page_id, "intent_recorded",
    )
    request_id = hop["request_id"]
    record = ledger.update(
        request_id, error="ComposerConflictError: composer changed or became unavailable inside the atomic send boundary",
    )
    receipt = _resume_test_receipt(record)
    actions = _ResumeAcceptedPage(state, receipt)
    snapshot = actions.client.assert_ownership.return_value
    snapshot.messages = ()
    snapshot.logical_turn_ids = ()
    snapshot.composer_text = record.rendered_prompt
    snapshot.send_enabled = True
    actions.client.send.side_effect = None
    actions.client.send.return_value = receipt
    state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
    control = state["controls"][-1]

    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert control["status"] == "applied", control["result"]
    assert control["result"]["postcondition"] == "draft_accepted_once"
    actions.client.send.assert_awaited_once()
    assert ledger.peek(request_id).receipt == receipt.to_dict()
    assert ledger.peek(request_id).attempts == 1
    assert writer.db.get_command(attempt_id)["payload"]["send_attempt"]["state"] == "reconciled_accepted"


@pytest.mark.parametrize(
    "mismatch", ["text", "page", "binding", "task", "role", "epoch", "stale_id", "absent", "ambiguous"],
)
@pytest.mark.parametrize("already_sent", [False, True])
def test_resume_writer_mismatch_preserves_both_stores(tmp_path, mismatch, already_sent):
    store, state, worker, _, hop, ledger, binding, _ = _prepare_sending_record(
        tmp_path, task_id="task-resume-writer-mismatch",
    )
    attempt_state = {
        "absent": "reconciled_absent", "stale_id": "successor", "ambiguous": "ambiguous",
    }.get(mismatch, "submitted")
    writer, lease, attempt_id, predecessor = _resume_writer_attempt(
        worker, state, hop, "other-page" if mismatch == "page" else binding.page_id,
        attempt_state, text="foreign prompt" if mismatch == "text" else None,
        task_id="foreign-task" if mismatch == "task" else None,
        role_key="DEV" if mismatch == "role" else "PLAN",
    )
    if mismatch == "binding":
        state["roles"]["PLAN"]["conversation_binding_id"] = "different-binding"
    elif mismatch == "epoch":
        hop["writer_lease_epoch"] = lease["lease_epoch"] + 1
    elif mismatch == "stale_id":
        hop["send_attempt_id"] = predecessor
    request_id = hop["request_id"]
    receipt = _resume_test_receipt(ledger.peek(request_id))
    actions = _ResumeAcceptedPage(state, receipt)
    if already_sent:
        ledger.update(request_id, status=RequestStatus.SENT, accepted_at=1.0, receipt=receipt.to_dict())
        actions.locate_owned = AsyncMock(side_effect=AssertionError("durable receipt is enough"))
    ledger_before = ledger.path.read_bytes()
    command_before = writer.db.get_command(attempt_id)
    predecessor_before = writer.db.get_command(predecessor) if predecessor else None
    binding_before = writer.get_binding(lease["binding_id"])
    state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
    control = state["controls"][-1]

    asyncio.run(worker._recover_resume_control(state, control, actions))

    assert control["result"]["outcome"] == ("recovery_required" if already_sent else "failed")
    if not already_sent:
        assert control["result"]["reason_code"] == "resume_recovery_failed"
    assert _active_hop(state)["state"] == "sending"
    assert writer.db.get_command(attempt_id) == command_before
    if predecessor:
        assert writer.db.get_command(predecessor) == predecessor_before
    assert writer.get_binding(lease["binding_id"]) == binding_before
    assert ledger.path.read_bytes() == ledger_before
    actions.client.send.assert_not_awaited()


def test_resume_sending_hop_consumes_exact_durable_sent_receipt_without_page_or_resend(
    tmp_path: Path,
):
    store, state, worker, _path, hop, ledger, binding, baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-sent-receipt"
    )
    sending = ledger.get(hop["request_id"])
    assert sending is not None
    receipt = SendReceipt(
        prompt=sending.rendered_prompt,
        prompt_sha256=worker_module._sha(sending.rendered_prompt),
        binding=binding,
        baseline=baseline,
        attempts=1,
        accepted_via="exact_user_message",
        session_id_before=sending.session_id_before,
        user_message_id="sent-user-message",
        user_turn_id="sent-user-turn",
    )
    ledger.update(
        hop["request_id"],
        status=RequestStatus.SENT,
        accepted_at=1.0,
        receipt=receipt.to_dict(),
    )
    state = _queue_blocked_resume(
        store,
        state,
        code="durable_send_provenance_missing",
        reason="accepted receipt exists while hop is still labeled sending",
    )
    hop = _active_hop(state)

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            raise AssertionError("exact durable SENT receipt must not inspect or resend the page")

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "applied"
    assert control["result"]["action"] == "observe_progress"
    assert current is not None
    assert current.status is RequestStatus.SENT
    assert current.attempts == 1
    assert hop["state"] == "waiting"
    assert state["active_action"] == "wait_response"


def test_resume_raw_listen_streaming_does_not_promote_ambiguous_sending(tmp_path: Path):
    store, state, worker, path, hop, ledger, binding, _baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-ignore-listen-streaming"
    )
    state = _queue_blocked_resume(
        store,
        state,
        code="sending_provenance_ambiguous",
        reason="post-click acceptance is unproven",
    )
    hop = _active_hop(state)

    snapshot = SimpleNamespace(
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        send_enabled=False,
        stop_visible=True,
        session_id="exact",
        url="https://chatgpt.com/c/exact",
        conversation_url="https://chatgpt.com/c/exact",
    )

    class Client:
        def __init__(self):
            self.binding = binding

        async def assert_ownership(self):
            return snapshot

        async def install_page_observer(self):
            return None

        def page_observation(self):
            return {"status": "IS_STREAMING"}

        async def clear_exact_owned_composer(self, *_args, **_kwargs):
            return False

    client = Client()

    class Actions:
        async def locate_owned(self, _state, _role):
            return AcquiredRole(
                client, binding.page_id, "https://chatgpt.com/c/exact", False, False
            )

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None and current.status is RequestStatus.SENDING
    assert current.receipt is None


def _prepare_lost_sending_record(tmp_path: Path, *, task_id: str, error: str | None, conversation_mode=None):
    store, state, worker, path, hop, ledger, binding, baseline = _prepare_sending_record(
        tmp_path, task_id=task_id, conversation_mode=conversation_mode,
    )
    donor = {
        "conversation_id": "unused-fresh-context",
        "assistant_message_id": "unused-fresh-context",
    }
    role = state["roles"]["PLAN"]
    role.update(
        context_source="fresh",
        conversation_generation=1,
        page_url="https://chatgpt.com/c/WEB:lost-sending",
        online=False,
        status="offline",
        last_error="page_missing",
    )
    role.pop("bootstrap_source_donor", None)
    state.pop("bootstrap", None)
    state["context_policy"] = "fresh"
    hop["conversation_url"] = "https://chatgpt.com/c/WEB:lost-sending"
    ledger.update(
        hop["request_id"],
        session_id_before="WEB:lost-sending",
        error=error,
    )
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="durable_send_ambiguous",
        reason="SENDING persisted after provisional page disappeared",
    )
    return store, state, worker, path, _active_hop(state), ledger, donor, binding, baseline


def _backend_long_user_graph(user_message_id: str, prompt: str):
    def node(message_id, role, text, *, parent=None, children=()):
        return {
            "id": message_id,
            "message": {
                "id": message_id,
                "author": {"role": role},
                "recipient": "all",
                "content": {"content_type": "text", "parts": [text]},
            },
            "parent": parent,
            "children": list(children),
        }

    return {
        "current_node": user_message_id,
        "mapping": {
            "u-old": node("u-old", "user", "historical", children=("a-old",)),
            "a-old": node("a-old", "assistant", "old answer", parent="u-old", children=("u-base",)),
            "u-base": node("u-base", "user", "recent", parent="a-old", children=("a-base",)),
            "a-base": node("a-base", "assistant", "recent answer", parent="u-base", children=(user_message_id,)),
            user_message_id: node(user_message_id, "user", prompt, parent="a-base"),
        },
    }


def _prepare_provisional_canonical_sending(tmp_path: Path, *, task_id: str):
    store, state, worker, path, hop, ledger, binding, baseline = _prepare_sending_record(
        tmp_path, task_id=task_id
    )
    provisional_url = "https://chatgpt.com/c/WEB:provisional-sending"
    ledger.update(
        hop["request_id"],
        baseline=baseline,
        session_id_before="WEB:provisional-sending",
        error="SendRecoveryError: acceptance observation was interrupted",
    )
    state["roles"]["PLAN"].update(
        page_url=provisional_url,
        online=True,
        status="active",
        last_error=None,
    )
    hop["conversation_url"] = provisional_url
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="durable_send_ambiguous",
        reason="same bound page canonicalized after markerless Send",
    )
    return store, state, worker, path, _active_hop(state), ledger, binding, baseline


def _backend_fresh_user_graph(user_message_id: str, prompt: str):
    def node(message_id, role, text, *, parent=None, children=(), recipient="all"):
        return {
            "id": message_id,
            "message": {
                "id": message_id,
                "author": {"role": role},
                "recipient": recipient,
                "content": {"content_type": "text", "parts": [text]},
            },
            "parent": parent,
            "children": list(children),
        }

    return {
        "current_node": "a-final",
        "mapping": {
            "client-created-root": {
                "id": "client-created-root",
                "message": None,
                "parent": None,
                "children": [user_message_id],
            },
            user_message_id: node(
                user_message_id,
                "user",
                prompt,
                parent="client-created-root",
                children=("a-call",),
            ),
            "a-call": node(
                "a-call",
                "assistant",
                "call",
                parent=user_message_id,
                children=("tool",),
                recipient="web.run",
            ),
            "tool": node(
                "tool",
                "tool",
                "result",
                parent="a-call",
                children=("u-internal",),
                recipient="assistant",
            ),
            "u-internal": node(
                "u-internal",
                "user",
                "continue",
                parent="tool",
                children=("a-final",),
            ),
            "a-final": node("a-final", "assistant", "done", parent="u-internal"),
        },
    }


def _backend_donor_user_graph(
    donor_assistant_id: str,
    accepted_user_id: str,
    accepted_prompt: str,
    *,
    donor_on_branch: bool = True,
    second_human_after_anchor: bool = False,
):
    def node(message_id, role, text, *, parent=None, children=(), recipient="all"):
        return {
            "id": message_id,
            "message": {
                "id": message_id,
                "author": {"role": role},
                "recipient": recipient,
                "content": {"content_type": "text", "parts": [text]},
            },
            "parent": parent,
            "children": list(children),
        }

    branch_donor = donor_assistant_id if donor_on_branch else "33333333-3333-4333-8333-333333333333"
    mapping = {
        "client-created-root": {
            "id": "client-created-root",
            "message": None,
            "parent": None,
            "children": ["u-inherited"],
        },
        "u-inherited": node(
            "u-inherited",
            "user",
            "inherited bootstrap request",
            parent="client-created-root",
            children=(branch_donor,),
        ),
        branch_donor: node(
            branch_donor,
            "assistant",
            "inherited bootstrap answer",
            parent="u-inherited",
            children=(accepted_user_id,),
        ),
        accepted_user_id: node(
            accepted_user_id,
            "user",
            accepted_prompt,
            parent=branch_donor,
            children=("a-final",),
        ),
        "a-final": node(
            "a-final",
            "assistant",
            "done",
            parent=accepted_user_id,
        ),
    }
    current_node = "a-final"
    if not donor_on_branch:
        mapping[donor_assistant_id] = node(
            donor_assistant_id,
            "assistant",
            "off-branch donor",
            parent="u-off-branch",
        )
    if second_human_after_anchor:
        mapping["a-final"]["children"] = ["u-followup"]
        mapping["u-followup"] = node(
            "u-followup",
            "user",
            "manual follow-up",
            parent="a-final",
        )
        current_node = "u-followup"
    return {"current_node": current_node, "mapping": mapping}


def test_provisional_sending_bootstrap_donor_anchor_excludes_only_proven_inherited_history(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, ledger, binding, baseline = (
        _prepare_provisional_canonical_sending(
            tmp_path, task_id="task-resume-provisional-donor-accepted"
        )
    )
    assert not baseline.message_ids
    assert not baseline.user_message_ids
    donor = {
        "conversation_id": "11111111-1111-4111-8111-111111111111",
        "assistant_message_id": "22222222-2222-4222-8222-222222222222",
    }
    state["roles"]["PLAN"]["bootstrap_source_donor"] = dict(donor)
    conversation_id = "77777777-7777-4777-8777-777777777777"
    canonical_url = f"https://chatgpt.com/c/{conversation_id}"
    accepted_user = "88888888-8888-4888-8888-888888888888"
    backend_prompt = hop["prompt"].replace(" ", "\u00a0", 1)
    snapshot = SimpleNamespace(
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(
            MessageSnapshot("assistant", donor["assistant_message_id"], "turn-donor", "bootstrap prefix", ()),
            MessageSnapshot("user", accepted_user, "turn-user", backend_prompt, ()),
        ),
        send_enabled=False,
        stop_visible=False,
        session_id=conversation_id,
        url=canonical_url,
        conversation_url=canonical_url,
    )

    class Client:
        def __init__(self):
            self.binding = binding

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            raise AssertionError("donor-proven accepted SENDING must never replay Send")

    client = Client()

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.reopen_calls = 0
            self.branch_calls = 0

        async def locate_owned(self, _state, _role):
            return AcquiredRole(client, binding.page_id, canonical_url, False, False)

        async def backend_conversation(self, observed_conversation_id):
            self.backend_calls.append(observed_conversation_id)
            return _backend_donor_user_graph(
                donor["assistant_message_id"], accepted_user, backend_prompt
            )

        async def reopen(self, *_args, **_kwargs):
            self.reopen_calls += 1
            raise AssertionError("donor-proven accepted SENDING must not reopen")

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("donor-proven accepted SENDING must not branch")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "applied"
    assert current is not None and current.status is RequestStatus.SENT
    assert current.attempts == 1
    receipt = SendReceipt.from_dict(current.receipt)
    assert receipt.user_message_id == accepted_user
    assert receipt.conversation_id == conversation_id
    assert hop["state"] == "waiting"
    assert actions.backend_calls == []
    assert actions.reopen_calls == 0
    assert actions.branch_calls == 0


@pytest.mark.parametrize(
    "mode",
    [
        "donor_missing",
        "donor_wrong_branch",
        "malformed_donor",
        "changed_prompt",
        "second_human_after_anchor",
    ],
)
def test_provisional_sending_bootstrap_donor_provenance_remains_fail_closed(
    tmp_path: Path,
    mode: str,
):
    case_dir = tmp_path / mode
    case_dir.mkdir()
    _store, state, worker, _path, hop, ledger, binding, _baseline = (
        _prepare_provisional_canonical_sending(
            case_dir, task_id=f"task-resume-provisional-donor-{mode}"
        )
    )
    donor = {
        "conversation_id": "11111111-1111-4111-8111-111111111111",
        "assistant_message_id": "22222222-2222-4222-8222-222222222222",
    }
    if mode == "donor_missing":
        donor["assistant_message_id"] = "44444444-4444-4444-8444-444444444444"
    state["roles"]["PLAN"]["bootstrap_source_donor"] = (
        {"assistant_message_id": donor["assistant_message_id"]}
        if mode == "malformed_donor"
        else dict(donor)
    )
    conversation_id = "99999999-9999-4999-8999-999999999999"
    canonical_url = f"https://chatgpt.com/c/{conversation_id}"
    snapshot = SimpleNamespace(
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        send_enabled=False,
        stop_visible=False,
        session_id=conversation_id,
        url=canonical_url,
        conversation_url=canonical_url,
    )

    class Client:
        def __init__(self):
            self.binding = binding

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            raise AssertionError("ambiguous donor SENDING must never replay Send")

    client = Client()

    class Actions:
        async def locate_owned(self, _state, _role):
            return AcquiredRole(client, binding.page_id, canonical_url, False, False)

        async def backend_conversation(self, _observed_conversation_id):
            prompt = hop["prompt"]
            if mode == "changed_prompt":
                prompt += " changed"
            graph_donor = donor["assistant_message_id"]
            if mode == "donor_missing":
                graph_donor = "55555555-5555-4555-8555-555555555555"
            return _backend_donor_user_graph(
                graph_donor,
                "88888888-8888-4888-8888-888888888888",
                prompt,
                donor_on_branch=(mode != "donor_wrong_branch"),
                second_human_after_anchor=(mode == "second_human_after_anchor"),
            )

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None and current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None


def test_provisional_sending_same_page_canonical_backend_acceptance_is_consumed_without_send(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, ledger, binding, baseline = (
        _prepare_provisional_canonical_sending(
            tmp_path, task_id="task-resume-provisional-canonical-accepted"
        )
    )
    conversation_id = "77777777-7777-4777-8777-777777777777"
    canonical_url = f"https://chatgpt.com/c/{conversation_id}"
    accepted_user = "88888888-8888-4888-8888-888888888888"
    backend_prompt = hop["prompt"].replace(" ", "\u00a0", 1)
    snapshot = SimpleNamespace(
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(
            MessageSnapshot("user", accepted_user, "turn-user", backend_prompt, ()),
        ),
        send_enabled=False,
        stop_visible=True,
        session_id=conversation_id,
        url=canonical_url,
        conversation_url=canonical_url,
    )

    class Client:
        def __init__(self):
            self.binding = binding
            self.send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            self.send_calls += 1
            raise AssertionError("accepted provisional SENDING must never replay Send")

    client = Client()

    class Actions:
        def __init__(self):
            self.locate_calls = 0
            self.backend_calls = []
            self.reopen_calls = 0
            self.branch_calls = 0

        async def locate_owned(self, _state, _role):
            self.locate_calls += 1
            return AcquiredRole(client, binding.page_id, canonical_url, False, False)

        async def backend_conversation(self, observed_conversation_id):
            self.backend_calls.append(observed_conversation_id)
            return _backend_fresh_user_graph(accepted_user, backend_prompt)

        async def reopen(self, *_args, **_kwargs):
            self.reopen_calls += 1
            raise AssertionError("accepted provisional SENDING must not reopen")

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("accepted provisional SENDING must not branch/New Chat")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert actions.locate_calls == 1
    assert actions.backend_calls == []
    assert actions.reopen_calls == 0
    assert actions.branch_calls == 0
    assert client.send_calls == 0
    assert control["status"] == "applied"
    assert control["result"]["action"] == "observe_progress"
    assert current is not None
    assert current.status is RequestStatus.SENT
    assert current.attempts == 1
    receipt = SendReceipt.from_dict(current.receipt)
    assert receipt.binding == binding
    assert receipt.baseline == baseline
    assert receipt.session_id_before == "WEB:provisional-sending"
    assert receipt.user_message_id == accepted_user
    assert receipt.conversation_id == conversation_id
    assert hop["state"] == "waiting"
    assert hop["conversation_url"] == canonical_url
    assert state["roles"]["PLAN"]["page_url"] == canonical_url
    assert state["roles"]["PLAN"]["page_id"] == binding.page_id


@pytest.mark.parametrize(
    "mode",
    ["canonical_mismatch", "changed_prompt", "multiple_humans", "missing_provenance"],
)
def test_provisional_sending_without_unique_same_page_backend_provenance_fails_closed(
    tmp_path: Path,
    mode: str,
):
    case_dir = tmp_path / mode
    case_dir.mkdir()
    _store, state, worker, _path, hop, ledger, binding, _baseline = (
        _prepare_provisional_canonical_sending(
            case_dir, task_id=f"task-resume-provisional-{mode}"
        )
    )
    conversation_id = "99999999-9999-4999-8999-999999999999"
    canonical_url = f"https://chatgpt.com/c/{conversation_id}"
    snapshot_url = canonical_url
    snapshot_session = conversation_id
    if mode == "canonical_mismatch":
        snapshot_session = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        snapshot_url = f"https://chatgpt.com/c/{snapshot_session}"
    snapshot = SimpleNamespace(
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text=hop["prompt"],
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        send_enabled=True,
        stop_visible=False,
        session_id=snapshot_session,
        url=snapshot_url,
        conversation_url=snapshot_url,
    )

    class Client:
        def __init__(self):
            self.binding = binding
            self.send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            self.send_calls += 1
            raise AssertionError("unproven provisional SENDING must never replay Send")

    client = Client()

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.reopen_calls = 0
            self.branch_calls = 0

        async def locate_owned(self, _state, _role):
            return AcquiredRole(client, binding.page_id, canonical_url, False, False)

        async def backend_conversation(self, observed_conversation_id):
            self.backend_calls.append(observed_conversation_id)
            if mode == "missing_provenance":
                raise worker_module.BackendNotReadyError(
                    "exact new user message is not materialized yet"
                )
            backend_prompt = hop["prompt"]
            if mode == "changed_prompt":
                backend_prompt += " changed"
            graph = _backend_fresh_user_graph("u-accepted", backend_prompt)
            if mode == "multiple_humans":
                graph["mapping"]["u-accepted"]["children"] = ["a-followup"]
                graph["mapping"]["a-followup"] = {
                    "id": "a-followup",
                    "message": {
                        "id": "a-followup",
                        "author": {"role": "assistant"},
                        "recipient": "all",
                        "content": {"content_type": "text", "parts": ["answer"]},
                    },
                    "parent": "u-accepted",
                    "children": ["u-followup"],
                }
                graph["mapping"]["u-followup"] = {
                    "id": "u-followup",
                    "message": {
                        "id": "u-followup",
                        "author": {"role": "user"},
                        "recipient": "all",
                        "content": {"content_type": "text", "parts": ["manual follow-up"]},
                    },
                    "parent": "a-followup",
                    "children": [],
                }
                graph["current_node"] = "u-followup"
            return graph

        async def reopen(self, *_args, **_kwargs):
            self.reopen_calls += 1
            raise AssertionError("unproven provisional SENDING must not reopen")

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("unproven provisional SENDING must not branch/New Chat")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert client.send_calls == 0
    assert actions.reopen_calls == 0
    assert actions.branch_calls == 0
    assert current is not None
    assert current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None
    assert hop["conversation_url"] == "https://chatgpt.com/c/WEB:provisional-sending"
    assert state["roles"]["PLAN"]["page_url"] == "https://chatgpt.com/c/WEB:provisional-sending"


def test_lost_sending_page_without_positive_proof_stays_ambiguous_without_tab_churn(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, ledger, _donor, binding, _baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-lost-sending-ambiguous",
            error="SendRecoveryError: transport outcome unknown",
        )
    )

    class Actions:
        def __init__(self):
            self.locate_calls = 0
            self.reopen_calls = 0
            self.branch_calls = 0
            self.backend_calls = 0

        async def locate_owned(self, _state, _role):
            self.locate_calls += 1
            return None

        async def reopen(self, *_args, **_kwargs):
            self.reopen_calls += 1
            raise AssertionError("ambiguous SENDING must not reopen or recreate a tab")

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("ambiguous SENDING must not branch a replacement tab")

        async def backend_conversation(self, *_args, **_kwargs):
            self.backend_calls += 1
            raise AssertionError("provisional WEB identity has no canonical backend target")

    actions = Actions()
    first_control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, first_control, actions))
    second_control = {"role": "PLAN", "result": {"before": {}}}
    asyncio.run(worker._recover_resume_sending(state, hop, second_control, actions))

    current = ledger.get(hop["request_id"])
    assert first_control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert second_control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert actions.locate_calls == 2
    assert actions.reopen_calls == 0
    assert actions.branch_calls == 0
    assert actions.backend_calls == 0
    assert state["roles"]["PLAN"]["page_id"] == binding.page_id
    assert current is not None
    assert current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None


def test_lost_sending_without_exact_page_fails_closed_without_graph_fetch(tmp_path: Path):
    store, state, worker, path, hop, ledger, binding, baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-backend-accepted"
    )
    conversation_id = "33333333-3333-4333-8333-333333333333"
    accepted_user = "44444444-4444-4444-8444-444444444444"
    baseline = MessageBaseline(
        frozenset({"u-base", "a-base"}),
        frozenset(),
        frozenset({"a-base"}),
        frozenset({"u-base"}),
    )
    ledger.update(
        hop["request_id"],
        baseline=baseline,
        session_id_before=conversation_id,
        error="SendRecoveryError: acceptance observation was interrupted",
    )
    state["roles"]["PLAN"].update(
        page_url=f"https://chatgpt.com/c/{conversation_id}",
        online=False,
        status="offline",
        last_error="page_missing",
    )
    hop["conversation_url"] = f"https://chatgpt.com/c/{conversation_id}"
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="durable_send_ambiguous",
        reason="lost page after SENDING",
    )
    hop = _active_hop(state)

    class Actions:
        def __init__(self):
            self.backend_calls = []
            self.locate_calls = 0

        async def backend_conversation(self, observed_conversation_id):
            self.backend_calls.append(observed_conversation_id)
            raise AssertionError("lost SENDING recovery must not fetch conversation history")

        async def locate_owned(self, *_args, **_kwargs):
            self.locate_calls += 1
            return None

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert actions.backend_calls == []
    assert actions.locate_calls == 1
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None
    assert current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None
    assert hop["state"] == "sending"


def test_lost_sending_empty_baseline_without_page_stays_ambiguous_without_graph_fetch(
    tmp_path: Path,
):
    store, state, worker, path, hop, ledger, binding, _baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-empty-baseline-accepted"
    )
    conversation_id = "55555555-5555-4555-8555-555555555555"
    accepted_user = "66666666-6666-4666-8666-666666666666"
    ledger.update(
        hop["request_id"],
        session_id_before=conversation_id,
        error="SendRecoveryError: acceptance observation was interrupted",
    )
    state["roles"]["PLAN"].update(
        page_url=f"https://chatgpt.com/c/{conversation_id}",
        online=False,
        status="offline",
        last_error="page_missing",
    )
    hop["conversation_url"] = f"https://chatgpt.com/c/{conversation_id}"
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="sending_provenance_ambiguous",
        reason="empty persisted baseline after accepted Send",
    )
    hop = _active_hop(state)

    class Actions:
        def __init__(self):
            self.locate_calls = 0

        async def backend_conversation(self, _observed_conversation_id):
            raise AssertionError("empty-baseline recovery must not fetch conversation history")

        async def locate_owned(self, *_args, **_kwargs):
            self.locate_calls += 1
            return None

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))

    current = ledger.get(hop["request_id"])
    assert actions.locate_calls == 1
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None and current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None
    assert hop["state"] == "sending"


def test_lost_sending_empty_baseline_duplicate_exact_prompt_stays_ambiguous(
    tmp_path: Path,
):
    store, state, worker, path, hop, ledger, _binding, _baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-empty-baseline-duplicate"
    )
    conversation_id = "77777777-7777-4777-8777-777777777777"
    accepted_user = "88888888-8888-4888-8888-888888888888"
    ledger.update(hop["request_id"], session_id_before=conversation_id)
    state["roles"]["PLAN"]["page_url"] = f"https://chatgpt.com/c/{conversation_id}"
    hop["conversation_url"] = f"https://chatgpt.com/c/{conversation_id}"
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="sending_provenance_ambiguous",
        reason="empty persisted baseline after accepted Send",
    )
    hop = _active_hop(state)

    class Actions:
        async def backend_conversation(self, observed_conversation_id):
            assert observed_conversation_id == conversation_id
            graph = _backend_long_user_graph(accepted_user, hop["prompt"])
            graph["mapping"]["u-base"]["message"]["content"]["parts"] = [hop["prompt"]]
            return graph

        async def locate_owned(self, *_args, **_kwargs):
            return None

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None and current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None


def test_lost_sending_empty_baseline_requires_same_durable_binding(tmp_path: Path):
    store, state, worker, path, hop, ledger, _binding, _baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-empty-baseline-binding-mismatch"
    )
    conversation_id = "99999999-9999-4999-8999-999999999999"
    ledger.update(hop["request_id"], session_id_before=conversation_id)
    state["roles"]["PLAN"].update(
        page_id="different-page",
        page_url=f"https://chatgpt.com/c/{conversation_id}",
    )
    hop["conversation_url"] = f"https://chatgpt.com/c/{conversation_id}"
    state = store.save(path, state)
    state = _queue_blocked_resume(
        store,
        state,
        code="sending_provenance_ambiguous",
        reason="empty persisted baseline after accepted Send",
    )
    hop = _active_hop(state)

    class Actions:
        async def backend_conversation(self, *_args, **_kwargs):
            raise AssertionError("binding mismatch must fail before backend acceptance")

        async def locate_owned(self, *_args, **_kwargs):
            return None

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None and current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt is None


@pytest.mark.parametrize("seam", [
    "normal", "old_absent", "old_closed", "intent", "intent_page_lost",
    "fresh_failed_original_reappears", "intent_original_reappears", "ambiguous_after_retirement",
    "marker_before_manifest", "temporary_marker_before_manifest", "marker_wrong_page",
    "click", "click_before_callback", "sent", "temporary", "wrong_baseline", "gate_before_marker",
    "wrong_baseline_member", "legacy_multi_user_baseline",
])
def test_lost_sending_atomic_nonacceptance_rebinds_same_request_and_sends_once(
    tmp_path: Path, monkeypatch, seam,
):
    temporary = seam.startswith("temporary")
    marker_before_manifest = seam in {
        "marker_before_manifest", "temporary_marker_before_manifest", "marker_wrong_page",
    }
    store, state, worker, path, hop, ledger, _, old_binding, _ = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-lost-sending-proven-nonacceptance",
            conversation_mode="temporary" if temporary else None,
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    if temporary:
        state["roles"]["PLAN"]["temporary_document_id"] = "old-document"
    baseline_users = ("z-older-user", "a-last-user") if seam in {
        "wrong_baseline_member", "legacy_multi_user_baseline",
    } else ()
    writer, old_lease, old_attempt_id, _ = _resume_writer_attempt(
        worker, state, hop, old_binding.page_id, "intent_recorded", provisional=True,
        baseline_users=baseline_users,
    )
    old_binding_id = old_lease["binding_id"]
    state["roles"]["PLAN"]["conversation_binding_id"] = old_binding_id
    hop.update(
        conversation_binding_id=old_binding_id, send_attempt_id=old_attempt_id,
        writer_lease_epoch=old_lease["lease_epoch"],
    )
    state = store.save(path, state)
    hop = _active_hop(state)
    request_id = hop["request_id"]
    original_reappears = seam in {"fresh_failed_original_reappears", "intent_original_reappears"}
    original_visible = original_reappears
    if original_reappears:
        record = ledger.update(request_id, session_id_before="exact")
        receipt = _resume_test_receipt(record)
        original_page = _ResumeAcceptedPage(state, receipt)
        original_snapshot = original_page.client.assert_ownership.return_value
        original_snapshot.messages = ()
        original_snapshot.logical_turn_ids = ()
        original_snapshot.composer_text = record.rendered_prompt
        original_snapshot.send_enabled = True
        original_page.client.send = AsyncMock(return_value=receipt)
    if seam == "wrong_baseline":
        ledger.update(request_id, baseline=MessageBaseline(
            frozenset({"foreign-user"}), frozenset(), frozenset(), frozenset({"foreign-user"}),
        ))
    if baseline_users:
        user_ids = (
            frozenset({baseline_users[0], "foreign-user"}) if seam == "wrong_baseline_member"
            else frozenset(baseline_users)
        )
        ledger.update(request_id, baseline=MessageBaseline(user_ids, frozenset(), frozenset(), user_ids))
    before_ledger = ledger.path.read_bytes()
    before_attempt = writer.db.get_command(old_attempt_id)
    before_binding = writer.get_binding(old_binding_id)
    original = (state["task_id"], hop["hop_id"], hop["request_id"], hop["turn"])
    persistent_id = "55555555-5555-4555-8555-555555555555"
    fresh_url = "https://chatgpt.com/?temporary-chat=true" if temporary else "https://chatgpt.com/"
    monkeypatch.setattr(worker, "_temporary_document_token", AsyncMock(return_value="replacement-document"))
    close_binding = ConversationWriterLease.close_binding
    transition = ConversationWriterLease.transition_attempt
    record_intent = ConversationWriterLease.record_send_intent
    update = RequestLedger.update

    class Crash(BaseException):
        pass

    def crash_after_absence(owner, identifier, desired, **kwargs):
        result = transition(owner, identifier, desired, **kwargs)
        if identifier == old_attempt_id and desired == "reconciled_absent":
            raise Crash
        return result

    def crash_after_close(owner, identifier, **kwargs):
        result = close_binding(owner, identifier, **kwargs)
        if identifier == old_binding_id:
            raise Crash
        return result

    def crash_after_intent(owner, *args, **kwargs):
        record_intent(owner, *args, **kwargs)
        raise Crash

    def crash_after_sent(request_ledger, *args, **kwargs):
        result = update(request_ledger, *args, **kwargs)
        if result.status is RequestStatus.SENT:
            raise Crash
        return result

    def crash_after_marker(request_ledger, *args, **kwargs):
        result = update(request_ledger, *args, **kwargs)
        if result.error == worker_module._SENDING_CONTINUATION_STARTED:
            raise Crash
        return result

    replacement_snapshot = SimpleNamespace(
        page_id="replacement-page-id",
        page_role=state["roles"]["PLAN"]["physical_role"],
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        logical_turn_ids=(),
        session_id=None,
        url=fresh_url,
        conversation_url=fresh_url,
    )
    replacement_baseline = capture_message_baseline(replacement_snapshot.messages)
    observed_attempt = None
    crash_during_send = seam in {"click", "click_before_callback"}

    class Client:
        def __init__(self):
            self.binding = None
            self.send_calls = 0

        async def assert_ownership(self):
            return replacement_snapshot

        async def send(self, prompt, **kwargs):
            nonlocal observed_attempt
            self.send_calls += 1
            during = ledger.peek(request_id)
            assert during is not None
            assert during.status is RequestStatus.SENDING
            assert during.attempts == 1
            assert during.binding == self.binding
            assert during.baseline == replacement_baseline
            assert "bounded continuation" in str(during.error).lower()
            persisted = _active_hop(store.load(path))
            observed_attempt = writer.db.get_command(persisted["send_attempt_id"])
            assert observed_attempt["payload"]["send_attempt"]["state"] == "intent_recorded"
            assert writer.get_binding(persisted["conversation_binding_id"])["page_target_identity"] == self.binding.page_id
            assert observed_attempt["idempotency_key"].startswith(f"browser-send:{request_id}:after:")
            assert prompt == hop["prompt"]
            assert kwargs["max_attempts"] == 1
            assert kwargs["recovery_reload"] is False
            if seam == "click_before_callback":
                raise Crash
            kwargs["after_send_click"]()
            assert writer.db.get_command(observed_attempt["command_id"])["payload"]["send_attempt"]["state"] == "submitted"
            if crash_during_send:
                raise Crash
            return SendReceipt(
                prompt=prompt,
                prompt_sha256=worker_module._sha(prompt),
                binding=self.binding,
                baseline=replacement_baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before=replacement_snapshot.session_id,
                user_message_id="66666666-6666-4666-8666-666666666666",
                user_turn_id="turn-accepted-once",
                conversation_id=None if temporary else persistent_id,
            )

    client = Client()

    class Actions:
        def __init__(self):
            self.locate_calls = 0
            self.fresh_calls = []

        async def locate_owned(self, task, role):
            self.locate_calls += 1
            if client.binding is not None and task["roles"][role]["page_id"] == client.binding.page_id:
                return AcquiredRole(client, client.binding.page_id, replacement_snapshot.url, False, False)
            if original_visible and self.fresh_calls and task["roles"][role]["page_id"] == old_binding.page_id:
                return original_page.page
            return None

        async def fresh_chat(self, _state, role, *, url, clean_for_send=False, preserve_previous_context=False):
            assert preserve_previous_context
            self.fresh_calls.append((role, url, clean_for_send))
            if len(self.fresh_calls) == 1 and seam == "fresh_failed_original_reappears":
                raise RuntimeError("tab open failed")
            if len(self.fresh_calls) > 1:
                replacement_snapshot.page_id = "second-replacement"
            client.binding = PageBinding(replacement_snapshot.page_id, replacement_snapshot.page_role)
            return AcquiredRole(
                client=client,
                page_id=client.binding.page_id,
                url=replacement_snapshot.url,
                created=True,
                new_chat=True,
            )

    actions = Actions()

    def resume():
        control = state["controls"][-1]

        def persist_admission():
            store.save(path, state)
            worker._release_endpoint_admission()

        async def recover():
            try:
                await worker._recover_resume_control(state, control, actions, persist_admission=persist_admission)
            finally:
                worker._release_endpoint_admission()

        asyncio.run(recover())
        return control

    if seam in {"wrong_baseline", "wrong_baseline_member"}:
        control = resume()
        assert control["status"] == "recovery_required"
        assert not actions.fresh_calls and client.send_calls == 0
        assert ledger.path.read_bytes() == before_ledger
        assert writer.db.get_command(old_attempt_id) == before_attempt
        assert writer.get_binding(old_binding_id) == before_binding
        return

    if seam == "gate_before_marker":
        prepare_intent = worker._gate_c_prepare_browser_send

        async def fail_preparation(*args, **kwargs):
            await prepare_intent(*args, **kwargs)
            raise ConversationLeaseError("WRITER_LEASE_LOST", "simulated pre-marker writer error")

        with monkeypatch.context() as patch:
            patch.setattr(worker, "_gate_c_prepare_browser_send", fail_preparation)
            control = resume()
        assert control["status"] == "recovery_required"
        assert control["result"]["reason_code"] == "WRITER_LEASE_LOST"
        assert ledger.path.read_bytes() == before_ledger
        assert state["roles"]["PLAN"]["page_id"] == old_binding.page_id
        assert client.send_calls == 0

    if seam == "fresh_failed_original_reappears":
        assert resume()["status"] == "recovery_required"
        assert ledger.path.read_bytes() == before_ledger
        assert writer.get_binding(old_binding_id)["binding_status"] == "sealed"
        assert writer.db.get_command(old_attempt_id)["payload"]["send_attempt"]["state"] == "reconciled_absent"
        state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
        hop = _active_hop(state)

    before_marker_crash = seam in {
        "old_absent", "old_closed", "intent", "intent_page_lost", "intent_original_reappears",
        "ambiguous_after_retirement",
    }
    if before_marker_crash or marker_before_manifest or crash_during_send or seam == "sent":
        with monkeypatch.context() as patch:
            if seam == "old_absent":
                patch.setattr(ConversationWriterLease, "transition_attempt", crash_after_absence)
            elif seam in {"old_closed", "ambiguous_after_retirement"}:
                patch.setattr(ConversationWriterLease, "close_binding", crash_after_close)
            elif seam in {"intent", "intent_page_lost", "intent_original_reappears"}:
                patch.setattr(ConversationWriterLease, "record_send_intent", crash_after_intent)
            elif seam == "sent":
                patch.setattr(RequestLedger, "update", crash_after_sent)
            elif marker_before_manifest:
                patch.setattr(RequestLedger, "update", crash_after_marker)
            with pytest.raises(Crash):
                resume()
        state = store.load(path)
        hop = _active_hop(state)
        worker = worker_module.CDPAWorker(worker.config, store=store)
        if temporary:
            monkeypatch.setattr(worker, "_temporary_document_token", AsyncMock(return_value="replacement-document"))
        if seam == "intent_page_lost":
            client.binding = None
        if before_marker_crash:
            assert ledger.path.read_bytes() == before_ledger
            old_terminal = writer.db.get_command(old_attempt_id)
            assert old_terminal["payload"]["send_attempt"]["state"] == "reconciled_absent"
            assert writer.get_binding(old_binding_id)["binding_status"] == ("active" if seam == "old_absent" else "sealed")
        if seam in {"intent", "intent_page_lost", "intent_original_reappears"}:
            first_successor = writer.db.get_command_by_idempotency_key(
                f"browser-send:{request_id}:after:{old_attempt_id}"
            )["payload"]["send_attempt"]
            assert first_successor["state"] == "intent_recorded"
        if crash_during_send:
            durable = ledger.path.read_bytes()
            attempt_id = observed_attempt["command_id"]
            expected = "intent_recorded" if seam == "click_before_callback" else "submitted"
            assert state["roles"]["PLAN"]["page_id"] == client.binding.page_id
            assert hop["send_attempt_id"] == attempt_id
            assert writer.db.get_command(attempt_id)["payload"]["send_attempt"]["state"] == expected
            control = resume()
            assert control["status"] == "recovery_required"
            assert ledger.path.read_bytes() == durable
            assert client.send_calls == 1
            saved_binding = client.binding
            client.binding = None
            with monkeypatch.context() as patch:
                patch.setattr(worker, "_endpoint_pool", object())
                patch.setattr(worker, "_prepare_cross_endpoint_recovery", lambda *_args, **_kwargs: pytest.fail(
                    "a lost replacement with a consumed marker must hold",
                ))
                assert resume()["status"] == "recovery_required"
            client.binding = saved_binding
            assert ledger.path.read_bytes() == durable
            assert client.send_calls == 1
            replacement_snapshot.messages = (
                MessageSnapshot("user", "accepted-after-click", "actual-turn", hop["prompt"], ()),
            )
        if seam == "sent":
            durable = ledger.path.read_bytes()
            lookup_count = actions.locate_calls
    if marker_before_manifest:
        assert state["roles"]["PLAN"]["page_id"] == old_binding.page_id
        assert hop["send_attempt_id"] == old_attempt_id
        assert ledger.peek(request_id).binding == client.binding
        observed_attempt = writer.db.get_command_by_idempotency_key(
            f"browser-send:{request_id}:after:{old_attempt_id}"
        )
        successor = observed_attempt["payload"]["send_attempt"]
        assert successor["state"] == "intent_recorded"
        if seam == "marker_wrong_page":
            ledger.update(request_id, binding=PageBinding("foreign-page", client.binding.role))
        durable = ledger.path.read_bytes()
        bindings_before = writer.list_bindings(include_sealed=True)
        lookup_count = actions.locate_calls
        with monkeypatch.context() as patch:
            patch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)
            state = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))
        hop = _active_hop(state)
        control = state["controls"][-1]
        assert control["status"] == "recovery_required"
        assert client.send_calls == 0 and len(actions.fresh_calls) == 1
        assert actions.locate_calls == lookup_count
        assert ledger.path.read_bytes() == durable
        assert writer.db.get_command(observed_attempt["command_id"]) == observed_attempt
        assert writer.list_bindings(include_sealed=True) == bindings_before
        if seam == "marker_wrong_page":
            assert control["result"]["reason_code"] == "CONVERSATION_IDENTITY_MISMATCH"
            assert state["roles"]["PLAN"]["page_id"] == old_binding.page_id
            assert hop["send_attempt_id"] == old_attempt_id
            return
        assert state["roles"]["PLAN"]["page_id"] == client.binding.page_id
        assert hop["send_attempt_id"] == successor["attempt_id"]
        assert hop["writer_lease_epoch"] == successor["lease_epoch"]
        assert hop["writer_identity_key"] == successor["writer_identity_key"]
        assert state["roles"]["PLAN"]["conversation_binding_id"] == successor["owner_binding_id"]
        assert state["roles"]["PLAN"].get("temporary_document_id") == ("replacement-document" if temporary else None)
        assert _active_hop(store.load(path))["send_attempt_id"] == successor["attempt_id"]
        assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
        assert control["result"]["next_safe_action"] == (
            "HOLD. Verify positive acceptance evidence for the exact request on successor tab "
            "'replacement-page-id' before resuming. Stop retains the writer while the successor intent is unresolved."
        )
        state = store.request_resume(path, reason="repeat after exact successor projection")
        hop = _active_hop(state)
        with monkeypatch.context() as patch:
            if temporary:
                patch.setattr(worker, "_temporary_document_token", AsyncMock(return_value="other-document"))
            repeated = resume()
        assert repeated["status"] == "recovery_required"
        assert repeated["result"]["reason_code"] == (
            "temporary_document_changed" if temporary else "sending_provenance_ambiguous"
        )
        assert client.send_calls == 0 and ledger.path.read_bytes() == durable
        # Later positive evidence may settle the exact request. Resume itself never clicks.
        replacement_snapshot.messages = (
            MessageSnapshot("user", "accepted-on-successor", "actual-turn", hop["prompt"], ()),
        )
        state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
        hop = _active_hop(state)
    if original_reappears:
        old_control = resume()
        original_page.client.send.assert_not_awaited()
        original_page.client.assert_ownership.assert_not_awaited()
        assert old_control["status"] == "recovery_required"
        assert old_control["result"]["reason_code"] == state["block_code"] == "sending_provenance_ambiguous"
        assert state["block_retryable"] is False
        assert not workflow_control_eligibility(state, "retry")["eligible"]
        assert workflow_control_eligibility(state, "resume")["eligible"]
        assert workflow_control_eligibility(state, "stop")["eligible"]
        assert "Resume holds while the original page is present" in old_control["result"]["reason"]
        assert old_control["result"]["next_safe_action"] == (
            "HOLD. Preserve any draft. Fresh continuation requires the original tab to be absent "
            "and exact durable evidence that the original Send was not accepted."
        )
        assert client.send_calls == 0
        assert ledger.path.read_bytes() == before_ledger
        assert len(actions.fresh_calls) == 1
        original_visible = False
        state = _queue_blocked_resume(store, state, code="sending_provenance_ambiguous")
        hop = _active_hop(state)
    if seam == "ambiguous_after_retirement":
        ledger.update(request_id, error="Send acceptance unknown")
        durable = ledger.path.read_bytes()
        held = resume()
        assert held["status"] == "recovery_required"
        assert held["result"]["reason_code"] == state["block_code"] == "sending_provenance_ambiguous"
        assert state["block_retryable"] is False
        assert held["result"]["reason"] == (
            "The original Send attempt was retired and its page was not found. "
            "Resume lacks exact durable non-acceptance evidence."
        )
        assert held["result"]["next_safe_action"] == (
            "HOLD. Verify exact durable evidence that the original Send was not accepted before resuming."
        )
        assert client.send_calls == 0 and not actions.fresh_calls
        assert ledger.path.read_bytes() == durable
        return
    control = resume()
    current = ledger.peek(request_id)
    replacement_binding = client.binding
    assert actions.fresh_calls == [("PLAN", fresh_url, True)] * (
        2 if seam in {"intent", "intent_page_lost", "gate_before_marker"} or original_reappears else 1
    )
    assert client.send_calls == (0 if marker_before_manifest else 1)
    assert (state["task_id"], hop["hop_id"], hop["request_id"], hop["turn"]) == original
    assert state["roles"]["PLAN"]["conversation_generation"] == 1
    assert state["roles"]["PLAN"]["page_id"] == replacement_binding.page_id
    assert old_binding != replacement_binding
    assert current is not None
    assert current.status is RequestStatus.SENT
    assert current.binding == replacement_binding
    assert current.receipt["binding"] == replacement_binding.to_dict()
    assert current.attempts == 1
    assert current.error is None
    assert current.receipt["user_message_id"] == (
        "accepted-on-successor" if marker_before_manifest else
        "accepted-after-click" if crash_during_send else "66666666-6666-4666-8666-666666666666"
    )
    assert control["status"] == "applied", control["result"]
    assert hop["receipt"] == current.receipt
    assert hop["send_attempt_id"] == observed_attempt["command_id"]
    if seam == "sent":
        assert ledger.path.read_bytes() == durable
        assert actions.locate_calls == lookup_count
    if before_marker_crash:
        assert writer.db.get_command(old_attempt_id) == old_terminal
    assert writer.get_binding(old_binding_id)["binding_status"] == "sealed"
    accepted = writer.db.get_command(hop["send_attempt_id"])["payload"]["send_attempt"]
    assert accepted["state"] == "reconciled_accepted"
    binding_id = accepted["owner_binding_id"]
    assert binding_id != old_binding_id
    if seam in {"intent", "intent_page_lost", "intent_original_reappears"}:
        abandoned = writer.db.get_command(first_successor["attempt_id"])["payload"]["send_attempt"]
        assert abandoned["state"] == "reconciled_absent"
        assert writer.get_binding(abandoned["owner_binding_id"])["binding_status"] == "sealed"
        assert binding_id != abandoned["owner_binding_id"]
    assert hop["writer_lease_epoch"] == accepted["lease_epoch"]
    assert state["roles"]["PLAN"]["conversation_binding_id"] == binding_id
    bindings = [item for item in writer.list_bindings() if item["task_id"] == state["task_id"]]
    assert [item["page_target_identity"] for item in bindings] == [replacement_binding.page_id]
    assert bindings[0]["temporary_document_id"] == ("replacement-document" if temporary else None)
    assert bindings[0]["canonical_conversation_id"] == (
        None if temporary or crash_during_send or marker_before_manifest else persistent_id
    )
    final_url = bindings[0]["conversation_url"]
    next_hop = {**hop, "request_id": request_id + "-next"}
    asyncio.run(worker._gate_c_prepare_browser_send(
        state, next_hop, "PLAN",
        AcquiredRole(client, replacement_binding.page_id, final_url, False, False),
        record_intent=False,
    ))
    assert next_hop["conversation_binding_id"] == binding_id

    # Repeat from the last pre-click manifest to exercise receipt-only restart again.
    state = store.load(path)
    hop = _active_hop(state)
    durable = ledger.path.read_bytes()
    lookup_count = actions.locate_calls
    assert resume()["status"] == "applied"
    assert hop["receipt"] == current.receipt
    assert hop["writer_lease_epoch"] == accepted["lease_epoch"]
    assert client.send_calls == (0 if marker_before_manifest else 1)
    assert actions.locate_calls == lookup_count
    assert ledger.path.read_bytes() == durable
    if original_reappears:
        original_page.client.send.assert_not_awaited()

    stop_actions = _ResumeAcceptedPage(state, SendReceipt.from_dict(current.receipt))
    stop_actions.client.assert_ownership.return_value.url = final_url
    stop_actions.page = replace(stop_actions.page, url=final_url)
    stop_actions.locate_owned = AsyncMock(wraps=stop_actions.locate_owned)
    state = store.save(path, state)
    stopped = stop(store, state, worker, stop_actions)
    assert stopped["cleanup"]["state"] == "STOP_RELEASED", stopped["cleanup"]["last_error"]
    assert stop_actions.locate_owned.await_args.args[0]["roles"]["PLAN"]["page_id"] == replacement_binding.page_id
    assert writer.close_binding(binding_id)["binding_status"] == "sealed"
    assert ledger.path.read_bytes() == durable
    stop_actions.client.send.assert_not_awaited()


@pytest.mark.parametrize("previous_page_id", ["original-page", "unstarted-replacement"])
def test_lost_sending_fresh_admission_preserves_previous_context(tmp_path, monkeypatch, previous_page_id):
    store, state, worker, path, hop, ledger, _, original, _ = _prepare_lost_sending_record(
        tmp_path, task_id="task-fresh-admission",
        error="ComposerConflictError: composer changed or became unavailable inside the atomic send boundary",
    )
    _resume_writer_attempt(worker, state, hop, original.page_id, "intent_recorded", provisional=True)
    role = state["roles"]["PLAN"]
    role["binding_id"] = "stable-role-binding"
    store.save(path, state)
    selected_id = original.page_id if previous_page_id == "original-page" else previous_page_id
    page = SimpleNamespace(url="https://chatgpt.com/", closed=False, attachments=())
    page.is_closed = lambda: page.closed

    async def close():
        page.closed = True
        page.attachments = ()

    page.close = AsyncMock(side_effect=close)
    actions = CDPATabActions(SimpleNamespace(pages=[page]), worker.config)
    actions.locate_owned = AsyncMock(return_value=None)
    monkeypatch.setattr(actions_module, "inspect_page_metadata", AsyncMock(return_value={
        "page_id": selected_id, "binding_id": role["binding_id"], "role": role["physical_role"],
        "team": state["team"], "task_id": state["task_id"],
    }))
    snapshot = SimpleNamespace(
        page_id=selected_id,
        manual_input_pending=False,
        messages=(),
        logical_turn_ids=(),
        stop_visible=False,
        transport_active=False,
    )

    async def snapshot_then_attach():
        # Snapshot is already empty when a manual attachment arrives.
        page.attachments = ("operator-draft.pdf",)
        return snapshot

    take_snapshot = AsyncMock(side_effect=snapshot_then_attach)
    monkeypatch.setattr(actions_module, "ChatGPTPage", lambda page: SimpleNamespace(
        snapshot=take_snapshot,
    ))
    monkeypatch.setattr(actions_module, "action_delay", AsyncMock())
    monkeypatch.setattr(actions_module, "random_delay", AsyncMock())
    open_role = AsyncMock(side_effect=RuntimeError("fixture does not allocate a new browser page"))
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", lambda: SimpleNamespace(open_role=open_role))
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)
    durable = ledger.path.read_bytes()
    recovered = asyncio.run(worker.advance(path, actions.browser_context))
    control = recovered["controls"][-1]

    take_snapshot.assert_awaited_once()
    assert page.attachments == ("operator-draft.pdf",)
    page.close.assert_not_awaited()
    open_role.assert_not_awaited()
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "manual_composer_conflict"
    assert selected_id in control["result"]["reason"]
    assert control["result"]["next_safe_action"] == (
        "HOLD. Preserve any composer input. Before resuming Fresh continuation, verify that "
        "any existing role tab identified in the reason is absent and any composer conflict is resolved."
    )
    assert recovered["block_retryable"] is False
    assert ledger.path.read_bytes() == durable


def test_lost_sending_replacement_persists_admission_and_releases_gate_before_send(
    tmp_path: Path, monkeypatch
):
    store, state, worker, path, hop, ledger, donor, old_binding, _old_baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-lost-sending-admission-boundary",
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    _resume_writer_attempt(worker, state, hop, old_binding.page_id, "intent_recorded", provisional=True)
    replacement_binding = PageBinding(
        "replacement-admission-page",
        state["roles"]["PLAN"]["physical_role"],
    )
    replacement_url = "https://chatgpt.com/c/77777777-7777-4777-8777-777777777777"
    replacement_snapshot = SimpleNamespace(
        page_id=replacement_binding.page_id,
        page_role=replacement_binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        logical_turn_ids=(),
        session_id="77777777-7777-4777-8777-777777777777",
        url=replacement_url,
        conversation_url=replacement_url,
    )
    replacement_baseline = capture_message_baseline(replacement_snapshot.messages)

    class Client:
        binding = replacement_binding

        def __init__(self):
            self.send_calls = 0

        async def assert_ownership(self):
            return replacement_snapshot

        async def send(self, prompt, **kwargs):
            self.send_calls += 1
            current_task = asyncio.current_task()
            assert current_task not in worker._endpoint_admission_holds
            persisted = store.load(path)
            persisted_hop = _active_hop(persisted)
            persisted_role = persisted["roles"]["PLAN"]
            assert persisted_role["page_id"] == replacement_binding.page_id
            assert persisted_role["page_url"] == replacement_url
            assert persisted_hop["conversation_url"] == replacement_url
            assert persisted["controls"][-1]["status"] == "recovering"
            during = ledger.get(hop["request_id"])
            assert during is not None
            assert during.binding == replacement_binding
            assert during.baseline == replacement_baseline
            kwargs["after_send_click"]()
            return SendReceipt(
                prompt=prompt,
                prompt_sha256=worker_module._sha(prompt),
                binding=replacement_binding,
                baseline=replacement_baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before=replacement_snapshot.session_id,
                user_message_id="88888888-8888-4888-8888-888888888888",
                user_turn_id="turn-admission-boundary",
                conversation_id=replacement_snapshot.session_id,
            )

    client = Client()

    class Actions:
        async def locate_owned(self, _state, _role):
            return None

        async def fresh_chat(self, _state, role, *, url, clean_for_send=False, preserve_previous_context=False):
            assert preserve_previous_context
            assert role == "PLAN"
            assert url == "https://chatgpt.com/"
            assert clean_for_send is True
            return AcquiredRole(
                client,
                replacement_binding.page_id,
                replacement_url,
                True,
                True,
            )

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())

    recovered = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    assert recovered is not None
    assert old_binding != replacement_binding
    assert client.send_calls == 1
    assert worker._endpoint_admission_holds == {}
    assert recovered["controls"][-1]["status"] == "applied"
    assert recovered["controls"][-1]["result"]["postcondition"] == "draft_accepted_once"


def test_lost_sending_bounded_continuation_failure_is_not_replayed(
    tmp_path: Path, monkeypatch
):
    store, state, worker, path, hop, ledger, donor, old_binding, _old_baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-lost-sending-one-shot",
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    _resume_writer_attempt(worker, state, hop, old_binding.page_id, "intent_recorded", provisional=True)
    replacement_binding = PageBinding(
        "replacement-one-shot", state["roles"]["PLAN"]["physical_role"]
    )
    snapshot = SimpleNamespace(
        page_id=replacement_binding.page_id,
        page_role=replacement_binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        logical_turn_ids=(),
        session_id="99999999-9999-4999-8999-999999999999",
        url="https://chatgpt.com/c/99999999-9999-4999-8999-999999999999",
        conversation_url="https://chatgpt.com/c/99999999-9999-4999-8999-999999999999",
    )

    class Client:
        binding = replacement_binding

        def __init__(self):
            self.send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            self.send_calls += 1
            raise RateLimitBlockedError("bounded continuation hit rate limit")

    client = Client()

    class Actions:
        def __init__(self):
            self.fresh_calls = 0
            self.locate_calls = 0

        async def locate_owned(self, *_args, **_kwargs):
            self.locate_calls += 1
            return None

        async def fresh_chat(self, _state, _role, *, url, clean_for_send=False, preserve_previous_context=False):
            assert preserve_previous_context
            self.fresh_calls += 1
            assert url == "https://chatgpt.com/"
            assert clean_for_send is True
            return AcquiredRole(client, replacement_binding.page_id, snapshot.url, True, True)

    actions = Actions()
    monkeypatch.setattr(worker, "_publish_heartbeat", lambda *args, **kwargs: None)
    first_control = state["controls"][-1]

    def persist_admission():
        store.save(path, state)
        worker._release_endpoint_admission()

    asyncio.run(worker._recover_resume_sending(state, hop, first_control, actions, persist_admission=persist_admission))
    first_record = ledger.get(hop["request_id"])
    assert first_control["result"]["reason_code"] == "send_acceptance_ambiguous"
    assert worker._rate_limit_cooldown["state"] == "active"
    assert client.send_calls == 1
    assert first_record is not None
    assert first_record.status is RequestStatus.SENDING
    assert first_record.attempts == 1
    assert str(first_record.error).startswith("bounded continuation started")

    worker._rate_limit_cooldown = None
    second_control = {"role": "PLAN", "result": {"before": {}}}
    asyncio.run(worker._recover_resume_sending(state, hop, second_control, actions))
    second_record = ledger.get(hop["request_id"])
    assert second_control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert actions.fresh_calls == 1
    assert client.send_calls == 1
    assert actions.locate_calls == 2
    assert second_record is not None
    assert second_record.attempts == 1
    assert second_record.receipt is None


def test_persisted_continuation_started_surviving_page_does_not_resend(tmp_path: Path):
    store, state, worker, path, hop, ledger, _donor, _old_binding, _old_baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-continuation-started-surviving-page",
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    replacement_binding = PageBinding(
        "replacement-continuation-started",
        state["roles"]["PLAN"]["physical_role"],
    )
    replacement_url = "https://chatgpt.com/c/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    replacement_baseline = MessageBaseline(
        frozenset(), frozenset(), frozenset(), frozenset()
    )
    ledger.update(
        hop["request_id"],
        binding=replacement_binding,
        baseline=replacement_baseline,
        session_id_before="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        error=worker_module._SENDING_CONTINUATION_STARTED,
    )
    state["roles"]["PLAN"].update(
        page_id=replacement_binding.page_id,
        page_url=replacement_url,
        online=True,
        status="active",
        last_error=None,
    )
    hop["conversation_url"] = replacement_url
    state = store.save(path, state)
    hop = _active_hop(state)

    snapshot = SimpleNamespace(
        page_id=replacement_binding.page_id,
        page_role=replacement_binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text=hop["prompt"],
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(),
        session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        url=replacement_url,
        conversation_url=replacement_url,
        send_enabled=True,
        stop_visible=False,
    )

    class Client:
        binding = replacement_binding

        def __init__(self):
            self.send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, prompt, **_kwargs):
            self.send_calls += 1
            return SendReceipt(
                prompt=prompt,
                prompt_sha256=worker_module._sha(prompt),
                binding=replacement_binding,
                baseline=replacement_baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before=snapshot.session_id,
                user_message_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                user_turn_id="turn-should-not-send",
                conversation_id=snapshot.session_id,
            )

    client = Client()

    class Actions:
        async def locate_owned(self, _state, _role):
            return AcquiredRole(
                client,
                replacement_binding.page_id,
                replacement_url,
                False,
                False,
            )

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert client.send_calls == 0
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert current is not None
    assert current.status is RequestStatus.SENDING
    assert current.receipt is None
    assert str(current.error).startswith(worker_module._SENDING_CONTINUATION_STARTED)


def test_persisted_continuation_started_consumes_proven_acceptance_without_resend(
    tmp_path: Path,
):
    store, state, worker, path, hop, ledger, _donor, _old_binding, _old_baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-continuation-started-proven-accepted",
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    replacement_binding = PageBinding(
        "replacement-continuation-accepted",
        state["roles"]["PLAN"]["physical_role"],
    )
    replacement_url = "https://chatgpt.com/c/cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    replacement_baseline = MessageBaseline(
        frozenset(), frozenset(), frozenset(), frozenset()
    )
    ledger.update(
        hop["request_id"],
        binding=replacement_binding,
        baseline=replacement_baseline,
        session_id_before="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        error=worker_module._SENDING_CONTINUATION_STARTED,
    )
    state["roles"]["PLAN"].update(
        page_id=replacement_binding.page_id,
        page_url=replacement_url,
        online=True,
        status="active",
        last_error=None,
    )
    hop["conversation_url"] = replacement_url
    state = store.save(path, state)
    hop = _active_hop(state)
    accepted_user = MessageSnapshot(
        "user",
        "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        "turn-proven-accepted",
        hop["prompt"],
        (),
    )
    snapshot = SimpleNamespace(
        page_id=replacement_binding.page_id,
        page_role=replacement_binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text="",
        attachment_markers=(),
        blocking_dialogs=(),
        messages=(accepted_user,),
        session_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        url=replacement_url,
        conversation_url=replacement_url,
        send_enabled=False,
        stop_visible=False,
    )

    class Client:
        binding = replacement_binding
        send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, *_args, **_kwargs):
            self.send_calls += 1
            raise AssertionError("proven accepted continuation must never resend")

    client = Client()

    class Actions:
        async def locate_owned(self, _state, _role):
            return AcquiredRole(
                client,
                replacement_binding.page_id,
                replacement_url,
                False,
                False,
            )

    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, Actions()))

    current = ledger.get(hop["request_id"])
    assert client.send_calls == 0
    assert control["status"] == "applied"
    assert control["result"]["postcondition"] == "generation_progress"
    assert current is not None
    assert current.status is RequestStatus.SENT
    assert current.receipt["user_message_id"] == accepted_user.message_id


def test_crossed_durable_receipt_blocks_nonacceptance_replacement(tmp_path: Path):
    _store, state, worker, _path, hop, ledger, _donor, _binding, baseline = (
        _prepare_lost_sending_record(
            tmp_path,
            task_id="task-resume-crossed-durable-receipt",
            error=(
                "ComposerConflictError: composer changed or became unavailable "
                "inside the atomic send boundary"
            ),
        )
    )
    crossed_binding = PageBinding("foreign-page", state["roles"]["PLAN"]["physical_role"])
    crossed = SendReceipt(
        prompt=hop["prompt"],
        prompt_sha256=hop["prompt_sha256"],
        binding=crossed_binding,
        baseline=baseline,
        attempts=1,
        accepted_via="user_message_identity",
        session_id_before="foreign",
        user_message_id="foreign-user",
        user_turn_id="foreign-turn",
    )
    ledger.update(hop["request_id"], receipt=crossed.to_dict())

    class Actions:
        def __init__(self):
            self.branch_calls = 0

        async def locate_owned(self, *_args, **_kwargs):
            return None

        async def branch_from_anchor(self, *_args, **_kwargs):
            self.branch_calls += 1
            raise AssertionError("crossed accepted receipt must never authorize replacement")

    actions = Actions()
    control = state["controls"][-1]
    asyncio.run(worker._recover_resume_sending(state, hop, control, actions))
    current = ledger.get(hop["request_id"])
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert actions.branch_calls == 0
    assert current is not None
    assert current.status is RequestStatus.SENDING
    assert current.attempts == 1
    assert current.receipt == crossed.to_dict()


def test_exact_owned_sending_draft_without_user_or_listen_evidence_is_not_resent(tmp_path: Path, monkeypatch):
    store, state, worker, path, hop, ledger, binding, baseline = _prepare_sending_record(
        tmp_path, task_id="task-resume-owned-draft"
    )
    snapshot = SimpleNamespace(
        state=ChatGPTState.DRAFT,
        page_id=binding.page_id,
        page_role=binding.role,
        page_task_id=state["task_id"],
        page_team=state["team"],
        composer_text=hop["prompt"],
        composer_empty=False,
        manual_input_pending=True,
        attachment_markers=(),
        send_enabled=True,
        stop_visible=False,
        retry_visible=False,
        blocking_dialogs=(),
        messages=(),
        conversation_url="https://chatgpt.com/c/exact",
        url="https://chatgpt.com/c/exact",
    )

    class Client:
        def __init__(self):
            self.binding = binding
            self.send_calls = 0

        async def assert_ownership(self):
            return snapshot

        async def send(self, prompt, **kwargs):
            self.send_calls += 1
            assert prompt == hop["prompt"]
            assert kwargs["max_attempts"] == 1
            return SendReceipt(
                prompt=prompt,
                prompt_sha256=hop["prompt_sha256"],
                binding=binding,
                baseline=baseline,
                attempts=1,
                accepted_via="user_message_identity",
                session_id_before="exact",
                user_message_id="u-owned",
                user_turn_id="t-owned",
            )

    client = Client()
    acquired = AcquiredRole(client, binding.page_id, snapshot.url, False, False)

    class Actions:
        async def locate_owned(self, _state, _role):
            return acquired

    _queue_blocked_resume(store, state, code="durable_send_ambiguous", reason="SENDING persisted")
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())

    recovered = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = recovered["controls"][-1]
    assert control["status"] == "recovery_required"
    assert control["result"]["reason_code"] == "sending_provenance_ambiguous"
    assert client.send_calls == 0
    record = ledger.get(hop["request_id"])
    assert record.status is RequestStatus.SENDING
    assert record.receipt is None














def test_dashboard_distinguishes_continued_recovery_failed_queued_and_stale_worker():
    app = Path("src/playwright_auto/dashboard_assets/app.js").read_text(encoding="utf-8")
    actions = Path(
        "src/playwright_auto/dashboard_assets/views/dashboard_actions.js"
    ).read_text(encoding="utf-8")
    combined = app + "\n" + actions

    for label in ("continued", "recovery required", "failed", "queued", "stale worker"):
        assert label in combined.casefold()


def _guard_blocked_state(tmp_path: Path, *, task_id: str):
    _config, store, state, worker = setup_task(tmp_path, task_id=task_id, self_route_policy={"mode": "bounded", "max_self_routes": 32}, max_routes=32)
    from test_cdpa_worker import _accept_self_route_guard_decision

    worker._execution_budget(state)["limit"] = 12
    for _ in range(12):
        source = _accept_self_route_guard_decision(worker, state, "PLAN")
    # Model the old block after the durable route commit, before child allocation.
    child = state["hops"].pop()
    assert child["parent_hop_id"] == source["hop_id"]
    state["execution_budget"]["charged_hop_ids"].remove(child["hop_id"])
    worker._block(state, "Former execution cap reached.", code="autonomous_execution_budget_exhausted", retryable=False)
    state["active_hop_id"] = source["hop_id"]
    assert state["execution_budget"]["charged_hop_ids"] == list(range(1, 13))
    store.save(state["manifest_path"], state)
    return store, state, worker, Path(state["manifest_path"]), source


def test_operator_resume_releases_self_route_guard_once_without_replaying_accepted_evidence(
    tmp_path: Path, monkeypatch
):
    store, state, worker, path, source = _guard_blocked_state(
        tmp_path, task_id="task-self-route-operator-resume"
    )
    report_count = len(state["reports"])
    timeline_count = len(state["route_timeline"])
    source_response = source["response"]
    source_report = source["report_path"]
    source_hop_id = source["hop_id"]
    state = store.request_resume(
        path,
        reason="explicit operator release",
        external_command_id="resume-self-route-guard-once",
    )

    def forbidden_responded(*_args, **_kwargs):
        raise AssertionError("guard Resume must not re-run _responded")

    monkeypatch.setattr(worker, "_responded", forbidden_responded)
    released = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = released["controls"][-1]
    child = _active_hop(released)
    assert released["status"] == "RUNNING"
    assert released["block_code"] is None
    assert child["parent_hop_id"] == source_hop_id
    assert child["source_role"] == "PLAN"
    assert child["target_role"] == "PLAN"
    assert child["handoff"] == source_report
    assert child["state"] == "pre_send"
    assert len(released["reports"]) == report_count
    assert len(released["route_timeline"]) == timeline_count
    persisted_source = next(h for h in released["hops"] if h["hop_id"] == source_hop_id)
    assert persisted_source["state"] == "routed"
    assert persisted_source["response"] == source_response
    assert persisted_source["report_path"] == source_report
    assert control["status"] == "applied"
    assert control["result"]["action"] == "renew_execution_budget"
    assert released["execution_budget"]["epoch"] == 2
    assert released["execution_budget"]["charged_hop_ids"] == [child["hop_id"]]
    assert control["result"]["postcondition"] == "child_hop_appended"
    assert RequestLedger(child["ledger_path"]).peek(child["request_id"]) is None

    replay = store.request_resume(
        path,
        reason="duplicate command",
        external_command_id="resume-self-route-guard-once",
    )
    assert len(replay["hops"]) == len(released["hops"])
    assert len(replay["controls"]) == len(released["controls"])
    assert asyncio.run(worker._apply_control(replay, FakeActions(), path)) is False


def test_self_route_guard_rejects_bypass_controls_but_new_chat_does_not_release(tmp_path: Path):
    for action in ("retry", "restart_role", "route_plan"):
        store, state, worker, path, source = _guard_blocked_state(
            tmp_path, task_id=f"task-self-route-bypass-{action}"
        )
        before_hops = len(state["hops"])
        with pytest.raises(ValueError):
            store.request_control(
                path,
                action,
                role="PLAN",
                reason=f"attempt {action}",
                external_command_id=f"guard-bypass-{action}",
            )
        unchanged = store.load(path)
        assert unchanged["status"] == "BLOCKED"
        assert unchanged["block_code"] == "autonomous_execution_budget_exhausted"
        assert unchanged["active_hop_id"] == source["hop_id"]
        assert len(unchanged["hops"]) == before_hops
        assert not unchanged.get("controls")

    store, state, worker, path, source = _guard_blocked_state(
        tmp_path, task_id="task-self-route-new-chat"
    )
    queued = store.request_control(
        path,
        "new_chat",
        role="PLAN",
        reason="operational new chat only",
        external_command_id="guard-new-chat",
    )
    before_hops = len(queued["hops"])
    assert asyncio.run(worker._apply_control(queued, FakeActions(), path)) is True
    assert queued["controls"][-1]["status"] == "applied"
    assert queued["status"] == "BLOCKED"
    assert queued["block_code"] == "autonomous_execution_budget_exhausted"
    assert queued["active_hop_id"] == source["hop_id"]
    assert len(queued["hops"]) == before_hops


def test_independent_agent_resume_cannot_release_self_route_guard(tmp_path: Path):
    store, state, worker, path, source = _guard_blocked_state(
        tmp_path, task_id="task-self-route-independent-resume"
    )
    state = store.load(path)
    source = _active_hop(state)
    store._queue_control(
        state,
        "resume",
        role="PLAN",
        reason="automatic recovery must not release semantic guard",
        origin="independent_agent",
        source_task_id="agent-maintainers-g1",
        source_event_key="recovery:self-route-guard",
    )
    state = store.save(path, state)

    applied = asyncio.run(worker._apply_control(state, FakeActions(), path))

    assert applied is True
    assert state["controls"][-1]["status"] == "rejected"
    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "autonomous_execution_budget_exhausted"
    assert state["active_hop_id"] == source["hop_id"]
    assert len(state["hops"]) == 12


def test_successful_operator_resume_from_paused_rearms_self_route_streak(tmp_path: Path):
    from test_cdpa_worker import _accept_self_route_guard_decision

    _config, store, state, worker = setup_task(tmp_path, task_id="task-self-route-paused-rearm")
    _accept_self_route_guard_decision(worker, state, "PLAN")
    _accept_self_route_guard_decision(worker, state, "PLAN")
    active = _active_hop(state)
    handoff = (
        f".plan/{state['team']}/{active['physical_role']}_turn{active['turn']}_"
        f"{state['task_id']}.md"
    )
    active["response"] = json.dumps({"route": "PLAN", "handoff": handoff})
    active["state"] = "responded"
    state["status"] = "PAUSED"
    state["kanban_column"] = "PAUSED"
    state["resume_column"] = "PLANNING"
    state["pause_reason"] = "operator paused before consuming response"
    store.save(state["manifest_path"], state)
    state = store.request_resume(
        state["manifest_path"],
        reason="operator resumes semantic workflow",
        external_command_id="resume-paused-rearm",
    )
    control = state["controls"][-1]

    assert asyncio.run(worker._apply_control(state, FakeActions())) is True
    assert control["status"] == "recovering"
    asyncio.run(worker._recover_resume_control(state, control, FakeActions()))

    assert control["status"] == "applied"
    assert state["status"] == "RUNNING"
    assert state["block_code"] is None
    assert _active_hop(state)["hop_id"] == active["hop_id"] + 1


def test_operator_resume_from_historical_budget_continues_past_counts(tmp_path: Path):
    from test_cdpa_worker import _accept_self_route_guard_decision

    store, state, worker, path, _source = _guard_blocked_state(
        tmp_path, task_id="task-budget-rearm"
    )
    state = store.request_resume(
        path,
        reason="explicit operator rearm",
        external_command_id="resume-budget-rearm",
    )

    assert asyncio.run(worker._apply_control(state, FakeActions())) is True
    assert state["controls"][-1]["status"] == "applied"
    first_child = _active_hop(state)
    assert first_child["hop_id"] == 13
    assert state["execution_budget"]["epoch"] == 2
    assert state["execution_budget"]["charged_hop_ids"] == [13]

    for _ in range(13):
        _accept_self_route_guard_decision(worker, state, "PLAN")

    assert state["status"] == "RUNNING"
    assert state["route_seq"] == 25
    assert _active_hop(state)["hop_id"] == 26


def test_unrelated_blocked_resume_does_not_reset_self_route_streak(tmp_path: Path):
    from test_cdpa_worker import _accept_self_route_guard_decision

    _config, store, state, worker = setup_task(
        tmp_path, task_id="task-self-route-unrelated-resume"
    )
    _accept_self_route_guard_decision(worker, state, "PLAN")
    _accept_self_route_guard_decision(worker, state, "PLAN")
    active = _active_hop(state)
    state.update(
        status="BLOCKED",
        kanban_column="BLOCKED",
        block_code="role_offline",
        block_retryable=False,
        block_reason="operational role recovery",
        active_action="blocked",
    )
    store.save(state["manifest_path"], state)
    state = store.request_resume(
        state["manifest_path"],
        reason="recover unrelated operational block",
        external_command_id="resume-unrelated-block",
    )
    control = state["controls"][-1]

    assert asyncio.run(worker._apply_control(state, FakeActions())) is True
    assert control["status"] == "recovering"
    asyncio.run(worker._recover_resume_control(state, control, FakeActions()))
    assert control["status"] == "applied"
    assert state["block_code"] is None
    assert _active_hop(state)["hop_id"] == active["hop_id"]

    _accept_self_route_guard_decision(worker, state, "PLAN")
    assert state["status"] == "RUNNING"
    assert state["block_code"] is None
    assert state["execution_budget"]["charged_hop_ids"] == [1, 2, 3, 4]


def test_interrupted_paused_resume_does_not_rearm_self_route_streak_after_reload(tmp_path: Path):
    from test_cdpa_worker import _accept_self_route_guard_decision

    config, store, state, worker = setup_task(
        tmp_path, task_id="task-self-route-paused-interrupted"
    )
    _accept_self_route_guard_decision(worker, state, "PLAN")
    _accept_self_route_guard_decision(worker, state, "PLAN")
    active = _active_hop(state)
    handoff = (
        f".plan/{state['team']}/{active['physical_role']}_turn{active['turn']}_"
        f"{state['task_id']}.md"
    )
    active["response"] = json.dumps({"route": "PLAN", "handoff": handoff})
    active["state"] = "responded"
    state["status"] = "PAUSED"
    state["kanban_column"] = "PAUSED"
    state["resume_column"] = "PLANNING"
    state["pause_reason"] = "operator paused before consuming response"
    path = Path(state["manifest_path"])
    store.save(path, state)
    state = store.request_resume(
        path,
        reason="operator resume interrupted before verified completion",
        external_command_id="resume-paused-interrupted",
    )

    assert asyncio.run(worker._apply_control(state, FakeActions(), path)) is True
    persisted = store.load(path)
    control = persisted["controls"][-1]
    assert control["status"] == "recovering"
    assert control["result"]["outcome"] == "recovering"
    assert control["result"]["before"]["status"] == "PAUSED"

    restarted = worker_module.CDPAWorker(config, store=store)
    assert persisted["execution_budget"]["charged_hop_ids"] == [1, 2, 3]

    source = _active_hop(persisted)
    _accept_self_route_guard_decision(restarted, persisted, "PLAN")

    child = _active_hop(persisted)
    assert source["state"] == "routed"
    assert persisted["status"] == "RUNNING"
    assert persisted["block_code"] is None
    assert child["hop_id"] == 4
    assert persisted["execution_budget"]["charged_hop_ids"] == [1, 2, 3, 4]
    assert RequestLedger(child["ledger_path"]).peek(child["request_id"]) is None


def _accepted_identity_graph(user_message_id: str, prompt: str):
    return {
        "current_node": user_message_id,
        "mapping": {
            user_message_id: {
                "id": user_message_id,
                "parent": None,
                "children": [],
                "message": {
                    "id": user_message_id,
                    "author": {"role": "user"},
                    "content": {"content_type": "text", "parts": [prompt]},
                },
            }
        },
    }


def test_resume_accepted_root_canonicalizes_from_exact_owned_local_page_without_backend_search(
    tmp_path: Path,
):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-root-local"
    )
    hop["conversation_url"] = "https://chatgpt.com/"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/"
    snapshot = _accepted_snapshot(receipt)
    snapshot.session_id = "7db2aba2-cea8-43b1-9944-c683731c8f07"
    snapshot.url = f"https://chatgpt.com/c/{snapshot.session_id}"
    snapshot.conversation_url = snapshot.url

    class Client:
        async def assert_ownership(self):
            return snapshot

    acquired = AcquiredRole(
        Client(), receipt.binding.page_id, "https://chatgpt.com/c/7db2aba2-cea8-43b1-9944-c683731c8f07", False, False
    )
    calls = {"search": 0, "graph": 0}

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired
        async def backend_search_conversations(self, *_args, **_kwargs):
            calls["search"] += 1
            raise AssertionError("accepted identity recovery must not search backend history")
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("accepted identity recovery must not fetch conversation graph")

    enriched = asyncio.run(
        worker._discover_accepted_conversation_identity(state, hop, Actions(), receipt)
    )

    assert calls == {"search": 0, "graph": 0}
    assert enriched.conversation_id == "7db2aba2-cea8-43b1-9944-c683731c8f07"
    durable = RequestLedger(hop["ledger_path"]).get(hop["request_id"])
    assert durable is not None
    assert durable.receipt["conversation_id"] == "7db2aba2-cea8-43b1-9944-c683731c8f07"
    assert durable.attempts == 1


def test_resume_accepted_root_message_id_only_uses_same_local_identity_proof(tmp_path: Path):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-root-message-only"
    )
    message_only = replace(receipt, user_turn_id=None)
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=message_only.to_dict())
    hop["receipt"] = message_only.to_dict()
    snapshot = _accepted_snapshot(message_only)
    snapshot.session_id = "c190c46f-b2b1-402e-992a-8b03a2c71f30"
    snapshot.url = f"https://chatgpt.com/c/{snapshot.session_id}"
    snapshot.conversation_url = snapshot.url

    class Client:
        async def assert_ownership(self):
            return snapshot

    acquired = AcquiredRole(
        Client(), message_only.binding.page_id, "https://chatgpt.com/c/c190c46f-b2b1-402e-992a-8b03a2c71f30", False, False
    )

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired
        async def backend_search_conversations(self, *_args, **_kwargs):
            raise AssertionError("message-only identity must not search backend history")
        async def backend_conversation(self, *_args, **_kwargs):
            raise AssertionError("message-only identity must not fetch graph")

    enriched = asyncio.run(
        worker._discover_accepted_conversation_identity(state, hop, Actions(), message_only)
    )
    assert enriched.conversation_id == "c190c46f-b2b1-402e-992a-8b03a2c71f30"
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == 1


@pytest.mark.parametrize("failure", ["missing_page", "wrong_page", "unsaved_page"])
def test_resume_accepted_root_unresolved_local_identity_never_rebinds_or_searches_backend(
    tmp_path: Path, failure: str
):
    _store, state, worker, _path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id=f"task-resume-root-{failure}"
    )
    calls = {"search": 0, "graph": 0}
    if failure == "missing_page":
        acquired = None
    else:
        snapshot = _accepted_snapshot(receipt)
        snapshot.session_id = None if failure == "unsaved_page" else "wrong-canonical"

        class Client:
            async def assert_ownership(self):
                return snapshot

        page_id = "different-page" if failure == "wrong_page" else receipt.binding.page_id
        acquired = AcquiredRole(Client(), page_id, "https://chatgpt.com/", False, False)

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired
        async def backend_search_conversations(self, *_args, **_kwargs):
            calls["search"] += 1
            raise AssertionError("unresolved local identity must not search backend history")
        async def backend_conversation(self, *_args, **_kwargs):
            calls["graph"] += 1
            raise AssertionError("unresolved local identity must not fetch graph")

    with pytest.raises(worker_module.GraphIdentityError):
        asyncio.run(
            worker._discover_accepted_conversation_identity(state, hop, Actions(), receipt)
        )

    assert calls == {"search": 0, "graph": 0}
    durable = RequestLedger(hop["ledger_path"]).get(hop["request_id"])
    assert durable is not None
    assert durable.receipt.get("conversation_id") in (None, "")
    assert durable.attempts == 1


def test_route_plan_explicitly_reconciles_only_unresolved_accepted_send(tmp_path: Path):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-accepted-root-route-plan"
    )
    receipt = replace(receipt, user_turn_id=None)
    RequestLedger(hop["ledger_path"]).update(hop["request_id"], receipt=receipt.to_dict())
    hop["receipt"] = receipt.to_dict()
    hop["conversation_url"] = "https://chatgpt.com/"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/"
    state.update(
        status="BLOCKED",
        kanban_column="BLOCKED",
        block_code="accepted_conversation_identity_unresolved",
        block_retryable=False,
        block_reason="accepted conversation identity could not be verified",
        active_action="blocked",
    )
    state = store.save(path, state)
    queued = store.request_control(
        path,
        "route_plan",
        role="PLAN",
        reason="reconcile accepted orphan without replay",
        external_command_id="accepted-root-route-plan-once",
    )
    old_record = RequestLedger(hop["ledger_path"]).get(hop["request_id"])

    assert asyncio.run(worker._apply_control(queued, FakeActions(), path)) is True

    control = queued["controls"][-1]
    old_hop = next(item for item in queued["hops"] if item["hop_id"] == hop["hop_id"])
    child = _active_hop(queued)
    preserved = RequestLedger(old_hop["ledger_path"]).get(old_hop["request_id"])
    assert control["status"] == "applied"
    assert old_hop["state"] == "abandoned"
    assert old_hop["receipt"] == receipt.to_dict()
    assert child["kind"] == "accepted_send_reconciliation"
    assert child["target_role"] == "PLAN"
    assert child["state"] == "pre_send"
    assert child["request_id"] != old_hop["request_id"]
    assert "must not be replayed" in child["handoff"]
    assert "must not be repeated" in child["handoff"]
    assert old_record is not None and preserved is not None
    assert preserved.status is RequestStatus.SENT
    assert preserved.attempts == old_record.attempts == 1
    assert preserved.receipt == old_record.receipt
    assert queued["block_code"] is None


def test_btm_like_reconciliation_plan_can_terminalize_from_durable_evidence_without_external_mutation(
    tmp_path: Path
):
    store, state, worker, path, hop, receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-btm-like-accepted-root"
    )
    prior_report = ".plan/alpha/alpha-review_turn1_task-btm-like-accepted-root.md"
    prior_path = tmp_path / prior_report
    prior_path.parent.mkdir(parents=True, exist_ok=True)
    prior_path.write_text(
        "Durable business evidence: project 2331913 applied exactly once; requests 19->20.",
        encoding="utf-8",
    )
    state["reports"] = [{"path": prior_report}]
    hop["conversation_url"] = "https://chatgpt.com/"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/"
    state.update(
        status="BLOCKED",
        kanban_column="BLOCKED",
        block_code="accepted_conversation_identity_unresolved",
        block_retryable=False,
        block_reason="accepted conversation identity could not be verified",
        active_action="blocked",
    )
    state = store.save(path, state)
    queued = store.request_control(
        path,
        "route_plan",
        role="PLAN",
        reason="reconcile bookkeeping only",
        external_command_id="btm-like-route-plan-once",
    )
    external_mutations: list[str] = []

    assert asyncio.run(worker._apply_control(queued, FakeActions(), path)) is True
    child = _active_hop(queued)
    old_hop = next(item for item in queued["hops"] if item["hop_id"] == hop["hop_id"])
    assert prior_report in child["handoff"]
    assert "must not be repeated" in child["handoff"]

    asyncio.run(worker._pre_send(queued, child, FakeActions()))
    report_relative = child["expected_report_path"]
    report = tmp_path / report_relative
    report.parent.mkdir(parents=True, exist_ok=True)
    footer = json.dumps({"route": "DONE", "handoff": report_relative})
    report.write_text(
        "# PLAN reconciliation\n\n"
        "## Evidence\n"
        "- Accepted request preserved without replay or external mutation.\n"
        f"CDPA-RESULT {child['report_result']['key']}: {footer}\n",
        encoding="utf-8",
    )
    child["response"] = json.dumps({"route": "DONE", "handoff": report_relative})
    child["state"] = "responded"
    worker._responded(queued, child)

    preserved = RequestLedger(old_hop["ledger_path"]).get(old_hop["request_id"])
    assert queued["status"] == "DONE"
    assert queued["terminal_state"] == "DONE"
    assert external_mutations == []
    assert preserved is not None and preserved.status is RequestStatus.SENT
    assert preserved.attempts == 1
    assert preserved.receipt == receipt.to_dict()


def test_route_plan_does_not_bypass_other_accepted_inflight_wait(tmp_path: Path):
    store, state, worker, path, hop, _receipt, _sent_at = _prepare_sent_waiting_task(
        tmp_path, task_id="task-accepted-root-route-plan-guard"
    )
    state.update(
        status="BLOCKED",
        kanban_column="BLOCKED",
        block_code="role_offline",
        block_retryable=False,
        block_reason="ordinary accepted wait",
        active_action="blocked",
    )
    state = store.save(path, state)
    before_hops = len(state["hops"])
    with pytest.raises(ValueError, match="PLAN is already the active role"):
        store.request_control(
            path,
            "route_plan",
            role="PLAN",
            reason="must remain rejected",
            external_command_id="accepted-root-route-plan-guard",
        )
    unchanged = store.load(path)
    assert unchanged["status"] == "BLOCKED"
    assert unchanged["active_hop_id"] == hop["hop_id"]
    assert len(unchanged["hops"]) == before_hops
    assert not unchanged.get("controls")



def test_recovering_resume_control_survives_worker_restart_and_observes_active_page(
    tmp_path: Path, monkeypatch
):
    _config, store, state, worker = setup_task(
        tmp_path, task_id="task-resume-recovering-restart"
    )
    path = Path(state["manifest_path"])
    endpoint_id = state["browser_endpoint_id"]
    role = state["roles"]["PLAN"]
    role.update(
        browser_endpoint_id=endpoint_id,
        page_id="WEB:recovering-active",
        page_url="https://chatgpt.com/c/recovering-active",
        online=True,
        status="active",
    )
    state = _queue_blocked_resume(
        store,
        state,
        code="unexpected_error",
        reason="worker stopped while Resume was being recovered",
    )
    control = state["controls"][-1]
    state["status"] = "RUNNING"
    state["kanban_column"] = "PLAN"
    state["active_action"] = "resuming"
    state["block_code"] = None
    state["block_retryable"] = False
    state["block_reason"] = None
    control["status"] = "recovering"
    control["command_state"] = "RUNNING"
    control["result"] = {
        "outcome": "recovering",
        "action": "none",
        "reason_code": "resume_requested",
        "reason": "Operator requested verified continuation.",
        "postcondition": None,
    }
    state = store.save(path, state)

    class Actions:
        async def preflight_role(self, _state, _role):
            return []

        async def locate_owned(self, current_state, logical_role):
            record = current_state["roles"][logical_role]
            return AcquiredRole(
                client=SimpleNamespace(),
                page_id=record["page_id"],
                url=record["page_url"],
                created=False,
                new_chat=False,
            )

        async def acquire(self, _state, _role, **_kwargs):
            raise UnsafePageStateError("page is already responding")

    actions = Actions()
    fresh_worker = worker_module.CDPAWorker(worker.config, store=store)
    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: actions)

    recovered = asyncio.run(
        fresh_worker.advance(
            path,
            SimpleNamespace(pages=[]),
            endpoint_id=endpoint_id,
        )
    )

    active = _active_hop(recovered)
    resumed = recovered["controls"][-1]
    assert recovered["status"] == "RUNNING", {
        "status": recovered.get("status"),
        "action": recovered.get("active_action"),
        "block_code": recovered.get("block_code"),
        "block_reason": recovered.get("block_reason"),
        "control": resumed,
    }
    assert recovered["active_action"] == "wait_response"
    assert active["state"] == "waiting"
    assert active["observed_existing_response"] is True
    assert resumed["status"] == "applied"
    assert resumed["result"]["action"] == "observe_existing_response"
    assert resumed["result"]["postcondition"] == "response_observation_started"


@pytest.mark.parametrize("mode", ["temporary", "persistent"])
def test_clean_empty_terminal_auto_repairs_immediately_option_b(tmp_path: Path, monkeypatch, mode: str):
    from test_cdpa_temporary_workflow import TemporaryWorkflowActions

    store, state, worker, path, hop, receipt, _ = _prepare_sent_waiting_task(
        tmp_path, task_id=f"task-opt-b-{mode}", conversation_mode=mode,
    )
    original_url = "https://chatgpt.com/c/exact-opt-b" + ("?temporary-chat=true" if mode == "temporary" else "")
    hop["conversation_url"] = original_url
    state["roles"]["PLAN"]["page_url"] = original_url
    state = store.save(path, state)
    hop = _active_hop(state)
    user = MessageSnapshot("user", receipt.user_message_id, receipt.user_turn_id, receipt.prompt, ())
    assistant = MessageSnapshot("assistant", "blank-assistant", "blank-turn", "", ("copy",))
    snapshot = replace(
        ready_client(state, "PLAN").assert_ownership.return_value,
        url=original_url,
        state=ChatGPTState.WAITING_PROMPT,
        send_enabled=False,
        stop_visible=False,
        messages=(user, assistant),
    )

    class Client:
        binding = receipt.binding
        page = SimpleNamespace(
            evaluate=AsyncMock(return_value=state["roles"]["PLAN"].get("temporary_document_id"))
        )

        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

        def page_observation(self):
            return {"status": "IS_STREAMING"}

    acquired = AcquiredRole(Client(), receipt.binding.page_id, original_url, False, False)

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())
    monkeypatch.setattr(
        worker.role_controller, "policy", replace(worker.role_controller.policy, response_stable_seconds=0)
    )
    browser = SimpleNamespace(pages=[])

    first = asyncio.run(worker.advance(path, browser))
    assert _active_hop(first)["wait"]["controller_reason"] == "empty_terminal_observing"

    second = asyncio.run(worker.advance(path, browser))
    repair = _active_hop(second)
    assert second["status"] == "RUNNING"
    assert repair["kind"] == "route_repair"
    assert repair["parent_hop_id"] == hop["hop_id"]
    parent = next(item for item in second["hops"] if item["hop_id"] == hop["hop_id"])
    assert parent["wait"]["controller_reason"] == "empty_terminal_report_repair"
    assert parent["receipt"] == receipt.to_dict()


@pytest.mark.parametrize("stale_report", [False, True])
def test_resume_valid_route_json_missing_or_stale_report_queues_report_repair(
    tmp_path: Path, monkeypatch, stale_report: bool
):
    store, state, worker, path, plan, _, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-missing-report-json", conversation_mode="persistent",
    )
    plan_path = plan["expected_report_path"]
    (tmp_path / plan_path).write_text(
        f"# PLAN handoff\n\nCDPA-RESULT {plan['report_result']['key']}: "
        + json.dumps({"route": "DEV", "handoff": plan_path})
        + "\n",
        encoding="utf-8",
    )
    asyncio.run(worker._waiting(state, plan, None, path))
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    receipt, _ = _accept_test_hop(state, hop)
    hop["conversation_url"] = "https://chatgpt.com/c/dev-report-repair"
    state["roles"]["DEV"]["page_url"] = hop["conversation_url"]
    if stale_report:
        stale_file = tmp_path / hop["expected_report_path"]
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_text("# Stale prior report content\nROUTE: PAUSE\n", encoding="utf-8")
        worker._prepare_report_result(state, hop, hop["expected_report_path"])
    worker._start_wait_budget_from_sent(hop)
    hop["wait"]["controller_progress_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    blocked = store.save(path, {**state, "status": "BLOCKED", "block_code": "accepted_report_latest_turn_unverified", "block_reason": "missing"})
    _queue_blocked_resume(store, blocked, code="accepted_report_latest_turn_unverified", reason="missing")

    user = MessageSnapshot("user", receipt.user_message_id, receipt.user_turn_id, receipt.prompt, ())
    reply = MessageSnapshot(
        "assistant", "turn4-assistant", "turn4-a",
        json.dumps({"route": "PLAN", "handoff": hop["expected_report_path"]}),
        (),
    )
    snapshot = replace(
        ready_client(state, "DEV").assert_ownership.return_value,
        url=hop["conversation_url"],
        state=ChatGPTState.WAITING_PROMPT,
        send_enabled=False,
        stop_visible=False,
        messages=(user, reply),
    )

    class Client:
        binding = receipt.binding

        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

    acquired = AcquiredRole(Client(), receipt.binding.page_id, hop["conversation_url"], False, False)

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())
    monkeypatch.setattr(
        worker.role_controller, "policy", replace(worker.role_controller.policy, response_stable_seconds=0)
    )
    resumed = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))
    if resumed["controls"][-1]["status"] == "recovering":
        resumed = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = resumed["controls"][-1]
    repair = _active_hop(resumed)
    assert control["status"] == "recovery_required", control["result"]
    assert resumed["status"] == "BLOCKED"
    assert repair["kind"] != "report_repair"
    assert not repair.get("route")
    assert not repair.get("report_path")

    # A completed assistant DOM JSON without a signed report is not authority.
    # A later valid report must still be recoverable on explicit Resume.
    expected = hop["expected_report_path"]
    footer = json.dumps({"route": "PLAN", "handoff": expected})
    (tmp_path / expected).write_text(
        f"# DEV report\n\nCDPA-RESULT {hop['report_result']['key']}: {footer}\n",
        encoding="utf-8",
    )
    requeued = store.request_resume(path, reason="reconcile signed report")
    latest = requeued["controls"][-1]
    asyncio.run(worker._recover_resume_waiting(
        requeued, _active_hop(requeued), latest, Actions(),
    ))
    assert latest["result"]["postcondition"] == "report_route_recovered"
    assert _active_hop(requeued)["target_role"] == "PLAN"


def test_resume_submitting_trailing_user_and_stale_stream_status_repairs(tmp_path: Path, monkeypatch):
    from playwright_auto.chatgpt_models import classify_chatgpt_state

    store, state, worker, path, hop, receipt, _ = _prepare_sent_waiting_task(
        tmp_path, task_id="task-resume-submitting-user", conversation_mode="temporary",
    )
    original_url = "https://chatgpt.com/c/mcd-flex-exact?temporary-chat=true"
    hop["conversation_url"] = original_url
    state["roles"]["PLAN"]["page_url"] = original_url
    worker._start_wait_budget_from_sent(hop)
    hop["wait"]["controller_progress_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    hop["wait"]["network_open_seen_for_hop"] = True
    blocked = store.save(
        path, {**state, "status": "BLOCKED", "block_code": "response_terminal_missing", "block_reason": "timeout"}
    )
    _queue_blocked_resume(store, blocked, code="response_terminal_missing", reason="timeout")

    user = MessageSnapshot("user", receipt.user_message_id, receipt.user_turn_id, receipt.prompt, ())
    real_dom_state = classify_chatgpt_state(
        {"composer_present": True, "composer_text": "", "messages": [user.to_dict()]}
    )
    assert real_dom_state is ChatGPTState.SUBMITTING
    snapshot = replace(
        ready_client(state, "PLAN").assert_ownership.return_value,
        url=original_url,
        state=real_dom_state,
        send_enabled=False,
        stop_visible=False,
        messages=(user,),
    )

    class Client:
        binding = receipt.binding
        page = SimpleNamespace(
            evaluate=AsyncMock(return_value=state["roles"]["PLAN"].get("temporary_document_id"))
        )

        async def wait_snapshot(self, _receipt, **_kwargs):
            return snapshot

        def page_observation(self):
            # Status label can be stale; the exact HTTP request has closed.
            return {
                "status": "IS_STREAMING", "listener_attached": True,
                "active_live_request_count": 0, "live_request_seen": True,
            }

    acquired = AcquiredRole(Client(), receipt.binding.page_id, original_url, False, False)

    class Actions:
        async def locate_owned(self, *_args, **_kwargs):
            return acquired

    monkeypatch.setattr(worker_module, "CDPATabActions", lambda *_args, **_kwargs: Actions())
    monkeypatch.setattr(
        worker.role_controller, "policy", replace(worker.role_controller.policy, response_stable_seconds=0)
    )
    resumed = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))
    if resumed["controls"][-1]["status"] == "recovering":
        resumed = asyncio.run(worker.advance(path, SimpleNamespace(pages=[])))

    control = resumed["controls"][-1]
    repair = _active_hop(resumed)
    assert control["status"] == "applied", json.dumps(control["result"], ensure_ascii=False)
    assert control["result"]["postcondition"] == "route_repair_queued"
    assert resumed["status"] == "RUNNING"
    assert resumed["block_code"] is None
    assert repair["kind"] == "route_repair"
    assert repair["parent_hop_id"] == hop["hop_id"]
