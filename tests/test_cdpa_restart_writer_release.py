"""Spawn-first Restart team preserves team continuity while serializing writer release."""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest

from playwright_auto.cdpa_commands import workflow_control_eligibility
from playwright_auto.cdpa_runtime_registry import CDPARuntimeRegistry
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker
from test_cdpa_stop_writer_cleanup import StopActions, owned_binding, stop
from test_cdpa_worker import setup_task


REASON = "Continue only after the exact Stop writer release"


def enqueue_restart(worker, state, key="restart-release", *, version="current", **payload):
    if version == "current":
        version = worker.runtime_db.get_task_version(state["task_id"])
    return worker.runtime_db.enqueue_command(
        command_id=key, idempotency_key=key, kind="task_control",
        task_id=state["task_id"], expected_task_version=version,
        payload={"action": "restart_team", "confirmed": True, "reason": REASON, **payload},
    )


def successors(store, state):
    return [item for item in store.discover() if item.get("replaces_task_id") == state["task_id"]]


def pending_stop(tmp_path):
    config, store, state, worker = setup_task(tmp_path)
    path = Path(state["manifest_path"])
    writers, _ = owned_binding(worker, state, "PLAN", provisional=True)
    lease = writers.acquire("PLAN")
    attempt, _ = writers.record_send_intent(
        lease, idempotency_key="accepted-before-stop", text="already accepted",
        baseline_last_user_message_id=None, baseline_user_turn_count=0,
    )
    writers.transition_attempt(attempt["attempt_id"], "accepted")
    evidence = copy.deepcopy(writers.db.get_command(attempt["attempt_id"]))
    actions = StopActions(missing=True)
    stopped = stop(store, state, worker, actions)
    worker.hydrate_runtime()
    assert stopped["status"] == "STOPPED"
    assert stopped["cleanup"]["state"] == "CLEARING"
    assert stopped["cleanup"]["phase"] == "writer_stop_pending"
    assert not successors(store, stopped)
    return config, store, stopped, worker, writers, actions, attempt["attempt_id"], evidence


@pytest.mark.parametrize("restart_team", [False, True])
def test_store_refuses_direct_replacement_while_writer_stop_pending(tmp_path, restart_team):
    _, store, state, _, writers, _, attempt_id, evidence = pending_stop(tmp_path)
    path = Path(state["manifest_path"])
    before = path.read_bytes()
    catalog_before = store.catalog_path.read_bytes()
    with pytest.raises(ValueError, match="cleanup|writer"):
        store.replace_task_and_rewire(
            state["task_id"], "Continue after release", reuse_team=False,
            rewire_children=True, incident_id="pending-stop-replacement",
            restart_team=restart_team,
        )
    assert path.read_bytes() == before
    assert store.catalog_path.read_bytes() == catalog_before
    assert not successors(store, state)
    assert writers.db.get_command(attempt_id) == evidence
    assert writers.get_binding("PLAN")["binding_status"] != "sealed"


