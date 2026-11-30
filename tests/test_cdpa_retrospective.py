from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import playwright_auto.cdpa_worker as worker_module
from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_config import CDPAConfigError, load_cdpa_config
from playwright_auto.cdpa_retrospective import (
    DEFAULT_EVOLUTION_TEAM_BASE,
    build_retrospective_prompt,
    classify_retrospective_response,
    initial_retrospective_state,
    is_retrospective_eligible,
    maybe_schedule_periodic_self_evolution,
    pending_feedback_entries,
    record_retrospective_feedback,
    retrospective_in_progress,
)
from playwright_auto.cdpa_runtime_registry import CDPARuntimeRegistry
from playwright_auto.cdpa_store import TaskStore, effective_task_goal, utc_now
from playwright_auto.cdpa_team import cleanup_eligible
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.chatgpt import (
    MessageBaseline,
    MessageSnapshot,
    PageBinding,
    SendReceipt,
    prompt_digest,
)
from playwright_auto.durable import RequestLedger, RequestStatus

from test_cdpa_core import write_config


def _enable_retrospective_config(
    root: Path,
    *,
    retrospective_enabled: bool = True,
    evolution_enabled: bool = False,
    evolution_interval_minutes: float = 180.0,
    evolution_browser_endpoint_id: str | None = "9202",
) -> Path:
    cfg_path = write_config(root)
    payload = json.loads(cfg_path.read_text(encoding="utf-8"))
    payload["retrospective"] = {
        "enabled": retrospective_enabled,
        "feedback_report_path": ".plan/cdpa-improvement-feedback.md",
        "evolution_enabled": evolution_enabled,
        "evolution_interval_minutes": evolution_interval_minutes,
        "evolution_browser_endpoint_id": evolution_browser_endpoint_id,
    }
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return cfg_path


def _prepare_done_manifest(
    store: TaskStore,
    state: dict[str, object],
    config,
    *,
    plan_url: str = "https://chatgpt.com/c/11111111-1111-4111-8111-111111111111",
    with_retrospective: bool = True,
    plan_endpoint_id: str | None = None,
) -> dict[str, object]:
    manifest_path = Path(str(state["manifest_path"]))

    def seed_done(current: dict[str, object]) -> dict[str, object]:
        now = utc_now()
        current["status"] = "DONE"
        current["terminal_state"] = "DONE"
        current["kanban_column"] = "DONE_STOPPED"
        current["completed_at"] = now
        current["last_role_activity_at"] = now
        current["active_role"] = None
        current["active_hop_id"] = None
        current["active_action"] = "done"
        hop = current["hops"][0]
        hop["state"] = "routed"
        hop["route"] = "DONE"
        plan_updates: dict[str, object] = {
            "status": "idle",
            "page_id": "page-plan",
            "page_url": plan_url,
            "online": True,
        }
        if plan_endpoint_id is not None:
            plan_updates["browser_endpoint_id"] = plan_endpoint_id
        current["roles"]["PLAN"].update(plan_updates)
        if with_retrospective:
            current["retrospective"] = initial_retrospective_state(
                current,
                feedback_report_path=config.retrospective_feedback_path,
                now=now,
            )
        return current

    return store.update(manifest_path, seed_done)


def test_is_retrospective_eligible_filters_non_team_opt_out_and_unbound_plan():
    base_team = {
        "workflow_mode": "team",
        "options": {},
        "roles": {
            "PLAN": {"status": "idle", "page_id": "page-plan-1", "page_url": "https://chatgpt.com/c/111"},
        },
    }
    assert is_retrospective_eligible(base_team) is True

    assert is_retrospective_eligible({**base_team, "workflow_mode": "solo"}) is False
    assert is_retrospective_eligible({**base_team, "options": {"retrospective_opt_out": True}}) is False
    assert (
        is_retrospective_eligible(
            {**base_team, "task_mode": "independent", "independent": {"agent_key": "monitor"}}
        )
        is False
    )
    assert (
        is_retrospective_eligible(
            {
                **base_team,
                "roles": {"PLAN": {"status": "unallocated", "page_id": "page-plan-1"}},
            }
        )
        is False
    )
    assert (
        is_retrospective_eligible(
            {
                **base_team,
                "roles": {"PLAN": {"status": "idle", "page_id": None, "page_url": None}},
            }
        )
        is False
    )


