"""Option B recovery tests: Resume report fallback and flexible Restart Role."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_commands import workflow_control_eligibility
from playwright_auto.cdpa_conversations import ConversationWriterLease
from playwright_auto.dashboard_api import APIError, DashboardAPI
from test_cdpa_stop_writer_cleanup import StopActions, owned_binding, stop
from test_cdpa_worker import setup_task


class _FakeRestartPage:
    def __init__(self, *, url="https://chatgpt.com/", close_log=None):
        self.url = url
        self.closed = False
        self._close_log = close_log

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True
        if self._close_log is not None:
            self._close_log.append(self.url)


class _FakeRestartClient:
    def __init__(self, page, *, page_id="tab-new"):
        self.page = page
        self.page_id = page_id


class _FakeRestartActions:
    def __init__(self, *, old_page=None, old_role="PLAN"):
        self.old_page = old_page
        self.old_role = old_role
        self.stopped = []
        self.restarted_roles = []
        self.closed_pages = []

    async def locate_owned(self, _state, role):
        if self.old_page is None or role != self.old_role:
            return None
        return AcquiredRole(
            client=_FakeRestartClient(self.old_page, page_id="tab-old"),
            page_id="tab-old",
            url=self.old_page.url,
            created=False,
            new_chat=False,
        )

    async def stop_if_active(self, acquired):
        self.stopped.append(acquired.page_id)
        return True

    async def restart(self, _state, role, **_kwargs):
        self.restarted_roles.append(role)
        new_page = _FakeRestartPage(url="https://chatgpt.com/")
        return AcquiredRole(
            client=_FakeRestartClient(new_page, page_id=f"new-{role.lower()}"),
            page_id=f"new-{role.lower()}",
            url="https://chatgpt.com/",
            created=True,
            new_chat=True,
        )


def test_restart_role_reopens_stopped_task_from_latest_handoff(tmp_path):
    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV", "REVIEW"))
    path = Path(state["manifest_path"])
    state["hops"][0]["state"] = "routed"
    state["hops"][0]["route"] = "DEV"
    worker._append_hop(
        state,
        source_role="PLAN",
        target_role="DEV",
        handoff="Implement the Option B recovery handler carefully.",
    )
    state["active_role"] = "DEV"
    state = store.save(path, state)
    stopped = stop(store, state, worker, StopActions())
    assert stopped["status"] == "STOPPED"

    elig = workflow_control_eligibility(stopped, "restart_role", role="DEV")
    assert elig["eligible"] is True
    assert elig["requires_confirmation"] is True

    with pytest.raises(ValueError, match="confirmation|STOPPED"):
        store.request_control(path, "restart_role", role="DEV", confirmed=False)

    requested = store.request_control(
        path, "restart_role", role="DEV", reason="Reopen DEV after accidental stop", confirmed=True,
    )
    actions = _FakeRestartActions()
    asyncio.run(worker._apply_control(requested, actions, path))

    reopened = store.load(path)
    assert reopened["status"] == "RUNNING"
    assert reopened["terminal_state"] is None
    assert reopened["active_role"] == "DEV"
    assert reopened["hops"][-1]["kind"] == "role_restart"
    assert reopened["hops"][-1]["conversation_url"] is None
    assert "Implement the Option B recovery handler carefully." in reopened["hops"][-1]["handoff"]
    assert actions.restarted_roles == ["DEV"]


def test_restart_role_closes_crossed_tab_and_allows_non_active_role(tmp_path):
    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV"))
    path = Path(state["manifest_path"])
    writers, _ = owned_binding(worker, state, "PLAN", provisional=False)
    lease = writers.acquire("PLAN")
    writers.record_send_intent(
        lease,
        idempotency_key="sent-plan-1",
        text="prompt",
        baseline_last_user_message_id=None,
        baseline_user_turn_count=0,
    )
    state["hops"][0].update(
        state="waiting",
        conversation_url="https://chatgpt.com/c/11111111-1111-4111-8111-111111111111",
        receipt={"accepted": True, "user_message_id": "m-1"},
    )
    state["status"] = "RUNNING"
    state = store.save(path, state)

    old_page = _FakeRestartPage(url="https://chatgpt.com/c/11111111-1111-4111-8111-111111111111")
    actions = _FakeRestartActions(old_page=old_page, old_role="PLAN")
    requested = store.request_control(path, "restart_role", role="PLAN", confirmed=True)
    asyncio.run(worker._apply_control(requested, actions, path))

    saved = store.load(path)
    assert saved["controls"][-1]["status"] == "applied", saved["controls"][-1]
    assert saved["status"] == "RUNNING"
    assert saved["active_role"] == "PLAN"
    assert old_page.closed is True
    assert actions.stopped == ["tab-old"]
    assert writers.get_binding("PLAN")["binding_status"] == "sealed"
    assert saved["hops"][0]["state"] == "abandoned"
    assert saved["hops"][-1]["kind"] == "role_restart"
    assert saved["hops"][-1]["conversation_url"] is None

    # Can also target non-active role DEV directly cleanly.
    dev_req = store.request_control(path, "restart_role", role="DEV", confirmed=True)
    asyncio.run(worker._apply_control(dev_req, _FakeRestartActions(), path))
    switched = store.load(path)
    assert switched["active_role"] == "DEV"
    assert switched["hops"][-1]["target_role"] == "DEV"


def test_resume_recovers_verified_report_from_non_blocked_paused_state(tmp_path):
    from playwright_auto.cdpa_routes import REPORT_RESULT_LABEL
    from test_cdpa_temporary_workflow import TemporaryWorkflowActions
    from test_cdpa_worker import _accept_test_hop

    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV"))
    path = Path(state["manifest_path"])
    hop = state["hops"][0]
    asyncio.run(worker._pre_send(state, hop, TemporaryWorkflowActions()))
    _accept_test_hop(state, hop)
    worker._start_wait_budget_from_sent(hop)
    expected_report = (tmp_path / hop["expected_report_path"]).resolve()
    expected_report.parent.mkdir(parents=True, exist_ok=True)
    result_key = hop["report_result"]["key"]
    footer = json.dumps({"route": "DEV", "handoff": hop["expected_report_path"]})
    expected_report.write_text(
        f"# Plan Report\n\nReport verified on disk; proceed to DEV.\n\n{REPORT_RESULT_LABEL} {result_key}: {footer}\n",
        encoding="utf-8",
    )
    state["status"] = "PAUSED"
    state = store.save(path, state)

    control = {
        "control_id": 1,
        "action": "resume",
        "role": "PLAN",
        "origin": "operator",
        "status": "recovering",
        "result": {"before": {"status": "PAUSED", "block_code": None}},
    }
    state["controls"] = [control]
    state["status"] = "RUNNING"

    class _NoLookupActions:
        async def locate_owned(self, *_args, **_kwargs):
            pytest.fail("Report recovery should not require opening a live tab first")

    asyncio.run(worker._recover_resume_waiting(state, hop, control, _NoLookupActions()))
    assert control["status"] == "applied", control
    assert state["active_role"] == "DEV"
    assert hop["state"] == "routed"
    assert hop["expected_report_path"] in state["hops"][-1]["handoff"]


def test_dashboard_api_restart_team_mode_validation(tmp_path):
    import http.client
    import threading
    from test_cdpa_core import write_config
    from playwright_auto.cdpa_config import load_cdpa_config
    from playwright_auto.cdpa_store import TaskStore
    from playwright_auto.cdpa_worker import CDPAWorker
    from playwright_auto.dashboard_api import create_server

    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    store = TaskStore(config)
    task = store.create_task("Test team", task_id="team-mode-test")
    worker = CDPAWorker(config, store=store)
    worker.hydrate_runtime()
    server = create_server(config, host="127.0.0.1", port=0, db=worker.runtime_db)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        version = worker.runtime_db.get_task_version(task["task_id"])
        host, port = server.server_address
        conn = http.client.HTTPConnection(host, port, timeout=5)
        conn.request(
            "POST",
            f"/api/tasks/{task['task_id']}/controls",
            headers={"Content-Type": "application/json", "Idempotency-Key": "k-bad"},
            body=json.dumps({
                "action": "restart_team",
                "confirmed": True,
                "expected_task_version": version,
                "restart_team_mode": "invalid_mode",
            }),
        )
        bad_resp = conn.getresponse()
        bad_body = json.loads(bad_resp.read())
        assert bad_resp.status == 400
        assert "restart_team_mode" in bad_body["error"]["message"]

        conn.request(
            "POST",
            f"/api/tasks/{task['task_id']}/controls",
            headers={"Content-Type": "application/json", "Idempotency-Key": "k-good"},
            body=json.dumps({
                "action": "restart_team",
                "confirmed": True,
                "expected_task_version": version,
                "restart_team_mode": "reuse_reports",
            }),
        )
        good_resp = conn.getresponse()
        good_body = json.loads(good_resp.read())
        assert good_resp.status == 202, good_body
        queued = worker.runtime_db.get_command(good_body["command_id"])
        assert queued["payload"]["restart_team_mode"] == "reuse_reports"
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_restart_role_blocked_during_clearing_cleanup_and_handles_non_plan_team(tmp_path):
    _, store, state, worker = setup_task(tmp_path, roles=("DEV", "REVIEW"))
    path = Path(state["manifest_path"])
    stopped = stop(store, state, worker, StopActions())
    # Simulate STOPPED while CLEARING
    stopped["cleanup"].update(state="CLEARING", phase="writer_stop_pending")
    stopped = store.save(path, stopped)
    clearing_elig = workflow_control_eligibility(stopped, "restart_role")
    assert clearing_elig["eligible"] is False
    assert "clearing" in clearing_elig["reason"].lower()

    # Once released, non-PLAN STOPPED team falls back cleanly to DEV with requires_confirmation=True.
    stopped["cleanup"].update(state="STOP_RELEASED", phase="writer_released")
    stopped = store.save(path, stopped)
    released_elig = workflow_control_eligibility(stopped, "restart_role")
    assert released_elig["eligible"] is True
    assert released_elig["role"] == "DEV"
    assert released_elig["requires_confirmation"] is True


def test_restart_role_seals_idle_binding_on_turn2_presend_and_solo_stopped(tmp_path):
    # Turn 2 pre_send with prior idle binding on PLAN must seal binding so next Send cannot WRITER_LEASE_BUSY.
    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV"))
    path = Path(state["manifest_path"])
    writers, _ = owned_binding(worker, state, "PLAN", provisional=False)
    lease = writers.acquire("PLAN")
    writers.finish_turn(lease["binding_id"], assistant_terminal=True, turn_committed=True)
    writers.release_writer(lease["binding_id"])
    state["roles"]["PLAN"]["turn"] = 1
    state["status"] = "RUNNING"
    state = store.save(path, state)

    req = store.request_control(path, "restart_role", role="PLAN", confirmed=True)
    asyncio.run(worker._apply_control(req, _FakeRestartActions(), path))
    assert writers.get_binding("PLAN")["binding_status"] == "sealed"

    # STOPPED Solo task reopens with valid active_hop_id.
    _, solo_store, solo_state, solo_worker = setup_task(
        tmp_path / "solo" if (tmp_path / "solo").exists() or (tmp_path / "solo").mkdir() is None else tmp_path / "solo",
        workflow_mode="solo",
        roles=("DEV",),
    )
    solo_path = Path(solo_state["manifest_path"])
    solo_stopped = stop(solo_store, solo_state, solo_worker, StopActions())
    solo_req = solo_store.request_control(solo_path, "restart_role", role="DEV", confirmed=True)
    asyncio.run(solo_worker._apply_control(solo_req, _FakeRestartActions(), solo_path))
    reopened_solo = solo_store.load(solo_path)
    assert reopened_solo["status"] == "RUNNING"
    assert reopened_solo["active_role"] == "DEV"
    assert reopened_solo["active_hop_id"] is not None


def test_close_binding_abandon_under_quarantine_persists_sealed_state(tmp_path):
    from playwright_auto.cdpa_conversations import ConversationLeaseError

    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV"), conversation_mode="persistent")
    endpoint_id = state["browser_endpoint_id"]
    cdp_url = store.endpoints.get(endpoint_id)["cdp_url"]
    writers = ConversationWriterLease(worker.runtime_db)
    writers.bind(
        binding_id="loser-plan",
        provider_id="chatgpt_web",
        endpoint_id=endpoint_id,
        endpoint_cdp_url=cdp_url,
        physical_browser_id="devtools:test",
        page_target_identity="page-loser",
        conversation_url="https://chatgpt.com/",
        verified_new_chat=True,
        task_id=state["task_id"],
        role_key="PLAN",
        temporary_chat=False,
    )
    lease = writers.acquire("loser-plan")
    attempt, _ = writers.record_send_intent(
        lease,
        idempotency_key="stuck-intent-1",
        text="prompt",
        baseline_last_user_message_id=None,
        baseline_user_turn_count=0,
    )
    canonical_url = "https://chatgpt.com/c/11111111-1111-4111-8111-111111111111"
    writers.bind(
        binding_id="winner-dev",
        provider_id="chatgpt_web",
        endpoint_id=endpoint_id,
        endpoint_cdp_url=cdp_url,
        physical_browser_id="devtools:test",
        page_target_identity="page-winner",
        conversation_url=canonical_url,
        verified_new_chat=True,
        task_id=state["task_id"],
        role_key="DEV",
        temporary_chat=False,
    )
    writers.acquire("winner-dev")
    with pytest.raises(ConversationLeaseError, match="WRITER_LEASE_QUARANTINED"):
        writers.rekey("loser-plan", canonical_url)

    sealed = writers.close_binding("loser-plan", abandon=True)
    assert sealed["binding_status"] == "sealed"
    # Reload fresh ConversationWriterLease from sqlite to confirm persistence.
    reloaded = ConversationWriterLease(worker.runtime_db).get_binding("loser-plan")
    assert reloaded["binding_status"] == "sealed"
    assert writers.db.get_command(attempt["attempt_id"])["status"] == "applied"


def test_restart_team_defers_command_when_run_lock_is_held(tmp_path):
    _, store, state, worker = setup_task(tmp_path)
    state["status"] = "RUNNING"
    store.save(state["manifest_path"], state)
    worker.hydrate_runtime()
    version = worker.runtime_db.get_task_version(state["task_id"])
    cmd = worker.runtime_db.enqueue_command(
        command_id="restart-locked",
        idempotency_key="restart-locked",
        kind="task_control",
        task_id=state["task_id"],
        expected_task_version=version,
        payload={"action": "restart_team", "confirmed": True, "restart_team_mode": "fresh"},
    )
    with store.task_run_lock(state["manifest_path"], blocking=False):
        res = worker.dispatch_command_once()
    assert res["command_id"] == cmd["command_id"]
    assert res["status"] == "queued"
    # Once lock releases, next dispatch succeeds cleanly.
    res2 = worker.dispatch_command_once()
    assert res2["status"] == "applied", res2
    assert store.load_task_id(res2["result"]["task_id"])["replaces_task_id"] == state["task_id"]


def test_uncommitted_presend_seal_and_temporary_sealed_disambiguation(tmp_path):
    _, store, state, worker = setup_task(tmp_path, roles=("PLAN",), conversation_mode="temporary")
    endpoint_id = state["browser_endpoint_id"]
    cdp_url = store.endpoints.get(endpoint_id)["cdp_url"]
    writers = ConversationWriterLease(worker.runtime_db)
    base_binding_id = worker._gate_c_task_binding_id(state, "PLAN")
    writers.bind(
        binding_id=base_binding_id,
        provider_id="chatgpt_web",
        endpoint_id=endpoint_id,
        endpoint_cdp_url=cdp_url,
        physical_browser_id="devtools:test",
        page_target_identity="old-temp-page",
        conversation_url="https://chatgpt.com/?temporary-chat=true",
        verified_new_chat=True,
        task_id=state["task_id"],
        role_key="PLAN",
        temporary_chat=True,
        temporary_document_id="doc-old",
    )
    writers.acquire(base_binding_id)

    role_record = state["roles"]["PLAN"]
    role_record.update(
        page_id="new-temp-page",
        page_url="https://chatgpt.com/?temporary-chat=true",
        temporary_document_id="doc-new",
        conversation_generation=1,
        conversation_binding_id=None,
    )
    hop = state["hops"][0]
    hop["generation_started_here"] = True
    hop["conversation_generation"] = 1
    hop["conversation_binding_id"] = None

    assert worker._close_uncommitted_preboundary_bindings(
        state, "PLAN", hop, current_page_id="new-temp-page",
    ) is True
    assert writers.get_binding(base_binding_id)["binding_status"] == "sealed"

    class _FakeSendClient:
        async def assert_ownership(self):
            return SimpleNamespace(messages=[])

    acquired = AcquiredRole(
        client=_FakeSendClient(),
        page_id="new-temp-page",
        url="https://chatgpt.com/?temporary-chat=true",
        created=False,
        new_chat=False,
    )
    _, _, attempt = asyncio.run(
        worker._gate_c_prepare_browser_send(state, hop, "PLAN", acquired, record_intent=True)
    )
    new_binding_id = role_record["conversation_binding_id"]
    assert new_binding_id and new_binding_id != base_binding_id
    assert writers.get_binding(new_binding_id)["page_target_identity"] == "new-temp-page"
    assert attempt["state"] == "intent_recorded"