@pytest.mark.parametrize("entrypoint", ["already_stopped", "blocked_with_active_writer"])
def test_restart_spawns_immediately_in_predecessor_stop_wait_until_writer_released(tmp_path, entrypoint):
    _, store, state, worker, writers, actions, attempt_id, evidence = pending_stop(tmp_path)
    if entrypoint == "blocked_with_active_writer":
        # Fresh BLOCKED task owning an active Gate C writer binding.
        blocked_dir = tmp_path / "blocked"
        blocked_dir.mkdir(parents=True, exist_ok=True)
        _, store, base_state, worker = setup_task(blocked_dir)
        writers, _ = owned_binding(worker, base_state, "PLAN", provisional=True)
        lease = writers.acquire("PLAN")
        attempt, _ = writers.record_send_intent(
            lease, idempotency_key="accepted-before-restart", text="already accepted",
            baseline_last_user_message_id=None, baseline_user_turn_count=0,
        )
        writers.transition_attempt(attempt["attempt_id"], "accepted")
        attempt_id = attempt["attempt_id"]
        evidence = copy.deepcopy(writers.db.get_command(attempt_id))
        base_state.update(status="BLOCKED", kanban_column="BLOCKED", block_code="test")
        state = store.save(base_state["manifest_path"], base_state)
        worker.hydrate_runtime()
        actions = StopActions(missing=True)

    original_hops = copy.deepcopy(state["hops"])
    command = enqueue_restart(worker, state)
    result = worker.dispatch_command_once()
    assert result["status"] == "applied", result
    assert result["result"]["waiting_for_predecessor_stop"] is True

    children = successors(store, state)
    assert len(children) == 1
    successor = children[0]
    assert result["result"]["task_id"] == successor["task_id"]
    assert successor["status"] == "WAITING"
    assert successor["waiting_code"] == "predecessor_stop"
    assert successor["replacement_incident_id"] == f"restart-team:{state['task_id']}"
    assert workflow_control_eligibility(successor, "resume")["eligible"] is False

    # Predecessor is STOPPED with writer cleanup still pending and unsealed Gate C lease.
    parent = store.load(state["manifest_path"])
    assert parent["status"] == "STOPPED"
    assert parent["cleanup"]["phase"] == "writer_stop_pending"
    assert parent["hops"] == original_hops
    assert writers.get_binding("PLAN")["binding_status"] != "sealed"

    # While predecessor page is still missing, advance keeps successor safely WAITING.
    held = asyncio.run(
        worker._release_predecessor_stop_wait(
            Path(successor["manifest_path"]), successor, actions, store.discover(),
        )
    )
    assert held["status"] == "WAITING"
    assert held["waiting_code"] == "predecessor_stop"

    # Once cleanup backoff is due and live browser reveals/stops old writer -> successor launches to INBOX.
    store.update(
        state["manifest_path"],
        lambda current: current["cleanup"].update(next_retry_at=None) or current,
        allow_stopped_cleanup=True,
    )
    actions.missing = False
    released_successor = asyncio.run(
        worker._release_predecessor_stop_wait(
            Path(successor["manifest_path"]), held, actions, store.discover(),
        )
    )
    assert released_successor["status"] == "INBOX"
    assert released_successor["waiting_code"] is None
    assert store.load(state["manifest_path"])["cleanup"]["state"] == "STOP_RELEASED"
    assert store.load(state["manifest_path"])["hops"] == original_hops
    assert writers.get_binding("PLAN")["binding_status"] == "sealed"
    assert writers.db.get_command(attempt_id) == evidence
    assert actions.closed_teams == 0

    # Replay with exact same key & duplicate retry key resolves to the single replacement.
    same = enqueue_restart(worker, state, command["command_id"], version=command["expected_task_version"])
    assert same["status"] == "applied"
    second = enqueue_restart(worker, state, "restart-retry-new-key", version=None)
    second_res = worker.dispatch_command_once()
    assert second_res["status"] == "applied"
    assert second_res["result"]["task_id"] == successor["task_id"]
    assert len(successors(store, state)) == 1


def test_spawn_first_restart_survives_reload_and_releases_predecessor(tmp_path):
    config, store, state, worker, writers, actions, attempt_id, evidence = pending_stop(tmp_path)
    command = enqueue_restart(worker, state)
    assert worker.dispatch_command_once()["status"] == "applied"
    successor = successors(store, state)[0]
    assert successor["status"] == "WAITING" and successor["waiting_code"] == "predecessor_stop"

    restarted_store = TaskStore(config)
    restarted = CDPAWorker(config, store=restarted_store)
    restarted.hydrate_runtime()
    registry = CDPARuntimeRegistry.hydrate(restarted_store.discover(), now=1000.0)
    assert state["task_id"] in registry.immutable_task_ids
    assert successor["task_id"] in registry.due_task_ids(1001.0)

    actions.missing = False
    released = asyncio.run(
        restarted._release_predecessor_stop_wait(
            Path(successor["manifest_path"]),
            restarted_store.load(successor["manifest_path"]),
            actions,
            restarted_store.discover(),
        )
    )
    assert released["status"] == "INBOX"
    assert restarted_store.load(state["manifest_path"])["cleanup"]["state"] == "STOP_RELEASED"
    assert writers.get_binding("PLAN")["binding_status"] == "sealed"
    assert writers.db.get_command(attempt_id) == evidence
    same = enqueue_restart(restarted, state, command["command_id"], version=command["expected_task_version"])
    assert same["status"] == "applied"


