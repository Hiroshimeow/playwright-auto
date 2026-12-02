from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from playwright_auto.cdpa_conversations import ConversationWriterLease
from playwright_auto.cdpa_runtime_db import RuntimeDB
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.chatgpt import MessageBaseline, PageBinding, SendReceipt, prompt_digest
from playwright_auto.durable import RequestLedger, RequestStatus


def persist_gate_c_receipt(tmp_path, state, hop, page_id):
    role = "PLAN"
    physical_role = "team-plan"
    state["team"] = "team"
    state["manifest_path"] = str(tmp_path / "manifest.json")
    hop.update(
        target_role=role, physical_role=physical_role, hop_id="first-hop",
        prompt_sha256=prompt_digest(hop["prompt"]),
    )
    ledger = RequestLedger(tmp_path / "requests.json")
    record = ledger.begin(
        request_id=hop["request_id"], role=physical_role, prompt=hop["prompt"],
        source_context={
            "task_id": state["task_id"], "team": state["team"],
            "hop_id": hop["hop_id"], "manifest": state["manifest_path"],
        },
        render_request_marker=False,
    )
    binding = PageBinding(page_id, physical_role)
    baseline = MessageBaseline(frozenset(), frozenset(), frozenset(), frozenset())
    receipt = SendReceipt(
        prompt=record.rendered_prompt, prompt_sha256=prompt_digest(record.rendered_prompt),
        binding=binding, baseline=baseline, attempts=1, session_id_before=None,
        accepted_via="exact_user_message", user_message_id="accepted-user",
    )
    ledger.update(record.request_id, status=RequestStatus.SENDING, binding=binding, baseline=baseline, attempts=1)
    ledger.update(record.request_id, status=RequestStatus.SENT, accepted_at=1.0, receipt=receipt.to_dict())
    return ledger


def test_gate_c_preserves_fresh_chat_provenance_across_sending_reacquire(tmp_path):
    db = RuntimeDB(tmp_path / "fresh-reacquire.sqlite3")
    db.ensure_schema()
    writer = ConversationWriterLease(db)

    class Endpoints:
        @staticmethod
        def get(_endpoint_id):
            return {"endpoint_id": "ep-fresh", "cdp_url": "http://127.0.0.1:9222"}

    class Client:
        @staticmethod
        async def assert_ownership():
            return SimpleNamespace(messages=[])

    worker = object.__new__(CDPAWorker)
    worker.runtime_db = db
    worker.store = SimpleNamespace(endpoints=Endpoints())
    worker._endpoint_pool = None

    state = {
        "task_id": "fresh-task",
        "conversation_mode": "persistent",
        "roles": {
            "PLAN": {
                "conversation_generation": 1,
                "page_id": "page-fresh",
                "page_url": "https://chatgpt.com/",
            }
        },
    }
    hop = {
        "browser_endpoint_id": "ep-fresh",
        "request_id": "fresh-request-1",
        "prompt": "research prompt",
        "conversation_generation": 1,
        "generation_started_here": True,
    }
    acquired = SimpleNamespace(
        page_id="page-fresh",
        url="https://chatgpt.com/",
        new_chat=False,
        client=Client(),
    )

    try:
        _writer, lease, attempt = asyncio.run(
            worker._gate_c_prepare_browser_send(state, hop, "PLAN", acquired)
        )
        binding = writer.get_binding(state["roles"]["PLAN"]["conversation_binding_id"])
        assert binding["verified_new_chat"] is True
        assert binding["canonical_conversation_id"] is None
        assert binding["provisional_writer_identity_key"] == lease["writer_identity_key"]
        assert attempt["state"] == "intent_recorded"
    finally:
        db.close()


