from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from playwright_auto.cdpa_projection import (
    build_dashboard_actions,
    build_task_projection,
    build_waiting_order,
)
from playwright_auto.cdpa_team import exact_team_ready_waiters
from playwright_auto.dashboard_api import APIError, DashboardAPI


def raw_task(tmp_path: Path) -> dict:
    report = tmp_path / ".plan" / "alpha" / "alpha-plan_turn1_task-a.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("report", encoding="utf-8")
    return {
        "task_id": "task-a",
        "team": "alpha",
        "status": "RUNNING",
        "kanban_column": "WORKING",
        "active_role": "DEV",
        "active_hop_id": 2,
        "active_action": "waiting",
        "updated_at": "2026-07-25T00:00:00+00:00",
        "created_at": "2026-07-24T00:00:00+00:00",
        "task_text": "Build the runtime\nsecret details",
        "manifest_path": str(tmp_path / ".plan" / "alpha" / "task-a.json"),
        "repository": str(tmp_path),
        "roles": {
            "DEV": {
                "physical_role": "alpha-dev",
                "status": "active",
                "turn": 2,
                "page_id": "page-1",
                "page_url": "https://chatgpt.com/c/abc?token=secret",
                "online": True,
            }
        },
        "hops": [
            {
                "hop_id": 1,
                "state": "routed",
                "target_role": "PLAN",
                "source_role": None,
                "route": "REVIEW",
                "turn": 1,
                "prompt": "PLAN input at /home/ayumi/private/repository",
                "handoff": ".plan/alpha/alpha-plan_turn1_task-a.md",
                "report_path": "/home/ayumi/private/.plan/alpha/report.md",
            },
            {
                "hop_id": 2,
                "state": "waiting",
                "target_role": "DEV",
                "source_role": "PLAN",
                "turn": 2,
                "prompt": "DEV input with token=secret-value",
                "handoff": ".plan/alpha/alpha-dev_turn2_task-a.md",
            },
        ],
        "dependency_events": [
            {
                "at": "2026-07-25T00:02:00+00:00",
                "kind": "dependency_wait",
                "reason": "Waiting for task parent-a at /home/ayumi/private/manifest.json",
            }
        ],
        "queue_events": [
            {
                "at": "2026-07-25T00:03:00+00:00",
                "kind": "queue_admitted",
                "message": "Task admitted to team queue",
            }
        ],
        "errors": [
            {
                "at": "2026-07-25T00:04:00+00:00",
                "code": "role_offline",
                "error": "Role offline at /home/ayumi/private/report.md",
            }
        ],
        "route_timeline": [
            {
                "at": "2026-07-25T00:00:00+00:00",
                "kind": "route",
                "source_role": "PLAN",
                "route": "REVIEW",
                "hop_id": 1,
                "report_path": "/home/ayumi/private/.plan/alpha/report.md",
            },
            {
                "at": "2026-07-25T00:01:00+00:00",
                "kind": "route_repair",
                "source_role": "REVIEW",
                "route": "PLAN",
                "hop_id": 2,
                "report_path": "/home/ayumi/private/.plan/alpha/repair.md",
            },
            {
                "at": "2026-07-25T00:01:30+00:00",
                "kind": "route",
                "source_role": "AUDIT",
                "route": "PLAN",
                "hop_id": 3,
                "report_path": "/home/ayumi/private/.plan/alpha/audit.md",
            },
            *[
                {"at": f"2026-07-25T00:{i:02d}:30+00:00", "status": "RUNNING", "message": f"event {i}"}
                for i in range(2, 60)
            ],
        ],
        "reports": [
            {
                "report_id": "r1",
                "path": str(report),
                "sha256": "00" * 32,
                "size": 6,
                "physical_role": "alpha-plan",
                "turn": 1,
            }
        ],
        "attachments": [{"path": "/private/secret.txt", "name": "secret.txt"}],
        "request_ledger": {"secret": "must-not-leak"},
        "cleanup": {"state": "ACTIVE", "workspace": "/home/ayumi/private/repository"},
        "controls": [
            {
                "action": "restart_role",
                "reason": "Recover role at /home/ayumi/private/report.md",
                "command": {
                    "role": "DEV",
                    "repository": "/home/ayumi/private/repository",
                    "manifest_path": "/home/ayumi/private/manifest.json",
                },
            }
        ],
        "options": {"report_mode": "file"},
        "depends_on_task_ids": [],
    }