def test_stale_initial_restart_never_spawns_successor(tmp_path):
    _, store, state, worker, writers, _, attempt_id, evidence = pending_stop(tmp_path)
    before = Path(state["manifest_path"]).read_bytes()
    version = worker.runtime_db.get_task_version(state["task_id"])
    enqueue_restart(worker, state, version=version - 1)
    result = worker.dispatch_command_once()
    assert result["status"] == "failed"
    assert "stale task version" in result["error"]
    assert Path(state["manifest_path"]).read_bytes() == before
    assert not successors(store, state)
    assert writers.db.get_command(attempt_id) == evidence


def test_restarted_chrome_seals_dead_writer_and_launches_replacement(tmp_path):
    _, store, state, worker, writers, _, _, _ = pending_stop(tmp_path)
    endpoint_id = state["browser_endpoint_id"]
    endpoint = store.endpoints.get(endpoint_id)
    cdp_url = endpoint["cdp_url"]
    new_physical = "devtools:chrome-restarted-999"

    class _Browser:
        def is_connected(self):
            return True

    class _Context:
        pages = []
        browser = _Browser()

    class _Pool:
        contexts = {endpoint_id: _Context()}

        @staticmethod
        def _physical_identity(version, _cdp):
            return new_physical

        def snapshot(self, **_kwargs):
            return {"endpoints": [{
                "endpoint_id": endpoint_id, "health": "online", "physical_browser_id": new_physical,
            }]}

        async def version_probe(self, _address):
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/chrome-restarted-999"}

    worker._endpoint_pool = _Pool()
    command = enqueue_restart(worker, state, key="restart-dead-chrome")
    res = worker.dispatch_command_once()
    assert res["status"] == "applied", res
    successor = store.load_task_id(res["result"]["task_id"])
    assert successor["waiting_code"] == "predecessor_stop"

    released = asyncio.run(
        worker.advance(
            Path(successor["manifest_path"]),
            _Context(),
            scheduling_tasks=store.discover(),
        )
    )
    assert released["status"] == "INBOX"
    assert store.load(state["manifest_path"])["cleanup"]["state"] == "STOP_RELEASED"
    assert writers.get_binding("PLAN")["binding_status"] == "sealed"


def test_restart_team_modes_fresh_vs_reuse_reports(tmp_path):
    _, store, state, worker = setup_task(tmp_path, roles=("PLAN", "DEV", "REVIEW"))
    path = Path(state["manifest_path"])
    report_rel = ".plan/alpha/alpha-plan_turn1_test.md"
    report_file = tmp_path / report_rel
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text("# Plan output\n", encoding="utf-8")
    state["reports"] = [{
        "report_id": 1, "role": "PLAN", "physical_role": "alpha-plan",
        "turn": 1, "path": report_rel, "hop_id": 1,
    }]
    worker._append_hop(state, source_role="PLAN", target_role="DEV", handoff="Implement feature X per plan.")
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = "test"
    state = store.save(path, state)
    worker.hydrate_runtime()

    # Mode 1: fresh starts from start role (PLAN) and asks PLAN to inspect disk.
    cmd_m1 = enqueue_restart(worker, state, key="restart-mode-1", restart_team_mode="fresh")
    res_m1 = worker.dispatch_command_once()
    assert res_m1["status"] == "applied", res_m1
    m1_task = store.load_task_id(res_m1["result"]["task_id"])
    assert m1_task["start_role"] == "PLAN"
    assert m1_task["active_role"] == "PLAN"
    assert "mode=fresh" in m1_task["hops"][0]["handoff"]
    assert report_rel not in m1_task["hops"][0]["handoff"]
    assert m1_task["status"] == "INBOX"

    # Mode 2 on a second team at DEV reuses DEV role, arriving handoff, and prior report path.
    m2_dir = tmp_path / "m2"
    m2_dir.mkdir(parents=True, exist_ok=True)
    _, store2, state2, worker2 = setup_task(m2_dir, roles=("PLAN", "DEV", "REVIEW"))
    path2 = Path(state2["manifest_path"])
    report_rel2 = ".plan/beta/beta-plan_turn1_test.md"
    report_file2 = (tmp_path / "m2") / report_rel2
    report_file2.parent.mkdir(parents=True, exist_ok=True)
    report_file2.write_text("# Plan M2\n", encoding="utf-8")
    state2["reports"] = [{
        "report_id": 1, "role": "PLAN", "physical_role": "beta-plan",
        "turn": 1, "path": report_rel2, "hop_id": 1,
    }]
    worker2._append_hop(state2, source_role="PLAN", target_role="DEV", handoff="Build module Y cleanly.")
    state2["status"] = "BLOCKED"
    state2["kanban_column"] = "BLOCKED"
    state2["block_code"] = "test"
    state2 = store2.save(path2, state2)
    worker2.hydrate_runtime()

    cmd_m2 = enqueue_restart(worker2, state2, key="restart-mode-2", restart_team_mode="reuse_reports")
    res_m2 = worker2.dispatch_command_once()
    assert res_m2["status"] == "applied", res_m2
    m2_task = store2.load_task_id(res_m2["result"]["task_id"])
    assert m2_task["start_role"] == "DEV"
    assert m2_task["active_role"] == "DEV"
    assert "mode=reuse_reports" in m2_task["hops"][0]["handoff"]
    assert "Build module Y cleanly." in m2_task["hops"][0]["handoff"]
    assert report_rel2 in m2_task["hops"][0]["handoff"]