@pytest.mark.parametrize(
    "provisional_url",
    ["https://chatgpt.com/", "https://chatgpt.com/c/local-chatgpt%3Ashared-placeholder"],
)
def test_gate_c_accepted_fresh_chat_keeps_page_writer_until_canonicalized(tmp_path, provisional_url):
    db = RuntimeDB(tmp_path / "fresh-accepted-local.sqlite3")
    db.ensure_schema()
    writer = ConversationWriterLease(db)

    class Endpoints:
        @staticmethod
        def get(_endpoint_id):
            return {"endpoint_id": "ep-fresh", "cdp_url": "http://127.0.0.1:9222"}

    class Client:
        @staticmethod
        async def assert_ownership():
            return SimpleNamespace(messages=[])

    worker = object.__new__(CDPAWorker)
    worker.runtime_db = db
    worker.store = SimpleNamespace(endpoints=Endpoints())
    worker._endpoint_pool = None

    state = {
        "task_id": "fresh-accepted-task",
        "conversation_mode": "persistent",
        "roles": {
            "PLAN": {
                "conversation_generation": 1,
                "page_id": "page-fresh-accepted",
                "page_url": provisional_url,
            }
        },
    }
    hop = {
        "browser_endpoint_id": "ep-fresh",
        "request_id": "fresh-accepted-request",
        "prompt": "research prompt",
        "conversation_generation": 1,
        "generation_started_here": True,
    }
    acquired = SimpleNamespace(
        page_id="page-fresh-accepted",
        url=provisional_url,
        new_chat=False,
        client=Client(),
    )

    try:
        _writer, lease, attempt = asyncio.run(
            worker._gate_c_prepare_browser_send(state, hop, "PLAN", acquired)
        )
        ledger = persist_gate_c_receipt(tmp_path, state, hop, acquired.page_id)
        hop["conversation_url"] = provisional_url
        worker._gate_c_mark_send_accepted(state, hop, ledger)

        binding = writer.get_binding(state["roles"]["PLAN"]["conversation_binding_id"])
        command = db.get_command(attempt["attempt_id"])
        assert binding["canonical_conversation_id"] is None
        assert binding["writer_identity_key"] == lease["writer_identity_key"]
        assert binding["provisional_writer_identity_key"] == lease["writer_identity_key"]
        assert command["payload"]["send_attempt"]["state"] == "accepted"

        hop["conversation_url"] = "https://chatgpt.com/c/canonical-fresh-chat"
        worker._gate_c_mark_send_accepted(state, hop, ledger)
        assert writer.get_binding(binding["binding_id"])["canonical_conversation_id"] == "canonical-fresh-chat"
    finally:
        db.close()


@pytest.mark.parametrize("hop_kind", ["role_restart", "accepted_send_reconciliation"])
def test_fresh_recovery_hop_binds_its_new_page_without_mutating_the_old_writer(tmp_path, hop_kind):
    from test_cdpa_stop_writer_cleanup import owned_binding
    from test_cdpa_worker import ready_client, setup_task

    _, _, state, worker = setup_task(tmp_path)
    role = state["roles"]["PLAN"]
    role["conversation_generation"] = 2
    old_id = worker._gate_c_task_binding_id(state, "PLAN")
    writer, _ = owned_binding(worker, state, "PLAN", identity=old_id)
    before = writer.get_binding(old_id)
    role.update(page_id="fresh-page-after-restart", page_url="https://chatgpt.com/")
    hop = {
        "kind": hop_kind, "request_id": "new-role-recovery-request", "prompt": "canonical prompt",
        "prompt_sha256": hashlib.sha256(b"canonical prompt").hexdigest(),
        "target_role": "PLAN",
        "browser_endpoint_id": state["browser_endpoint_id"], "conversation_generation": 2,
        "generation_started_here": True,
    }
    acquired = SimpleNamespace(page_id=role["page_id"], url=role["page_url"], new_chat=False, client=ready_client(state, "PLAN"))
    _, _, attempt = asyncio.run(worker._gate_c_prepare_browser_send(state, hop, "PLAN", acquired))
    assert attempt["owner_binding_id"] != old_id
    assert writer.get_binding(attempt["owner_binding_id"])["page_target_identity"] == acquired.page_id
    assert writer.get_binding(old_id) == before
    _, _, same_attempt = asyncio.run(worker._gate_c_prepare_browser_send(state, hop, "PLAN", acquired))
    assert same_attempt["attempt_id"] == attempt["attempt_id"]

    # A model gate can leave an intent on the old writer before any Send.
    # Reconcile that durable intent before the exact pristine request moves.
    old_key = "browser-send:other-pending-role-request"
    old_attempt, _ = writer.record_send_intent(
        writer.acquire(old_id), idempotency_key=old_key, text=hop["prompt"],
        baseline_last_user_message_id=None, baseline_user_turn_count=0,
    )
    new_hop = {**hop, "request_id": "other-pending-role-request"}
    worker._reconcile_pristine_presend_writer(state, new_hop, page_missing=True)
    assert worker.runtime_db.get_command(old_attempt["attempt_id"])["payload"]["send_attempt"]["state"] == "reconciled_absent"
    assert writer.get_binding(old_id)["binding_status"] == "sealed"