def test_route_summary_is_visible_in_role_and_timeline_without_changing_route(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["hops"][0]["route_summary"] = "Đã kiểm thử, chờ người dùng phê duyệt."
    raw["route_timeline"][0]["summary"] = raw["hops"][0]["route_summary"]
    raw["route_timeline"][0]["at"] = "2099-01-01T00:00:00+00:00"
    projection = build_task_projection(raw, tasks=[raw])
    assert projection.detail["role_inputs"]["PLAN"]["summary"] == raw["hops"][0]["route_summary"]
    assert any(raw["hops"][0]["route_summary"] in item["message"] for item in projection.detail["timeline"])


def test_projection_splits_public_and_private_data(tmp_path: Path):
    projection = build_task_projection(raw_task(tmp_path), tasks=[raw_task(tmp_path)])

    public = json.dumps({"summary": projection.summary, "detail": projection.detail})
    assert "manifest_path" not in public
    assert str(tmp_path) not in public
    assert "request_ledger" not in public
    assert "must-not-leak" not in public
    assert "/private/secret.txt" not in public
    assert projection.private["manifest_path"].endswith("task-a.json")
    assert projection.private["reports"]["r1"]["path"].endswith("alpha-plan_turn1_task-a.md")
    assert projection.detail["reports"][0]["url"] == "/api/reports/task-a/r1"
    assert len(projection.detail["timeline"]) == 50
    assert projection.detail["task_text"] == "Build the runtime\nsecret details"
    assert projection.detail["active_input"]["logical_role"] == "DEV"
    assert projection.detail["active_input"]["hop_id"] == 2
    assert projection.detail["role_inputs"]["PLAN"]["handoff"].endswith("alpha-plan_turn1_task-a.md")
    assert projection.detail["roles"][0]["chat_url"] == "https://chatgpt.com/c/abc"
    assert "token=secret" not in projection.detail["roles"][0]["chat_url"]
    eligibility = projection.detail["control_eligibility"]
    assert eligibility["pause"]["eligible"] is True
    assert eligibility["resume"]["eligible"] is True
    assert eligibility["retry"]["eligible"] is False
    assert eligibility["restart_role"]["eligible"] is True
    assert eligibility["restart_role"]["requires_confirmation"] is True
    assert eligibility["new_chat"]["eligible"] is False
    assert eligibility["open_tab"]["eligible"] is True
    assert eligibility["route_plan"]["eligible"] is False
    assert eligibility["stop"]["eligible"] is True
    assert eligibility["clear_team"]["eligible"] is True
    assert eligibility["restart_role"]["reason"]
    assert "/home/ayumi" not in public
    assert "secret-value" not in public


def test_projection_exposes_worktree_archive_lifecycle_without_repository_path(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["status"] = "DONE"
    raw["terminal_state"] = "DONE"
    raw["cleanup"] = {"state": "CLEARED", "verified_empty_at": "2026-09-15T00:00:00+00:00"}
    raw["worktree_archive"] = {
        "state": "PREPARED",
        "repository": str(tmp_path / "private-task-worktree"),
        "head": "a" * 40,
        "branch": None,
        "preservation_ref": "refs/cdpa/worktree-archive/task-a",
        "evidence_root": ".plan/alpha",
        "prepared_at": "2026-09-15T00:01:00+00:00",
        "archived_at": None,
    }

    projection = build_task_projection(raw, tasks=[raw])

    archive = projection.detail["worktree_archive"]
    assert archive == {
        "state": "PREPARED",
        "head": "a" * 40,
        "branch": None,
        "evidence_root": ".plan/alpha",
        "prepared_at": "2026-09-15T00:01:00+00:00",
        "archived_at": None,
    }
    public = json.dumps({"summary": projection.summary, "detail": projection.detail})
    assert "private-task-worktree" not in public
    assert "preservation_ref" not in archive
    assert projection.detail["control_eligibility"]["archive_worktree"]["eligible"] is True


def test_projection_recovers_historical_routed_reports_and_deduplicates_indexed_rows(tmp_path: Path):
    raw = raw_task(tmp_path)
    indexed_path = tmp_path / ".plan" / "alpha" / "alpha-plan_turn1_task-a.md"
    indexed_body = indexed_path.read_bytes()
    dev_path = tmp_path / ".plan" / "alpha" / "alpha-dev_turn2_task-a.md"
    dev_path.write_text("DEV historical report", encoding="utf-8")
    dev_body = dev_path.read_bytes()
    raw["reports"] = [{
        "report_id": "indexed-plan",
        "path": str(indexed_path.relative_to(tmp_path)),
        "sha256": hashlib.sha256(indexed_body).hexdigest(),
        "size": len(indexed_body),
        "role": "PLAN",
        "physical_role": "alpha-plan",
        "turn": 1,
        "created_at": "2026-07-25T00:01:00+00:00",
    }]
    raw["hops"] = [
        {
            "hop_id": 1,
            "state": "routed",
            "target_role": "PLAN",
            "physical_role": "alpha-plan",
            "turn": 1,
            "report_path": str(indexed_path.relative_to(tmp_path)),
            "report_sha256": hashlib.sha256(indexed_body).hexdigest(),
            "report_size": len(indexed_body),
            "timestamps": {"routed_at": "2026-07-25T00:01:30+00:00"},
        },
        {
            "hop_id": 2,
            "state": "routed",
            "target_role": "DEV",
            "physical_role": "alpha-dev",
            "turn": 2,
            "report_path": str(dev_path.relative_to(tmp_path)),
            "report_sha256": hashlib.sha256(dev_body).hexdigest(),
            "report_size": len(dev_body),
            "timestamps": {"routed_at": "2026-07-25T00:02:30+00:00"},
        },
    ]

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.summary["has_reports"] is True
    assert [(item["report_id"], item["role"], item["turn"]) for item in projection.detail["reports"]] == [
        ("indexed-plan", "PLAN", 1),
        ("hop-2", "DEV", 2),
    ]
    assert projection.detail["reports"][0]["created_at"] == "2026-07-25T00:01:00+00:00"
    assert projection.detail["reports"][1]["created_at"] == "2026-07-25T00:02:30+00:00"
    assert [report["hop_id"] for report in projection.detail["reports"]] == [1, 2]
    assert projection.private["reports"]["hop-2"]["sha256"] == hashlib.sha256(dev_body).hexdigest()
    assert projection.private["reports"]["hop-2"]["size"] == len(dev_body)


def test_projection_serves_a_completed_legacy_solo_result_as_a_report(tmp_path: Path):
    raw = raw_task(tmp_path)
    result = "Review complete.\n\nOne acceptance check failed."
    raw.update(status="DONE", workflow_mode="solo", active_hop_id=None, active_role=None)
    raw["reports"] = []
    raw["hops"] = [{
        "hop_id": 1,
        "state": "routed",
        "route": "DONE",
        "target_role": "DEV",
        "physical_role": "alpha-dev",
        "turn": 1,
        "expected_report_path": None,
        "routed_handoff": result,
        "response": json.dumps({"route": "DONE", "handoff": result}),
    }]

    projection = build_task_projection(raw, tasks=[raw])

    report, = projection.detail["reports"]
    assert report["role"] == "DEV"
    assert report["turn"] == 1
    assert report["availability"] == "available"
    assert report["url"] == "/api/reports/task-a/hop-1"
    api = SimpleNamespace(db=SimpleNamespace(get_task_private=lambda _task_id: projection.private))
    assert DashboardAPI.report_bytes(api, "task-a", "hop-1", maintenance=False) == result.encode()
    assert DashboardAPI.report_material(api, "task-a", "hop-1")["content"] == result

    raw["hops"][0]["expected_report_path"] = ".plan/alpha/alpha-dev_turn1_task-a.md"
    assert build_task_projection(raw, tasks=[raw]).detail["reports"] == []


def test_projection_exposes_only_canonical_chat_url_even_when_it_matches_private_page_url(tmp_path: Path):
    task = raw_task(tmp_path)
    exact = "https://chatgpt.com/c/11111111-1111-4111-8111-111111111111"
    task["roles"]["DEV"]["page_url"] = exact

    projection = build_task_projection(task, tasks=[task])

    role = projection.detail["roles"][0]
    assert role["chat_url"] == exact
    public = json.dumps({"summary": projection.summary, "detail": projection.detail})
    assert '"page_url"' not in public
    assert '"conversation_url"' not in public


def test_projection_hydrates_missing_file_report_evidence_inside_task_team_root(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["manifest_path"] = str(tmp_path / ".plan" / "alpha" / "task-a" / "task-a.json")
    report = raw["reports"][0]
    report_path = Path(report["path"])
    report["path"] = str(report_path.relative_to(tmp_path))
    report["sha256"] = None
    report["size"] = None

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.private["reports"]["r1"] == {
        "path": str(report_path.resolve()),
        "sha256": hashlib.sha256(b"report").hexdigest(),
        "size": 6,
        "repository": str(tmp_path.resolve()),
        "team": "alpha",
        "availability": "available",
    }


def test_projection_hydrates_missing_file_report_evidence_from_cross_workspace_repository(tmp_path: Path):
    control = tmp_path / "control"
    execution = tmp_path / "execution"
    control.mkdir()
    execution.mkdir()
    raw = raw_task(control)
    raw["repository"] = str(execution)
    raw["manifest_path"] = str(control / ".plan" / "alpha" / "task-a" / "task-a.json")
    report_path = execution / ".plan" / "alpha" / "alpha-plan_turn1_task-a.md"
    report_path.parent.mkdir(parents=True)
    report_path.write_text("cross-workspace report", encoding="utf-8")
    report = raw["reports"][0]
    report["path"] = str(report_path.relative_to(execution))
    report["sha256"] = None
    report["size"] = None

    projection = build_task_projection(raw, tasks=[raw])
    locator = projection.private["reports"]["r1"]

    assert projection.private["repository"] == str(execution)
    assert locator["sha256"] == hashlib.sha256(b"cross-workspace report").hexdigest()
    assert locator["size"] == len(b"cross-workspace report")

    class ProjectionDB:
        def ensure_schema(self):
            pass

        def get_task_private(self, task_id):
            return projection.private if task_id == projection.task_id else None

    api = DashboardAPI(
        SimpleNamespace(
            repository_root=control,
            plans_root=control / ".plan",
            repository_allowed_roots=(tmp_path.resolve(),),
        ),
        db=ProjectionDB(),
    )
    assert api.report_bytes("task-a", "r1", maintenance=False) == b"cross-workspace report"


def test_projection_recovers_legacy_report_from_strict_declared_repository(tmp_path: Path):
    control = tmp_path / "control"
    execution = tmp_path / "execution"
    control.mkdir()
    execution.mkdir()
    raw = raw_task(control)
    raw["task_text"] = f"QMH task. Target repository {execution}, use @mcp-g8 only.\nDetails"
    raw["repository"] = str(control)
    control_report = Path(raw["reports"][0]["path"])
    control_report.unlink()
    report = raw["reports"][0]
    report["path"] = f".plan/alpha/{control_report.name}"
    report["sha256"] = None
    report["size"] = None
    execution_report = execution / report["path"]
    execution_report.parent.mkdir(parents=True)
    execution_report.write_bytes(b"legacy qmh report")

    projection = build_task_projection(
        raw,
        tasks=[raw],
        repository_allowed_roots=(tmp_path,),
    )
    public = projection.detail["reports"][0]
    locator = projection.private["reports"]["r1"]

    assert public["availability"] == "available"
    assert public["url"] == "/api/reports/task-a/r1"
    assert locator == {
        "path": str(execution_report.resolve()),
        "sha256": hashlib.sha256(b"legacy qmh report").hexdigest(),
        "size": len(b"legacy qmh report"),
        "repository": str(execution.resolve()),
        "team": "alpha",
        "availability": "available",
    }

    class ProjectionDB:
        def ensure_schema(self):
            pass

        def get_task_private(self, task_id):
            return projection.private if task_id == projection.task_id else None

    api = DashboardAPI(
        SimpleNamespace(
            repository_root=control,
            plans_root=control / ".plan",
            repository_allowed_roots=(tmp_path.resolve(),),
        ),
        db=ProjectionDB(),
    )
    assert api.report_bytes("task-a", "r1", maintenance=False) == b"legacy qmh report"


def test_projection_legacy_report_fallback_fails_closed(tmp_path: Path):
    control = tmp_path / "control"
    execution = tmp_path / "execution"
    control.mkdir()
    execution.mkdir()

    def projected(*, task_text: str, report_path: str, make_file: bool = False, symlink: bool = False, allowed=(tmp_path,)):
        raw = raw_task(control)
        Path(raw["reports"][0]["path"]).unlink(missing_ok=True)
        raw["repository"] = str(control)
        raw["task_text"] = task_text
        raw["reports"][0].update({"path": report_path, "sha256": None, "size": None})
        target = execution / report_path
        if make_file:
            target.parent.mkdir(parents=True, exist_ok=True)
            if symlink:
                outside = execution / "outside.md"
                outside.write_text("outside", encoding="utf-8")
                target.symlink_to(outside)
            else:
                target.write_text("candidate", encoding="utf-8")
        return build_task_projection(raw, tasks=[raw], repository_allowed_roots=allowed)

    declared = f"Legacy. Target repository {execution}, use @mcp-g8 only."
    cases = [
        projected(task_text=declared, report_path=".plan/alpha/missing.md"),
        projected(task_text=declared, report_path=".plan/other/wrong-team.md", make_file=True),
        projected(task_text=declared, report_path="not-a-report-path"),
        projected(
            task_text=f"Legacy. Repository {execution}, Target repository {control}, use @mcp-g8 only.",
            report_path=".plan/alpha/ambiguous.md",
            make_file=True,
        ),
        projected(
            task_text=declared,
            report_path=".plan/alpha/not-allowed.md",
            make_file=True,
            allowed=(control,),
        ),
    ]
    try:
        symlink_projection = projected(
            task_text=declared,
            report_path=".plan/alpha/symlink.md",
            make_file=True,
            symlink=True,
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
    else:
        cases.append(symlink_projection)

    for projection in cases:
        public = projection.detail["reports"][0]
        assert public["availability"] == "unavailable"
        assert "url" not in public
        assert projection.private["reports"]["r1"]["availability"] == "unavailable"


def test_projection_marks_strict_windows_remote_report_unmirrored(tmp_path: Path):
    raw = raw_task(tmp_path)
    Path(raw["reports"][0]["path"]).unlink()
    raw["task_text"] = (
        "Screens task\n"
        "HARD EXECUTION AUTHORITY\n"
        r"- Actual product repository: E:\python_project\Screens-Trans-Chatbot on Windows ThinkBook."
        "\n- Use @mcp-thinkbook ONLY for product source and role reports."
    )
    report = raw["reports"][0]
    report.update({"path": ".plan/alpha/alpha-plan_turn1_task-a.md", "sha256": None, "size": None})

    projection = build_task_projection(raw, tasks=[raw], repository_allowed_roots=(tmp_path,))
    public = projection.detail["reports"][0]
    locator = projection.private["reports"]["r1"]

    assert public["availability"] == "remote_unmirrored"
    assert "url" not in public
    assert locator["availability"] == "remote_unmirrored"

    class ProjectionDB:
        def ensure_schema(self):
            pass

        def get_task_private(self, task_id):
            return projection.private

    api = DashboardAPI(
        SimpleNamespace(
            repository_root=tmp_path,
            plans_root=tmp_path / ".plan",
            repository_allowed_roots=(tmp_path.resolve(),),
        ),
        db=ProjectionDB(),
    )
    try:
        api.report_bytes("task-a", "r1", maintenance=False)
    except APIError as exc:
        assert exc.status == 409
        assert exc.code == "report_remote_unmirrored"
    else:
        raise AssertionError("remote unmirrored report must not be served")


def test_independent_projection_identifies_only_canonical_builtins(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["independent"] = {
        "agent_key": "maintainers",
        "agent_name": "Maintainers",
        "agent_generation": 1,
        "enabled": True,
    }

    builtin = build_task_projection(raw, tasks=[raw])
    assert builtin.summary["agent"]["is_builtin"] is True
    assert builtin.detail["agent"]["is_builtin"] is True

    raw["independent"]["agent_key"] = "monitor"
    raw["independent"]["agent_name"] = "Monitor"
    assert build_task_projection(raw, tasks=[raw]).summary["agent"]["is_builtin"] is True

    raw["independent"]["agent_key"] = "release-watcher"
    raw["independent"]["agent_name"] = "Release Watcher"
    custom = build_task_projection(raw, tasks=[raw])
    assert custom.summary["agent"]["is_builtin"] is False
    assert custom.detail["agent"]["is_builtin"] is False


def test_independent_projection_exposes_run_count_and_last_run(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["independent"] = {
        "agent_key": "monitor",
        "agent_name": "Monitor",
        "agent_generation": 1,
        "enabled": True,
        "active_event": {
            "event_key": "interval:monitor:3",
            "trigger_type": "interval",
            "occurred_at": "2026-07-25T03:00:00+00:00",
        },
        "job_history": [
            {"event_key": "interval:monitor:1", "released_at": "2026-07-25T01:05:00+00:00"},
            {"event_key": "interval:monitor:2", "released_at": "2026-07-25T02:05:00+00:00"},
            {"event_key": "interval:monitor:2", "released_at": "2026-07-25T02:06:00+00:00"},
        ],
    }

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.summary["agent"]["run_count"] == 3
    assert projection.summary["agent"]["run_count_truncated"] is False
    assert projection.summary["agent"]["last_run_at"] == "2026-07-25T03:00:00+00:00"

    raw["independent"]["active_event"] = None
    raw["independent"]["job_history"] = [
        {"event_key": f"interval:monitor:{index}", "released_at": f"2026-07-25T02:05:{index % 60:02d}+00:00"}
        for index in range(200)
    ]
    capped = build_task_projection(raw, tasks=[raw])
    assert capped.summary["agent"]["run_count"] == 200
    assert capped.summary["agent"]["run_count_truncated"] is True


def test_projection_exposes_fixed_elapsed_end_for_non_running_tasks(tmp_path: Path):
    cases = {
        "DONE": ("completed_at", "2026-07-25T04:00:00+00:00"),
        "BLOCKED": ("blocked_at", "2026-07-25T03:00:00+00:00"),
        "STOPPED": ("stopped_at", "2026-07-25T02:00:00+00:00"),
    }
    for status, (field, end_at) in cases.items():
        raw = raw_task(tmp_path)
        raw.update(status=status, started_at="2026-07-25T01:00:00+00:00")
        raw[field] = end_at

        projection = build_task_projection(raw, tasks=[raw])

        assert projection.summary["elapsed_end_at"] == end_at


def test_disconnected_browser_marks_role_availability_unknown(tmp_path: Path):
    raw = raw_task(tmp_path)

    projection = build_task_projection(
        raw,
        tasks=[raw],
        browser_connected=False,
    )

    assert projection.surface == "active"
    assert projection.summary["availability"] == "unknown"
    assert projection.summary["roles"][0]["online"] is None
    assert projection.detail["roles"][0]["online"] is None


def test_unallocated_role_does_not_inherit_anonymous_browser_page_online_state(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["roles"]["AUDIT"] = {
        "physical_role": "alpha-audit",
        "status": "unallocated",
        "turn": 0,
        "page_id": None,
        "page_url": None,
        "online": False,
    }

    projection = build_task_projection(
        raw,
        tasks=[raw],
        browser_connected=True,
        browser_pages=[
            {
                "page_id": None,
                "online": True,
                "url": "https://chatgpt.com/",
                "role": None,
                "task_id": None,
                "team": None,
            }
        ],
    )

    audit = next(item for item in projection.detail["roles"] if item["logical_role"] == "AUDIT")
    assert audit["status"] == "unallocated"
    assert audit["online"] is False
    assert audit["chat_url"] is None


def _waiting_task(
    task_id: str,
    *,
    team: str | None = None,
    created_at: str = "2026-07-25T00:00:00+00:00",
    depends_on: object = (),
    status: str = "WAITING",
    priority: str | None = None,
) -> dict:
    task = {
        "task_id": task_id,
        "team": team or task_id,
        "status": status,
        "created_at": created_at,
        "updated_at": created_at,
        "depends_on_task_ids": list(depends_on) if isinstance(depends_on, tuple) else depends_on,
    }
    if priority is not None:
        task["priority"] = priority
    return task


def test_waiting_order_projects_dependency_levels_and_shared_frontiers():
    done = _waiting_task("done", status="DONE")
    running = _waiting_task("running", status="RUNNING")
    tasks = [
        _waiting_task("serial-1"),
        _waiting_task("serial-2", depends_on=("serial-1",)),
        _waiting_task("serial-3", depends_on=("serial-2",)),
        _waiting_task("frontier-peer"),
        done,
        _waiting_task("after-done", depends_on=("done",)),
        running,
        _waiting_task("after-running", depends_on=("running",)),
    ]

    order = build_waiting_order(tasks)

    assert order["serial-1"]["rank"] == 1
    assert order["serial-2"]["rank"] == 2
    assert order["serial-3"]["rank"] == 3
    assert order["frontier-peer"]["rank"] == 1
    assert order["after-done"]["rank"] == 1
    assert order["after-running"]["rank"] == 1
    assert all(record["intervention"] is None for record in order.values())


def test_browser_dispatch_queue_projection_excludes_dependency_waiters(tmp_path: Path):
    dependency = raw_task(tmp_path / "dependency")
    dependency.update(task_id="dependency", status="WAITING", created_at="2026-07-24T00:00:00+00:00")
    dependency["waiting"] = {"reason": "dependency", "since": dependency["created_at"]}

    inbox = raw_task(tmp_path / "inbox")
    inbox.update(task_id="zzz-old", status="INBOX", created_at="2026-07-24T00:00:01+00:00")
    inbox["browser_endpoint_id"] = "requested-1"

    capacity = raw_task(tmp_path / "capacity")
    capacity.update(task_id="aaa-new", status="WAITING", created_at="2026-07-24T00:00:02+00:00")
    capacity["waiting"] = {"reason": "browser_pool", "since": capacity["created_at"]}
    capacity["waiting_reason"] = "Waiting for pinned endpoint capacity."

    tasks = [dependency, capacity, inbox]
    inbox_projection = build_task_projection(inbox, tasks=tasks)
    capacity_projection = build_task_projection(capacity, tasks=tasks)

    assert inbox_projection.summary["queue_position"] == 1
    assert inbox_projection.summary["queue_length"] == 2
    assert inbox_projection.summary["queue_reason"] == "Queued for browser worker admission"
    assert inbox_projection.summary["queue_since"] == inbox["created_at"]
    assert capacity_projection.summary["queue_position"] == 2
    assert capacity_projection.summary["queue_length"] == 2
    assert capacity_projection.summary["queue_reason"] == capacity_projection.summary["waiting_reason"]
    assert capacity_projection.summary["queue_since"] == capacity["waiting"]["since"]


def test_browser_dispatch_queue_projection_is_fifo_across_urgent_repairs(tmp_path: Path):
    normal = raw_task(tmp_path / "normal")
    normal.update(
        task_id="zzz-normal-old",
        status="INBOX",
        created_at="2026-07-24T00:00:01+00:00",
    )

    repair = raw_task(tmp_path / "repair")
    repair.update(
        task_id="aaa-repair-new",
        status="INBOX",
        created_at="2026-07-24T00:00:02+00:00",
        priority="urgent_repair",
    )

    tasks = [repair, normal]
    normal_projection = build_task_projection(normal, tasks=tasks)
    repair_projection = build_task_projection(repair, tasks=tasks)

    assert normal_projection.summary["queue_position"] == 1
    assert repair_projection.summary["queue_position"] == 2
    assert normal_projection.summary["queue_length"] == 2
    assert repair_projection.summary["queue_length"] == 2














def test_projection_active_role_clock_uses_active_hop_creation_time(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["started_at"] = "2026-07-25T00:00:00+00:00"
    raw["last_role_activity_at"] = "2026-07-25T00:09:00+00:00"
    raw["hops"][1]["timestamps"] = {
        "created_at": "2026-07-25T00:06:00+00:00",
        "sending_at": "2026-07-25T00:09:00+00:00",
    }

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.summary["started_at"] == "2026-07-25T00:00:00+00:00"
    assert projection.summary["active_role_started_at"] == "2026-07-25T00:06:00+00:00"
    assert projection.summary["effective_activity_at"] == "2026-07-25T00:09:00+00:00"
    assert projection.summary["running_elapsed_seconds"] is None
    assert projection.summary["running_since"] is None
    assert projection.summary["active_role_running_elapsed_seconds"] is None
    assert projection.summary["active_role_running_since"] is None

def test_projection_resolves_parent_dependency_team_names(tmp_path: Path):
    raw = raw_task(tmp_path)
    parent = raw_task(tmp_path)
    parent["task_id"] = "parent-task-id"
    parent["team"] = "human-readable-parent-team"
    raw["depends_on_task_ids"] = ["parent-task-id"]

    projection = build_task_projection(raw, tasks=[raw, parent])

    assert projection.detail["dependencies"] == [
        {"task_id": "parent-task-id", "team": "human-readable-parent-team"}
    ]


def test_projection_rewrites_waiting_dependency_ids_to_team_names(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw.update(
        status="WAITING",
        waiting_code="dependency",
        waiting_reason="Waiting for dependencies: parent-task-id",
        waiting={"reason": "dependency", "since": raw["updated_at"]},
    )
    parent = raw_task(tmp_path)
    parent["task_id"] = "parent-task-id"
    parent["team"] = "human-readable-parent-team"

    projection = build_task_projection(raw, tasks=[raw, parent])

    assert projection.summary["waiting_reason"] == (
        "Waiting for dependencies: human-readable-parent-team"
    )
    assert projection.summary["primary_problem"]["message"] == (
        "Waiting for dependencies: human-readable-parent-team"
    )


def test_projection_reports_ongoing_checks_after_twenty_minutes(tmp_path: Path):
    raw = raw_task(tmp_path)
    now = datetime.now(timezone.utc)
    blocked_at = now - timedelta(minutes=19, seconds=20)
    raw.update(
        status="BLOCKED",
        blocked_at=blocked_at.isoformat(),
        block_code="empty_terminal_response",
        block_reason=(
            "The accepted turn did not return a complete result. CDPA will recheck the exact report "
            "and continue if it verifies a route."
        ),
    )
    hop = raw["hops"][-1]
    hop["receipt"] = {"user_message_id": "accepted-message"}
    hop["report_result"] = {"checked_at": (blocked_at + timedelta(minutes=10)).isoformat()}

    pending = build_task_projection(raw, tasks=[raw]).detail["primary_problem"]
    assert pending["message"] == raw["block_reason"]

    hop["report_result"]["checked_at"] = (blocked_at + timedelta(minutes=20)).isoformat()
    finished = build_task_projection(raw, tasks=[raw]).detail["primary_problem"]
    assert finished["code"] == pending["code"]
    assert finished["message"] == pending["message"]

    raw["blocked_at"] = (now - timedelta(minutes=31)).isoformat()
    hop["report_result"]["checked_at"] = (blocked_at + timedelta(minutes=10)).isoformat()
    expired = build_task_projection(raw, tasks=[raw]).detail["primary_problem"]
    assert expired["message"] == finished["message"]

    raw["block_reason"] = "The exact tab still needs verification."
    specific = build_task_projection(raw, tasks=[raw]).detail["primary_problem"]
    assert specific["message"] == raw["block_reason"]


def test_projection_summary_is_compact_and_deterministic(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["conversation_mode"] = "temporary"
    first = build_task_projection(raw, tasks=[raw])
    second = build_task_projection(raw, tasks=[raw])

    assert first == second
    assert first.summary["conversation_mode"] == "temporary"
    assert len(json.dumps(first.summary, separators=(",", ":")).encode()) <= 4096
    assert set(first.summary) <= {
        "task_id", "parent_task_id", "team", "status", "v11_lifecycle", "column", "surface", "active_role",
        "active_hop_id", "active_action", "created_at", "started_at", "updated_at",
        "effective_activity_at", "active_role_started_at", "running_elapsed_seconds",
        "running_since", "active_role_running_elapsed_seconds", "active_role_running_since",
        "elapsed_end_at",
        "availability", "primary_problem", "waiting_reason", "block_code",
        "stop_reason", "lifecycle_kind", "lifecycle_label", "conversation_mode", "model_preference", "thinking_effort",
        "queue_position", "queue_length", "queue_reason", "queue_since", "waiting_order", "roles", "requested_browser_endpoint_id", "required_browser_endpoint_id", "browser_endpoint_ids", "has_reports", "task_title",
        "submitted_roles", "initial_roles", "reachable_roles", "start_role", "closing_role", "route_seq", "max_routes", "max_route_repairs",
        "browser_control", "async_continuation", "execution_budget", "max_routes_is_historical",
        "version", "projection_sha256",
    }


def test_detail_preserves_full_task_and_latest_role_input(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["task_text"] = "T" * 25000
    raw["hops"][-1]["prompt"] = "P" * 30000

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.detail["task_text"] == "T" * 25000
    assert projection.detail["active_input"]["input"] == "P" * 30000
    assert projection.detail["role_inputs"]["DEV"]["input"] == "P" * 30000










def _action_task(
    tmp_path: Path,
    *,
    task_id: str,
    team: str,
    status: str,
    title: str | None = None,
    roles: tuple[str, ...] = ("DEV",),
) -> dict:
    task = raw_task(tmp_path)
    template = next(iter(task["roles"].values()))
    task["roles"] = {
        role: {**template, "physical_role": f"{team}-{role.lower()}"}
        for role in roles
    }
    task.update(
        task_id=task_id,
        team=team,
        team_base=team,
        team_suffix=1,
        status=status,
        kanban_column=status,
        task_text=title or f"{team} {status} task",
        manifest_path=str(tmp_path / ".plan" / team / task_id / f"{task_id}.json"),
        cleanup={"state": "ACTIVE", "phase": None},
    )
    for role in task["roles"].values():
        role["page_id"] = f"page-{task_id}"
        role["online"] = False
    if status in {"DONE", "STOPPED"}:
        task["active_role"] = None
        task["active_hop_id"] = None
    return task


def test_dashboard_actions_are_worker_owned_compact_and_fail_closed(tmp_path: Path):
    tasks = [
        _action_task(
            tmp_path,
            task_id="dep-one",
            team="single",
            status="DONE",
            title="Single dependency",
            roles=("PLAN", "REVIEW"),
        ),
        _action_task(tmp_path, task_id="dep-a", team="ambiguous", status="RUNNING"),
        _action_task(tmp_path, task_id="dep-b", team="ambiguous", status="PAUSED"),
        _action_task(tmp_path, task_id="stopped-hidden", team="stopped", status="STOPPED"),
        _action_task(tmp_path, task_id="blocked-one", team="blocked", status="BLOCKED"),
        _action_task(tmp_path, task_id="paused-one", team="paused", status="PAUSED"),
        _action_task(tmp_path, task_id="offline-one", team="offline", status="RUNNING"),
        _action_task(tmp_path, task_id="online-one", team="online", status="RUNNING"),
        _action_task(tmp_path, task_id="reuse-done", team="reuse", status="DONE"),
        _action_task(tmp_path, task_id="reuse-owner", team="reuse", status="BLOCKED"),
        _action_task(tmp_path, task_id="conflict-a", team="conflict", status="BLOCKED"),
        _action_task(tmp_path, task_id="conflict-b", team="conflict", status="PAUSED"),
        _action_task(tmp_path, task_id="conflict-done", team="conflict", status="DONE"),
        _action_task(
            tmp_path,
            task_id="mixed-a",
            team="mixed",
            status="DONE",
            roles=("PLAN", "REVIEW"),
        ),
        _action_task(
            tmp_path,
            task_id="mixed-b",
            team="mixed",
            status="DONE",
            roles=("PLAN", "DEV"),
        ),
    ]
    actions = build_dashboard_actions(
        tasks,
        browser_connected=True,
        browser_pages=[
            {
                "page_id": "page-online-one",
                "team": "online",
                "task_id": "online-one",
                "online": True,
                "url": "https://chatgpt.com/c/online?secret=hidden",
            }
        ],
    )

    dependencies = {item["team"]: item for item in actions["dependency_teams"]}
    assert "single" not in dependencies
    assert dependencies["ambiguous"] == {
        "team": "ambiguous",
        "ambiguous": False,
        "tasks": [
            {
                "task_id": "dep-a",
                "title": "ambiguous RUNNING task",
                "status": "RUNNING",
            }
        ],
    }
    assert "stopped" not in dependencies
    assert "blocked" not in dependencies
    assert "paused" not in dependencies
    assert "reuse" not in dependencies
    assert "conflict" not in dependencies

    resume = {item["team"]: item for item in actions["resume_teams"]}
    assert resume["blocked"]["reason"] == "blocked"
    assert resume["paused"]["reason"] == "paused"
    assert resume["offline"]["reason"] == "offline"
    assert "online" not in resume
    assert "conflict" not in resume
    assert "stopped" not in resume

    assert actions["reuse_teams"] == [
        {"team": "blocked", "status": "available", "roles": ["DEV"]},
        {"team": "offline", "status": "available", "roles": ["DEV"]},
        {"team": "online", "status": "available", "roles": ["DEV"]},
        {"team": "paused", "status": "available", "roles": ["DEV"]},
        {"team": "reuse", "status": "available", "roles": ["DEV"]},
        {"team": "single", "status": "available", "roles": ["PLAN", "REVIEW"]},
        {"team": "stopped", "status": "available", "roles": ["DEV"]},
    ]
    assert "mixed" not in {item["team"] for item in actions["reuse_teams"]}
    serialized = json.dumps(actions, separators=(",", ":"))
    assert str(tmp_path) not in serialized
    assert "secret=hidden" not in serialized
    assert len(serialized.encode()) < 16 * 1024


def test_goal_revision_detail_is_full_sanitized_and_summary_stays_compact(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["effective_goal"] = "Replacement goal"
    raw["goal_revisions"] = [{
        "revision": 1, "changed_at": "2026-07-25T01:00:00+00:00",
        "applies_from_hop_id": 3, "goal": "Replacement goal", "external_command_id": "cmd-private",
    }]
    projection = build_task_projection(raw, tasks=[raw])
    assert "effective_goal" not in projection.summary
    assert "goal_revisions" not in projection.summary
    assert projection.detail["effective_goal"] == "Replacement goal"
    assert projection.detail["goal_revisions"] == [{
        "revision": 1, "changed_at": "2026-07-25T01:00:00+00:00",
        "applies_from_hop_id": 3, "goal": "Replacement goal",
    }]
    assert "cmd-private" not in json.dumps(projection.detail)



def test_role_projection_matches_composite_endpoint_and_page_identity(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"]["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"]["page_id"] = "shared-page"
    projection = build_task_projection(
        task,
        tasks=[task],
        browser_connected=True,
        browser_pages=[
            {"endpoint_id": "endpoint-a", "page_id": "shared-page", "online": False, "url": "https://chatgpt.com/c/a"},
            {"endpoint_id": "endpoint-b", "page_id": "shared-page", "online": True, "url": "https://chatgpt.com/c/b"},
        ],
    )

    role = projection.detail["roles"][0]
    assert role["online"] is False
    assert role["chat_url"] == "https://chatgpt.com/c/a"


def test_role_projection_marks_known_disconnected_endpoint_unknown(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"].update(browser_endpoint_id="endpoint-a", page_id="shared-page")
    projection = build_task_projection(
        task, tasks=[task], browser_connected=True,
        endpoint_connected={"endpoint-a": False, "endpoint-b": True},
        browser_pages=[{"endpoint_id": "endpoint-b", "page_id": "shared-page", "online": True}],
    )
    assert projection.detail["roles"][0]["online"] is None


def test_role_projection_missing_assigned_endpoint_in_connection_map_is_unknown(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"].update(browser_endpoint_id="endpoint-a", page_id="shared-page")
    projection = build_task_projection(
        task, tasks=[task], browser_connected=True,
        endpoint_connected={"endpoint-b": True},
        browser_pages=[{"endpoint_id": "endpoint-b", "page_id": "shared-page", "online": True}],
    )
    assert projection.detail["roles"][0]["online"] is None


def test_role_projection_known_connected_endpoint_without_page_is_offline(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"].update(browser_endpoint_id="endpoint-a", page_id="missing")
    projection = build_task_projection(
        task, tasks=[task], browser_connected=True,
        endpoint_connected={"endpoint-a": True}, browser_pages=[],
    )
    assert projection.detail["roles"][0]["online"] is False


def test_projection_partial_endpoint_disconnect_has_unknown_summary_availability(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-a"
    task["roles"]["DEV"].update(browser_endpoint_id="endpoint-a", page_id="missing")
    projection = build_task_projection(
        task, tasks=[task], browser_connected=True,
        endpoint_connected={"endpoint-a": False, "endpoint-b": True}, browser_pages=[],
    )
    assert projection.detail["roles"][0]["online"] is None
    assert projection.summary["availability"] == "unknown"
    assert projection.surface == "active"


def test_projection_keeps_requested_endpoint_when_active_role_runs_elsewhere(tmp_path: Path):
    task = raw_task(tmp_path)
    task["browser_endpoint_id"] = "endpoint-requested"
    task["required_browser_endpoint_id"] = "endpoint-required"
    task["roles"]["DEV"]["browser_endpoint_id"] = "endpoint-actual"

    projection = build_task_projection(task, tasks=[task])

    assert projection.summary["requested_browser_endpoint_id"] == "endpoint-requested"
    assert projection.summary["required_browser_endpoint_id"] == "endpoint-required"
    assert projection.summary["browser_endpoint_ids"] == ["endpoint-actual"]
    assert projection.detail["requested_browser_endpoint_id"] == "endpoint-requested"
    assert projection.detail["required_browser_endpoint_id"] == "endpoint-required"


def test_projection_exposes_sanitized_expected_report_for_active_hop(tmp_path: Path):
    raw = raw_task(tmp_path)
    raw["hops"][1]["physical_role"] = "alpha-dev"
    raw["hops"][1]["expected_report_path"] = ".plan/alpha/alpha-dev_turn2_task-a.md"

    projection = build_task_projection(raw, tasks=[raw])

    assert projection.detail["active_hop"]["expected_report"] == "alpha-dev_turn2_task-a.md"
    assert projection.detail["active_hop"]["physical_role"] == "alpha-dev"
    assert projection.detail["active_input"]["expected_report"] == "alpha-dev_turn2_task-a.md"
    assert projection.detail["role_inputs"]["DEV"]["expected_report"] == "alpha-dev_turn2_task-a.md"


def test_projection_classifies_paused_dependency_and_superseded_lifecycle(tmp_path: Path):
    paused = raw_task(tmp_path)
    paused["status"] = "PAUSED"
    paused["kanban_column"] = "PAUSED"
    paused_projection = build_task_projection(paused, tasks=[paused])
    assert paused_projection.summary["lifecycle_kind"] == "operator_paused"

    waiting = raw_task(tmp_path)
    waiting["status"] = "WAITING"
    waiting["kanban_column"] = "WAITING"
    waiting["waiting_reason"] = "Waiting for dependencies: parent-a"
    waiting["waiting"] = {"reason": "dependency", "since": "2026-07-25T00:00:00+00:00"}
    waiting_projection = build_task_projection(waiting, tasks=[waiting])
    assert waiting_projection.summary["lifecycle_kind"] == "dependency_blocked"

    stopped = raw_task(tmp_path)
    stopped["status"] = "STOPPED"
    stopped["kanban_column"] = "STOPPED"
    stopped["stop_reason"] = "Superseded by replacement task"
    stopped_projection = build_task_projection(stopped, tasks=[stopped])
    assert stopped_projection.summary["lifecycle_kind"] == "superseded"
    assert stopped_projection.summary["lifecycle_label"] == "Superseded / abandoned"


def test_projection_keeps_active_role_ownership_unknown_when_browser_disconnected(tmp_path: Path):
    raw = raw_task(tmp_path)

    projection = build_task_projection(raw, tasks=[raw], browser_pages=(), browser_connected=False)

    active_role = next(role for role in projection.summary["roles"] if role["logical_role"] == "DEV")
    assert active_role["online"] is None
    assert projection.summary["availability"] == "unknown"