def test_restart_team_rearms_suppressed_temporary_stop_and_carries_retained_reports(tmp_path):
    _, store, state, worker = setup_task(tmp_path, conversation_mode="temporary")
    path = Path(state["manifest_path"])
    report_rel = ".plan/alpha/alpha-plan_turn1_test.md"
    report_file = tmp_path / report_rel
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text("# Retained report\n", encoding="utf-8")
    state["reports"] = [{
        "report_id": 1, "role": "PLAN", "physical_role": "alpha-plan",
        "turn": 1, "path": report_rel, "hop_id": 1,
    }]
    store.save(path, state)

    endpoint_id = state["browser_endpoint_id"]
    endpoint = store.endpoints.get(endpoint_id)
    cdp_url = endpoint["cdp_url"]
    physical = "devtools:temp-live"
    writers = owned_binding(worker, state, "PLAN", provisional=False)[0]
    writers.close_binding("PLAN")
    writers.bind(
        binding_id="TEMP-PLAN", provider_id="chatgpt_web", endpoint_id=endpoint_id,
        endpoint_cdp_url=cdp_url, physical_browser_id=physical,
        page_target_identity="closed-temp-target",
        conversation_url="https://chatgpt.com/?temporary-chat=true",
        verified_new_chat=True, task_id=state["task_id"], role_key="PLAN",
        temporary_chat=True, temporary_document_id="doc-temp-1",
    )
    writers.acquire("TEMP-PLAN")

    # First Stop runs without pool (simulates historical suppressed failure streak).
    stopped = stop(store, state, worker, StopActions(missing=True))
    stopped["cleanup"].update(retry_count=3, same_failure_count=3, retry_suppressed=True, next_retry_at=None)
    stopped = store.save(path, stopped)
    worker.hydrate_runtime()

    class _Session:
        async def send(self, method, params=None):
            return {"targetInfos": []}

        async def detach(self):
            return None

    class _Browser:
        def is_connected(self):
            return True

        async def new_browser_cdp_session(self):
            return _Session()

    class _Context:
        pages = []
        browser = _Browser()

    class _Pool:
        contexts = {endpoint_id: _Context()}

        @staticmethod
        def _physical_identity(version, _cdp):
            return physical

        def snapshot(self, **_kwargs):
            return {"endpoints": [{"endpoint_id": endpoint_id, "health": "online", "physical_browser_id": physical}]}

        async def version_probe(self, _address):
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/temp-live"}

    worker._endpoint_pool = _Pool()
    command = enqueue_restart(worker, stopped, key="restart-after-suppress")
    result = worker.dispatch_command_once()
    assert result["status"] == "applied"
    rearmed = store.load(path)
    assert rearmed["cleanup"]["retry_suppressed"] is False

    children = successors(store, state)
    assert len(children) == 1
    successor = children[0]
    assert report_rel in successor["hops"][0]["handoff"]
    assert successor["status"] == "WAITING" and successor["waiting_code"] == "predecessor_stop"

    saved_successor = asyncio.run(
        worker.advance(Path(successor["manifest_path"]), _Context(), scheduling_tasks=store.discover())
    )
    assert saved_successor["status"] == "INBOX"
    assert store.load(path)["cleanup"]["state"] == "STOP_RELEASED"