def test_classify_and_record_retrospective_feedback_deduplicates_central_report(tmp_path: Path):
    plans_root = tmp_path / ".plan"
    central = plans_root / "cdpa-improvement-feedback.md"
    state = {
        "task_id": "task-retro-1",
        "team": "alpha-team",
        "repository": str(tmp_path),
    }

    outcome_none, _ = classify_retrospective_response("`Status: NO_ISSUES`\nEverything worked cleanly.")
    assert outcome_none == "NO_ISSUES"

    no_issue_report, saved_none = record_retrospective_feedback(
        state,
        response_text="Status: NO_ISSUES",
        plans_root=plans_root,
        central_report_path=central,
        now="2026-11-29T09:00:00+00:00",
    )
    assert saved_none == "NO_ISSUES"
    assert no_issue_report.is_file()
    assert not central.exists()

    issue_state = {**state, "task_id": "task-retro-2"}
    issue_body = (
        "Status: ISSUES_FOUND\n"
        "- **Component:** `CDPA`\n"
        "- **Problem & Evidence:** Picker timed out when window was minimized.\n"
        "- **Suggested Improvement:** Use force=True click with bounded timeout.\n"
    )
    report_path, outcome_issues = record_retrospective_feedback(
        issue_state,
        response_text=issue_body,
        plans_root=plans_root,
        central_report_path=central,
        now="2026-11-29T09:05:00+00:00",
    )
    assert outcome_issues == "ISSUES_FOUND"
    assert report_path.is_file()
    assert central.is_file()

    # Recording the same task_id twice must not duplicate its centralized entry.
    record_retrospective_feedback(
        issue_state,
        response_text=issue_body,
        plans_root=plans_root,
        central_report_path=central,
        now="2026-11-29T09:06:00+00:00",
    )
    entries = pending_feedback_entries(central)
    assert len(entries) == 1
    assert entries[0]["team"] == "alpha-team"
    assert entries[0]["task_id"] == "task-retro-2"
    assert "Feedback-Status:" in central.read_text(encoding="utf-8")


def _write_expected_plan_report(tmp_path: Path, worker: CDPAWorker, state: dict[str, object]) -> str:
    hop = state["hops"][0]
    rel = str(hop.get("expected_report_path") or worker._expected_workflow_report(state, hop))
    hop["expected_report_path"] = rel
    report_file = tmp_path / rel
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text("# Plan report\n\nAll acceptance checks passed.\n", encoding="utf-8")
    hop["response"] = json.dumps({"route": "DONE", "handoff": rel})
    hop["response_record"] = {
        "role": "assistant",
        "message_id": "msg-done",
        "turn_id": "turn-done",
        "text": hop["response"],
        "image_count": 0,
    }
    return rel