def test_persistent_preclick_failure_defers_send_intent_and_reacquires_without_mismatch(tmp_path):
    from dataclasses import replace
    from playwright_auto.cdpa_actions import AcquiredRole
    from playwright_auto.cdpa_worker import _active_hop
    from playwright_auto.chatgpt_errors import ModelVerificationError
    from playwright_auto.chatgpt_models import PageBinding
    from playwright_auto.durable import RequestLedger, RequestStatus
    from test_cdpa_worker import FakeActions, RecordingCDPASendClient, setup_task

    _, _store, state, worker = setup_task(tmp_path, task_id="task-persist-def")
    state["roles"]["PLAN"].update(status="pending", page_id=None, page_url=None)
    hop = _active_hop(state)

    class Actions(FakeActions):
        def __init__(self):
            super().__init__()
            self.current = None
            self.fresh_urls = []

        async def locate_owned(self, _state, _role):
            if self.current is None:
                return None
            return replace(self.current, created=False, new_chat=False)

        async def fresh_chat(self, st, _role, *, url="https://chatgpt.com/", clean_for_send=False):
            self.fresh_urls.append(url)
            idx = len(self.fresh_urls)
            client = RecordingCDPASendClient(task_id=st["task_id"], team=st["team"])
            client.current = replace(client.current, url=url, session_id=None, page_id=f"persist-tab-{idx}", page_role=hop["physical_role"])
            client.binding = PageBinding(page_id=f"persist-tab-{idx}", role=hop["physical_role"])
            if idx == 1:
                async def fail_model_gate(_text):
                    raise ModelVerificationError("model_verification_blocked: simulated pre-click failure")
                client.set_text = fail_model_gate
            self.current = AcquiredRole(client, client.binding.page_id, url, True, True)
            return self.current

    async def run():
        actions = Actions()
        await worker._pre_send(state, hop, actions)
        with pytest.raises(ModelVerificationError):
            await worker._sending(state, hop, actions)

        key = f"browser-send:{hop['request_id']}"
        # Deferred intent: pre-click set_text failure leaves zero Gate C send_attempt rows.
        assert worker.runtime_db.get_command_by_idempotency_key(key) is None
        assert hop.get("send_attempt_id") is None
        first_binding_id = hop["conversation_binding_id"]
        assert RequestLedger(hop["ledger_path"]).peek(hop["request_id"]).status is RequestStatus.NEW

        # Simulate tab loss + block on old tab, then operator Resume.
        worker._block(state, "model failed", code="model_verification_blocked", retryable=False)
        actions.current = None
        control = {"action": "resume", "status": "recovering"}
        try:
            await worker._recover_resume_sending(state, hop, control, actions)
        finally:
            worker._release_endpoint_admission()
        assert control["status"] == "applied"
        writers = ConversationWriterLease(worker.runtime_db)
        assert writers.get_binding(first_binding_id)["binding_status"] == "sealed"

        # Replacement fresh tab binds and dispatches cleanly without CONVERSATION_IDENTITY_MISMATCH.
        await worker._sending(state, hop, actions)
        assert state.get("block_code") is None, state.get("block_reason")
        assert hop["state"] == "sent"
        assert hop["conversation_binding_id"] != first_binding_id
        attempt_row = worker.runtime_db.get_command(hop["send_attempt_id"])
        assert attempt_row["payload"]["send_attempt"]["state"] == "accepted"

    asyncio.run(run())


def test_post_intent_send_failure_still_records_unconfirmed_and_blocks_drift(tmp_path):
    from dataclasses import replace
    from playwright_auto.cdpa_actions import AcquiredRole
    from playwright_auto.cdpa_worker import _active_hop
    from playwright_auto.chatgpt_errors import UnsafePageStateError
    from playwright_auto.chatgpt_models import PageBinding
    from playwright_auto.durable import RequestLedger, RequestStatus
    from test_cdpa_worker import FakeActions, RecordingCDPASendClient, setup_task

    _, _store, state, worker = setup_task(tmp_path, task_id="task-post-intent-2")
    hop = _active_hop(state)

    class Actions(FakeActions):
        def __init__(self):
            super().__init__()
            self.current = None

        async def locate_owned(self, _state, _role):
            return replace(self.current, created=False, new_chat=False) if self.current else None

        async def fresh_chat(self, st, _role, *, url="https://chatgpt.com/", clean_for_send=False):
            client = RecordingCDPASendClient(task_id=st["task_id"], team=st["team"])
            client.current = replace(client.current, url=url, session_id=None, page_id="post-tab-1", page_role=hop["physical_role"])
            client.binding = PageBinding(page_id="post-tab-1", role=hop["physical_role"])
            async def fail_during_send(prompt, *, after_send_click=None, **_kw):
                if after_send_click is not None:
                    after_send_click()
                raise UnsafePageStateError("ambiguous failure during click")
            client.send = fail_during_send
            self.current = AcquiredRole(client, client.binding.page_id, url, True, True)
            return self.current

    async def run():
        actions = Actions()
        await worker._pre_send(state, hop, actions)
        with pytest.raises(UnsafePageStateError):
            await worker._sending(state, hop, actions)

        assert hop.get("send_attempt_id") is not None
        row = worker.runtime_db.get_command(hop["send_attempt_id"])
        assert row["payload"]["send_attempt"]["state"] == "unconfirmed"
        assert RequestLedger(hop["ledger_path"]).peek(hop["request_id"]).status is RequestStatus.SENDING

        # If the tab identity now changes, Gate C still fails closed with CONVERSATION_IDENTITY_MISMATCH.
        drifted = replace(actions.current, page_id="post-tab-2")
        actions.current = drifted
        await worker._sending(state, hop, actions)
        assert state["status"] == "BLOCKED"
        assert state["block_code"] == "CONVERSATION_IDENTITY_MISMATCH"

    asyncio.run(run())