def test_phase4_crash_recovery_completes_target_stop_and_replacement(tmp_path, monkeypatch):
    from playwright_auto import cdpa_store as cdpa_store_module
    from playwright_auto.cdpa_store import TaskStore

    class _SimulatedCrash(BaseException):
        pass

    _, store, state, worker = setup_task(tmp_path)
    child = store.create_task("Child task", task_id="child-phase4", depends_on_task_ids=(state["task_id"],))
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = "test"
    store.save(state["manifest_path"], state)

    real_replace = cdpa_store_module.atomic_replace

    def crash_on_catalog(src, dst):
        if Path(dst).resolve() == store.catalog_path.resolve():
            raise _SimulatedCrash("simulated mid-install crash before catalog commit")
        return real_replace(src, dst)

    monkeypatch.setattr(cdpa_store_module, "atomic_replace", crash_on_catalog)
    with pytest.raises(_SimulatedCrash):
        store.replace_task_and_rewire(
            state["task_id"],
            "Restart after crash",
            reuse_team=False,
            rewire_children=True,
            incident_id="crash-target-write",
            restart_team=True,
            restart_mode="fresh",
            stop_target_for_restart=True,
            has_active_writer_for_restart=False,
            restart_stop_reason="Restart crash recovery",
            restart_command_id="cmd-crash-1",
        )
    monkeypatch.undo()
    assert store.phase4_journal_path.exists()
    # Recover from the durable Phase-4 journal on reload.
    recovered_store = TaskStore(store.config)
    bundle = recovered_store.recover_phase4_replacement()
    assert bundle is not None
    assert not recovered_store.phase4_journal_path.exists()
    replacement = bundle["replacement"]
    assert replacement["replaces_task_id"] == state["task_id"]
    parent_after = recovered_store.load(state["manifest_path"])
    assert parent_after["status"] == "STOPPED"
    assert parent_after["cleanup"]["state"] == "STOP_RELEASED"
    assert recovered_store.load(child["manifest_path"])["depends_on_task_ids"] == [replacement["task_id"]]


def test_restart_team_preserves_model_effort_and_reconcile_stopped_writer_proof(tmp_path):
    _, store, state, worker = setup_task(tmp_path, conversation_mode="persistent")
    path = Path(state["manifest_path"])
    state["model_preference"] = "latest"
    state["thinking_effort"] = "pro"
    state["options"]["retrospective_opt_out"] = True
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = "test"
    store.save(path, state)

    writers, _ = owned_binding(worker, state, "PLAN", provisional=False)
    lease = writers.acquire("PLAN")
    attempt, _ = writers.record_send_intent(
        lease, idempotency_key="accepted-before-restart-proof", text="already accepted",
        baseline_last_user_message_id=None, baseline_user_turn_count=0,
    )
    writers.transition_attempt(attempt["attempt_id"], "accepted")
    worker.hydrate_runtime()

    cmd = enqueue_restart(worker, state, key="restart-with-options", restart_team_mode="fresh")
    res = worker.dispatch_command_once()
    assert res["status"] == "applied", res
    replacement = store.load_task_id(res["result"]["task_id"])
    assert replacement["model_preference"] == "latest"
    assert replacement["thinking_effort"] == "pro"
    assert replacement["options"]["retrospective_opt_out"] is True
    assert replacement["waiting_code"] == "predecessor_stop"

    stopped = store.load(path)
    stop_control = next(c for c in stopped["controls"] if c["action"] == "stop")
    assert stop_control["confirmed"] is True
    assert stop_control["command_state"] == "APPLIED"
    assert stop_control["command"]["task_id"] == state["task_id"]
    assert stop_control["external_command_id"]