def test_done_initializes_retrospective_and_blocks_premature_cleanup_and_sets_registry_due(tmp_path: Path):
    config = load_cdpa_config(
        _enable_retrospective_config(tmp_path, retrospective_enabled=True),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    state = store.create_task("Test DONE retrospective", requested_team="team-retro", task_id="task-done-retro")
    state["roles"]["PLAN"]["status"] = "idle"
    state["roles"]["PLAN"]["page_id"] = "page-plan"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/c/11111111-1111-4111-8111-111111111111"

    worker = CDPAWorker(config, store=store)
    _write_expected_plan_report(tmp_path, worker, state)
    worker._responded(state, state["hops"][0])

    assert state["status"] == "DONE"
    assert retrospective_in_progress(state) is True
    assert state["retrospective"]["status"] == "pending"
    assert cleanup_eligible(state, idle_seconds=0.0, queued_team_work=False) is False

    manifest_path = Path(state["manifest_path"])
    saved = store.update(manifest_path, lambda _cur: state)
    registry = CDPARuntimeRegistry.hydrate([saved], now=1000.0, cleanup_idle_seconds=0.0)
    assert saved["task_id"] in registry.due_task_ids(1002.0)

    saved["retrospective"]["status"] = "completed"
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    saved["completed_at"] = old_ts
    saved["last_role_activity_at"] = old_ts
    assert retrospective_in_progress(saved) is False
    assert cleanup_eligible(saved, idle_seconds=1.0, queued_team_work=False) is True


def test_done_without_retrospective_enabled_does_not_initialize_retrospective(tmp_path: Path):
    config = load_cdpa_config(
        _enable_retrospective_config(tmp_path, retrospective_enabled=False),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    state = store.create_task("No retrospective when disabled", requested_team="team-off", task_id="task-off")
    state["roles"]["PLAN"]["status"] = "idle"
    state["roles"]["PLAN"]["page_id"] = "page-plan"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/c/22222222-2222-4222-8222-222222222222"
    worker = CDPAWorker(config, store=store)
    _write_expected_plan_report(tmp_path, worker, state)
    worker._responded(state, state["hops"][0])
    assert state["status"] == "DONE"
    assert "retrospective" not in state


def test_worker_retrospective_send_wait_stable_and_central_feedback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = load_cdpa_config(
        _enable_retrospective_config(tmp_path, retrospective_enabled=True),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    state = store.create_task("Retro end to end", requested_team="team-e2e", task_id="task-e2e")
    plan_url = "https://chatgpt.com/c/33333333-3333-4333-8333-333333333333"
    manifest_path = Path(state["manifest_path"])
    saved = _prepare_done_manifest(store, state, config, plan_url=plan_url)
    worker = CDPAWorker(config, store=store)

    send_calls: list[dict[str, object]] = []
    snapshot_state = {
        "stop_visible": False,
        "manual_input_pending": False,
        "composer_text": "",
        "attachment_markers": (),
        "messages": (
            MessageSnapshot(
                role="user",
                message_id="u-prev",
                turn_id="t-prev",
                text="initial goal",
                actions=(),
            ),
            MessageSnapshot(
                role="assistant",
                message_id="a-prev",
                turn_id="t-prev",
                text="DONE",
                actions=(),
            ),
        ),
    }

    class FakeClient:
        model_effort_gate_required = True
        target_model = "5.6"
        target_effort = "xhigh"
        temporary_chat = False

        async def assert_ownership(self):
            return SimpleNamespace(
                stop_visible=snapshot_state["stop_visible"],
                manual_input_pending=snapshot_state["manual_input_pending"],
                composer_text=snapshot_state["composer_text"],
                attachment_markers=snapshot_state["attachment_markers"],
                messages=snapshot_state["messages"],
                url=plan_url,
            )

    class FakeActions:
        async def locate_owned(self, _state, role):
            assert role == "PLAN"
            return AcquiredRole(
                client=FakeClient(),
                page_id="page-plan",
                url=plan_url,
                created=False,
                new_chat=False,
            )

    prompt_text = build_retrospective_prompt(saved)
    expected_receipt = SendReceipt(
        prompt=prompt_text,
        prompt_sha256=prompt_digest(prompt_text),
        binding=PageBinding(page_id="page-plan", role="PLAN"),
        baseline=MessageBaseline(
            message_ids=frozenset({"u-prev", "a-prev"}),
            turn_ids=frozenset({"t-prev"}),
            assistant_turn_ids=frozenset({"t-prev"}),
            user_message_ids=frozenset({"u-prev"}),
            logical_turn_ids=frozenset({"t-prev"}),
        ),
        attempts=1,
        accepted_via="user_message_identity",
        session_id_before=None,
        user_message_id="u-retro",
        user_turn_id="t-retro",
        conversation_id="33333333-3333-4333-8333-333333333333",
    ).to_dict()

    class FakeBlock:
        def __init__(self, prompt: str, **kwargs):
            send_calls.append({"prompt": prompt, "kwargs": kwargs})
            assert kwargs["wait_for_response"] is False
            assert kwargs["max_attempts"] == 1
            assert kwargs["preserve_manual_input"] is True
            ledger = RequestLedger(kwargs["ledger_path"])
            ledger.begin(
                role="PLAN",
                prompt=prompt,
                source_context=kwargs["source_context"],
                request_id=kwargs["request_id"],
                render_request_marker=False,
            )
            ledger.update(kwargs["request_id"], status=RequestStatus.SENDING)
            ledger.update(
                kwargs["request_id"],
                status=RequestStatus.SENT,
                receipt=expected_receipt,
            )

        async def run(self, _ctx):
            return {"receipt": expected_receipt, "response": None}

    monkeypatch.setattr(worker_module, "DurableSendBlock", FakeBlock)
    monkeypatch.setattr(worker_module, "RETROSPECTIVE_CANDIDATE_STABLE_SECONDS", 0.0)

    # 1. Pending -> sends retrospective prompt once and transitions to waiting.
    after_send = asyncio.run(
        worker._advance_post_done_retrospective(
            saved, manifest_path, FakeActions(), queued_team_work=False
        )
    )
    assert len(send_calls) == 1
    assert after_send["retrospective"]["status"] == "waiting"

    # 2. While stop_visible is True -> remains waiting without resending.
    snapshot_state["stop_visible"] = True
    still_waiting = asyncio.run(
        worker._advance_post_done_retrospective(
            after_send, manifest_path, FakeActions(), queued_team_work=False
        )
    )
    assert len(send_calls) == 1
    assert still_waiting["retrospective"]["status"] == "waiting"

    # 3. Assistant reply appears & stabilizes -> records per-task + centralized feedback and completes.
    feedback_reply = (
        "Status: ISSUES_FOUND\n"
        "- **Component:** `CDPA`\n"
        "- **Problem & Evidence:** Report polling interval slightly tight.\n"
        "- **Suggested Improvement:** Keep grace window generous.\n"
    )
    snapshot_state["stop_visible"] = False
    snapshot_state["messages"] = snapshot_state["messages"] + (
        MessageSnapshot(
            role="user",
            message_id="u-retro",
            turn_id="t-retro",
            text=prompt_text,
            actions=(),
        ),
        MessageSnapshot(
            role="assistant",
            message_id="a-retro",
            turn_id="t-retro",
            text=feedback_reply,
            actions=(),
        ),
    )

    candidate_seen = asyncio.run(
        worker._advance_post_done_retrospective(
            still_waiting, manifest_path, FakeActions(), queued_team_work=False
        )
    )
    assert candidate_seen["retrospective"]["status"] == "waiting"
    assert candidate_seen["retrospective"]["candidate_fingerprint"]

    completed = asyncio.run(
        worker._advance_post_done_retrospective(
            candidate_seen, manifest_path, FakeActions(), queued_team_work=False
        )
    )
    assert len(send_calls) == 1
    assert completed["status"] == "DONE"
    assert completed["retrospective"]["status"] == "completed"
    assert completed["retrospective"]["outcome"] == "ISSUES_FOUND"
    report_path = Path(completed["retrospective"]["report_path"])
    assert report_path.is_file()
    entries = pending_feedback_entries(config.retrospective_feedback_path)
    assert len(entries) == 1
    assert entries[0]["task_id"] == "task-e2e"
    ledger_record = RequestLedger(completed["retrospective"]["ledger_path"]).get(
        completed["retrospective"]["request_id"]
    )
    assert ledger_record is not None
    assert ledger_record.status == RequestStatus.COMPLETED


def test_worker_retrospective_skips_when_queued_team_work_or_tab_missing(tmp_path: Path):
    config = load_cdpa_config(
        _enable_retrospective_config(tmp_path, retrospective_enabled=True),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    state = store.create_task("Skip retro", requested_team="team-skip", task_id="task-skip", temporary=True)
    saved = _prepare_done_manifest(
        store,
        state,
        config,
        plan_url="https://chatgpt.com/?temporary-chat=true",
    )
    manifest_path = Path(saved["manifest_path"])
    worker = CDPAWorker(config, store=store)

    class MissingActions:
        async def locate_owned(self, _state, _role):
            return None

    skipped_missing = asyncio.run(
        worker._advance_post_done_retrospective(
            saved, manifest_path, MissingActions(), queued_team_work=False
        )
    )
    assert skipped_missing["retrospective"]["status"] == "skipped"
    assert "unavailable" in skipped_missing["retrospective"]["error"]

    # Queued team work also skips cleanly without touching tabs.
    state2 = store.create_task("Skip retro queued", requested_team="team-skip-2", task_id="task-skip-2", temporary=True)
    saved2 = _prepare_done_manifest(
        store,
        state2,
        config,
        plan_url="https://chatgpt.com/?temporary-chat=true",
    )
    manifest_path2 = Path(saved2["manifest_path"])
    skipped_queued = asyncio.run(
        worker._advance_post_done_retrospective(
            saved2, manifest_path2, MissingActions(), queued_team_work=True
        )
    )
    assert skipped_queued["retrospective"]["status"] == "skipped"
    assert "queued same-team work" in skipped_queued["retrospective"]["error"]


def test_periodic_self_evolution_scheduler_interval_and_active_guard(tmp_path: Path):
    config = load_cdpa_config(
        _enable_retrospective_config(
            tmp_path,
            retrospective_enabled=True,
            evolution_enabled=True,
            evolution_interval_minutes=180.0,
            evolution_browser_endpoint_id="9202",
        ),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    store.endpoints.add("http://127.0.0.1:9202", endpoint_id="9202")

    # No PENDING feedback -> does not schedule anything.
    now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    assert (
        maybe_schedule_periodic_self_evolution(
            config=config, store=store, existing_tasks=[], now=now
        )
        is None
    )

    record_retrospective_feedback(
        {"task_id": "t-obs-1", "team": "obs-team", "repository": str(tmp_path)},
        response_text="Status: ISSUES_FOUND\n- **Component:** `CDPA`\n- **Problem & Evidence:** Latency\n",
        plans_root=config.plans_root,
        central_report_path=config.retrospective_feedback_path,
        now=now.isoformat(),
    )

    created = maybe_schedule_periodic_self_evolution(
        config=config, store=store, existing_tasks=[], now=now
    )
    assert created is not None
    assert created["team_base"] == DEFAULT_EVOLUTION_TEAM_BASE
    assert tuple(created["roles"].keys()) == ("PLAN", "DEV", "REVIEW", "TEST")
    assert created["closing_role"] == "PLAN"
    assert created["options"]["retrospective_opt_out"] is True
    assert created["browser_endpoint_id"] == "9202"
    assert "t-obs-1" in effective_task_goal(created)

    # Active non-terminal evolution task prevents creating another one even after interval.
    assert (
        maybe_schedule_periodic_self_evolution(
            config=config,
            store=store,
            existing_tasks=[created],
            now=now + timedelta(hours=5),
        )
        is None
    )

    # Mark first evolution task DONE -> still blocked before 180 minutes elapse.
    done_evo = {**created, "status": "DONE"}
    assert (
        maybe_schedule_periodic_self_evolution(
            config=config,
            store=store,
            existing_tasks=[done_evo],
            now=now + timedelta(minutes=60),
        )
        is None
    )

    # After interval elapses while PENDING entry still exists -> schedules next evolution cycle.
    created_next = maybe_schedule_periodic_self_evolution(
        config=config,
        store=store,
        existing_tasks=[done_evo],
        now=now + timedelta(minutes=181),
    )
    assert created_next is not None
    assert created_next["task_id"] != created["task_id"]


@pytest.mark.parametrize(
    ("team_base", "status", "should_block"),
    [
        ("cdpa-self-evolution-followup-p04", "RUNNING", True),
        ("cdpa-self-evolution-followup-p04", "DONE", False),
        ("cdpa-self-evolutionary", "RUNNING", False),
    ],
)
def test_periodic_self_evolution_scheduler_recognizes_exact_team_family_boundary(
    tmp_path: Path,
    team_base: str,
    status: str,
    should_block: bool,
):
    config = load_cdpa_config(
        _enable_retrospective_config(
            tmp_path,
            retrospective_enabled=True,
            evolution_enabled=True,
            evolution_interval_minutes=180.0,
            evolution_browser_endpoint_id="9202",
        ),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    store.endpoints.add("http://127.0.0.1:9202", endpoint_id="9202")
    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    record_retrospective_feedback(
        {"task_id": "t-family-guard", "team": "obs-team", "repository": str(tmp_path)},
        response_text="Status: ISSUES_FOUND\n- **Component:** `CDPA`\n- **Problem & Evidence:** family guard\n",
        plans_root=config.plans_root,
        central_report_path=config.retrospective_feedback_path,
        now=now.isoformat(),
    )

    created = maybe_schedule_periodic_self_evolution(
        config=config,
        store=store,
        existing_tasks=[{"team_base": team_base, "status": status}],
        now=now,
    )

    assert (created is None) is should_block


def test_prepare_execution_endpoint_never_blocks_terminal_task_on_endpoint_mismatch(tmp_path: Path):
    config = load_cdpa_config(
        _enable_retrospective_config(tmp_path, retrospective_enabled=True),
        repository_root=tmp_path,
    )
    store = TaskStore(config)
    store.endpoints.add("http://127.0.0.1:9202", endpoint_id="9202")
    store.endpoints.add("http://127.0.0.1:9212", endpoint_id="9212")
    state = store.create_task("Terminal guard", requested_team="team-term", task_id="task-term")
    saved = _prepare_done_manifest(
        store,
        state,
        config,
        plan_url="https://chatgpt.com/c/44444444-4444-4444-8444-444444444444",
        plan_endpoint_id="9202",
    )
    manifest_path = Path(str(saved["manifest_path"]))
    worker = CDPAWorker(config, store=store)

    class UnusedBrowserContext:
        pages: list[object] = []

    result = asyncio.run(
        worker.advance(
            manifest_path,
            UnusedBrowserContext(),
            endpoint_id="9212",
            scheduling_tasks=[saved],
        )
    )
    assert result["status"] == "DONE"


def test_pi_review_fixes_fail_closed_endpoint_finite_interval_and_structured_dedup(tmp_path: Path):
    # 1. Non-finite evolution_interval_minutes is rejected at config load.
    bad_root = tmp_path / "bad_interval"
    bad_root.mkdir(parents=True, exist_ok=True)
    bad_cfg = _enable_retrospective_config(
        bad_root,
        retrospective_enabled=True,
        evolution_enabled=True,
        evolution_interval_minutes=180.0,
    )
    bad_text = bad_cfg.read_text(encoding="utf-8").replace("180.0", '"nan"')
    bad_cfg.write_text(bad_text, encoding="utf-8")
    with pytest.raises(CDPAConfigError, match="must be finite"):
        load_cdpa_config(bad_cfg, repository_root=bad_root)
    bad_cfg.write_text(bad_text.replace('"nan"', '"inf"'), encoding="utf-8")
    with pytest.raises(CDPAConfigError, match="must be finite"):
        load_cdpa_config(bad_cfg, repository_root=bad_root)

    # 2. Missing/draining configured evolution_browser_endpoint_id fails closed instead of creating unpinned task.
    cfg_path = _enable_retrospective_config(
        tmp_path,
        retrospective_enabled=True,
        evolution_enabled=True,
        evolution_interval_minutes=180.0,
        evolution_browser_endpoint_id="9202",
    )
    config = load_cdpa_config(cfg_path, repository_root=tmp_path)
    store = TaskStore(config)
    now = datetime(2026, 11, 29, 11, 0, 0, tzinfo=timezone.utc)
    record_retrospective_feedback(
        {"task_id": "t-obs-first", "team": "obs-team", "repository": str(tmp_path)},
        response_text="Status: ISSUES_FOUND\n- References (`t-obs-second`) in prose.\n",
        plans_root=config.plans_root,
        central_report_path=config.retrospective_feedback_path,
        now=now.isoformat(),
    )
    # 3. Structured header dedup still allows recording t-obs-second despite prose mentioning (`t-obs-second`).
    record_retrospective_feedback(
        {"task_id": "t-obs-second", "team": "obs-team", "repository": str(tmp_path)},
        response_text="Status: ISSUES_FOUND\n- Second concrete issue.\n",
        plans_root=config.plans_root,
        central_report_path=config.retrospective_feedback_path,
        now=now.isoformat(),
    )
    entries = pending_feedback_entries(config.retrospective_feedback_path)
    assert [entry["task_id"] for entry in entries] == ["t-obs-first", "t-obs-second"]

    # No registered endpoint '9202' -> fails closed (returns None, creates nothing).
    assert (
        maybe_schedule_periodic_self_evolution(
            config=config, store=store, existing_tasks=[], now=now
        )
        is None
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_pending_feedback_entries_keeps_inline_terminal_status_in_its_section(
    tmp_path: Path, newline: str
):
    central = tmp_path / "feedback.md"
    central.write_text(
        newline.join(
            [
                "## [2026-11-29T17:00:00+00:00] Team: `done-team` (`done-id`)",
                "- **Repository:** `repo`",
                "- **Per-task report:** `done.md`",
                "- **Feedback-Status:** `APPLIED` — already fixed",
                "",
                "old body",
                "",
                "---",
                "",
                "## [2026-11-29T18:00:00+00:00] Team: `pending-team` (`pending-id`)",
                "- **Repository:** `repo`",
                "- **Per-task report:** `pending.md`",
                "- **Feedback-Status:** `PENDING`",
                "",
                "new body",
                "",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
        newline="",
    )

    entries = pending_feedback_entries(central)

    assert [(entry["team"], entry["task_id"]) for entry in entries] == [
        ("pending-team", "pending-id")
    ]


def test_record_retrospective_feedback_deduplicates_inline_terminal_status(
    tmp_path: Path,
):
    plans_root = tmp_path / ".plan"
    central = plans_root / "cdpa-improvement-feedback.md"
    central.parent.mkdir(parents=True, exist_ok=True)
    central.write_text(
        "## [2026-11-29T17:00:00+00:00] Team: `alpha-team` (`task-retro-terminal`)\n"
        "- **Repository:** `repo`\n"
        "- **Per-task report:** `old.md`\n"
        "- **Feedback-Status:** `APPLIED` — already fixed\n\n"
        "Status: ISSUES_FOUND\n\n---\n\n",
        encoding="utf-8",
    )
    state = {
        "task_id": "task-retro-terminal",
        "team": "alpha-team",
        "repository": str(tmp_path),
    }

    record_retrospective_feedback(
        state,
        response_text="Status: ISSUES_FOUND\n- **Component:** `CDPA`\n",
        plans_root=plans_root,
        central_report_path=central,
        now="2026-11-29T19:00:00+00:00",
    )

    text = central.read_text(encoding="utf-8")
    assert text.count("(`task-retro-terminal`)") == 1