def test_registry_update_on_predecessor_wakes_predecessor_stop_replacement(tmp_path):
    _, store, state, worker = setup_task(tmp_path)
    path = Path(state["manifest_path"])
    writers, _ = owned_binding(worker, state, "PLAN", provisional=True)
    lease = writers.acquire("PLAN")
    attempt, _ = writers.record_send_intent(
        lease, idempotency_key="accepted-wake-test", text="already accepted",
        baseline_last_user_message_id=None, baseline_user_turn_count=0,
    )
    writers.transition_attempt(attempt["attempt_id"], "accepted")
    state.update(status="BLOCKED", kanban_column="BLOCKED", block_code="test")
    store.save(path, state)
    worker.hydrate_runtime()

    cmd = enqueue_restart(worker, state, key="restart-wake-test", restart_team_mode="fresh")
    res = worker.dispatch_command_once()
    assert res["status"] == "applied"
    succ = store.load_task_id(res["result"]["task_id"])

    # Mark predecessor retry_suppressed -> successor is unscheduled.
    store.update(
        path,
        lambda cur: cur["cleanup"].update(retry_suppressed=True, next_retry_at=None) or cur,
        allow_stopped_cleanup=True,
    )
    suppressed_pred = store.load(path)
    reg = CDPARuntimeRegistry.hydrate([suppressed_pred, store.load(succ["manifest_path"])], now=1000.0)
    assert succ["task_id"] not in reg.due_task_ids(1001.0)

    # Releasing predecessor cleanup and calling registry.update_task(pred) wakes successor immediately.
    store.update(
        path,
        lambda cur: cur["cleanup"].update(state="STOP_RELEASED", phase="writer_released", retry_suppressed=False) or cur,
        allow_stopped_cleanup=True,
    )
    released_pred = store.load(path)
    affected = reg.update_task(released_pred, now=1002.0)
    assert succ["task_id"] in affected
    assert succ["task_id"] in reg.due_task_ids(1003.0)


@pytest.mark.parametrize("attempt_state", ["intent_recorded", "submitted"])
def test_dead_restarted_browser_releases_unclicked_provisional_intent_not_submitted(
    tmp_path, monkeypatch, attempt_state
):
    from playwright_auto.cdpa_conversations import ConversationWriterLease
    from playwright_auto.durable import RequestLedger

    _, store, state, worker = setup_task(tmp_path, conversation_mode="persistent")
    path = Path(state["manifest_path"])
    endpoint_id = state["browser_endpoint_id"]
    cdp_url = store.endpoints.get(endpoint_id)["cdp_url"]
    old_physical = "devtools:old-dead-chrome"
    live_physical = "devtools:new-live-chrome"
    hop = state["hops"][0]
    RequestLedger(hop["ledger_path"]).begin(
        role=hop["physical_role"],
        prompt="prompt",
        request_id=hop["request_id"],
    )
    writers = ConversationWriterLease(worker.runtime_db)
    writers.bind(
        binding_id="dead-provisional-plan",
        provider_id="chatgpt_web",
        endpoint_id=endpoint_id,
        endpoint_cdp_url=cdp_url,
        physical_browser_id=old_physical,
        page_target_identity="dead-page-1",
        conversation_url="https://chatgpt.com/",
        verified_new_chat=True,
        task_id=state["task_id"],
        role_key="PLAN",
        temporary_chat=False,
    )
    lease = writers.acquire("dead-provisional-plan")
    attempt, _ = writers.record_send_intent(
        lease,
        idempotency_key=f"browser-send:{hop['request_id']}",
        text="prompt",
        baseline_last_user_message_id=None,
        baseline_user_turn_count=0,
    )
    if attempt_state != "intent_recorded":
        writers.transition_attempt(attempt["attempt_id"], attempt_state)

    class _Browser:
        def is_connected(self):
            return True

    class _Context:
        pages = []
        browser = _Browser()

    class _Pool:
        contexts = {endpoint_id: _Context()}

        @staticmethod
        def _physical_identity(version, _cdp):
            return "devtools:" + str(version["webSocketDebuggerUrl"]).rsplit("/", 1)[-1]

        def snapshot(self, **_kwargs):
            return {"endpoints": [{"endpoint_id": endpoint_id, "health": "online", "physical_browser_id": live_physical}]}

        async def version_probe(self, _address):
            return {"webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/browser/{live_physical.removeprefix('devtools:')}"}

    worker._endpoint_pool = _Pool()
    state["status"] = "BLOCKED"
    state["kanban_column"] = "BLOCKED"
    state["block_code"] = "test"
    store.save(path, state)
    worker.hydrate_runtime()

    cmd = enqueue_restart(worker, state, key=f"restart-dead-{attempt_state}", restart_team_mode="fresh")
    res = worker.dispatch_command_once()
    assert res["status"] == "applied", res
    assert res["result"]["waiting_for_predecessor_stop"] is True
    succ = store.load_task_id(res["result"]["task_id"])
    assert succ["status"] == "WAITING" and succ["waiting_code"] == "predecessor_stop"

    saved_succ = asyncio.run(
        worker.advance(Path(succ["manifest_path"]), _Context(), scheduling_tasks=store.discover())
    )
    reloaded = store.load(path)
    if attempt_state == "intent_recorded":
        assert reloaded["cleanup"]["state"] == "STOP_RELEASED", reloaded["cleanup"]
        assert writers.get_binding("dead-provisional-plan")["binding_status"] == "sealed"
        assert writers.db.get_command(attempt["attempt_id"])["payload"]["send_attempt"]["state"] == "reconciled_absent"
        assert saved_succ["status"] == "INBOX"
    else:
        assert reloaded["cleanup"]["state"] == "CLEARING", reloaded["cleanup"]
        assert reloaded["cleanup"]["phase"] == "writer_stop_pending"
        assert writers.get_binding("dead-provisional-plan")["binding_status"] != "sealed"
        assert saved_succ["status"] == "WAITING" and saved_succ["waiting_code"] == "predecessor_stop"


def test_clear_team_retries_replaced_suppressed_cleanup_and_wakes_successor(tmp_path, monkeypatch):
    import playwright_auto.cdpa_worker as cdpa_worker_mod
    from test_cdpa_stop_writer_cleanup import OwnedClearActions

    _, store, state, worker = setup_task(tmp_path, conversation_mode="persistent")
    path = Path(state["manifest_path"])
    writers, _ = owned_binding(worker, state, "PLAN", provisional=True)
    lease = writers.acquire("PLAN")
    attempt, _ = writers.record_send_intent(
        lease,
        idempotency_key="clear-retry-intent",
        text="prompt",
        baseline_last_user_message_id=None,
        baseline_user_turn_count=0,
    )
    state.update(status="BLOCKED", kanban_column="BLOCKED", block_code="test")
    store.save(path, state)
    worker.hydrate_runtime()

    cmd = enqueue_restart(worker, state, key="restart-clear-retry", restart_team_mode="fresh")
    res = worker.dispatch_command_once()
    assert res["status"] == "applied", res
    succ = store.load_task_id(res["result"]["task_id"])

    # Simulate suppressed failure streak after predecessor entered STOPPED/CLEARING.
    store.update(
        path,
        lambda cur: cur["cleanup"].update(retry_suppressed=True, next_retry_at=None, same_failure_count=3) or cur,
        allow_stopped_cleanup=True,
    )
    # Resolve the blocker so explicit clear_team retry can complete cleanup.
    writers.transition_attempt(attempt["attempt_id"], "reconciled_absent")
    version = worker.runtime_db.get_task_version(state["task_id"])
    clear_cmd = worker.runtime_db.enqueue_command(
        command_id="clear-suppressed-pred",
        idempotency_key="clear-suppressed-pred",
        kind="task_control",
        task_id=state["task_id"],
        expected_task_version=version,
        payload={"action": "clear_team", "confirmed": True, "reason": "Retry suppressed cleanup"},
    )
    dispatch_res = worker.dispatch_command_once()
    assert dispatch_res["command_id"] == clear_cmd["command_id"]
    assert dispatch_res["error"] is None, dispatch_res
    worker.hydrate_runtime()
    actions = OwnedClearActions(streaming=False)
    monkeypatch.setattr(cdpa_worker_mod, "CDPATabActions", lambda *_a, **_k: actions)
    cleared = asyncio.run(worker.advance(path, None, scheduling_tasks=store.discover()))
    assert cleared["cleanup"]["state"] in {"CLEARED", "STOP_RELEASED"}, cleared["cleanup"].get("last_error")
    worker.registry.update_task(cleared, now=2000.0)
    assert succ["task_id"] in worker.registry.due_task_ids(2005.0)
    saved_succ = asyncio.run(worker.advance(Path(succ["manifest_path"]), None, scheduling_tasks=store.discover()))
    assert saved_succ["status"] == "INBOX"
