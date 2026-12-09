from __future__ import annotations

from pathlib import Path

import pytest

from playwright_auto.cdpa_routes import (
    RouteContractError,
    expected_report_relative,
    materialize_inline_report,
    parse_report_result,
    parse_role_response,
    validate_file_report,
)
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.cdpa_config import load_cdpa_config
from test_cdpa_core import write_config


def _route_kwargs(root: Path) -> dict[str, object]:
    return {
        "repository_root": root,
        "plans_root": root / ".plan",
        "team": "short-reports",
        "physical_role": "short-reports-dev",
        "turn": 1,
        "task_id": "cdpa-idem-0123456789abcdef",
    }


def test_expected_report_path_excludes_task_uuid(tmp_path: Path) -> None:
    path = expected_report_relative(**_route_kwargs(tmp_path))
    assert path == ".plan/short-reports/DEV_turn1.md"
    assert "cdpa-idem" not in path


def test_materialize_legacy_accepted_report_path_exactly_without_rewriting_identity(tmp_path: Path) -> None:
    kwargs = _route_kwargs(tmp_path)
    legacy = (
        ".plan/short-reports/short-reports-dev_turn1_cdpa-idem-0123456789abcdef.md"
    )
    evidence = materialize_inline_report(
        "# Legacy accepted body\n\nEvidence.",
        expected_report_path=legacy,
        **kwargs,
    )
    assert Path(evidence.path) == (tmp_path / legacy).resolve()
    assert (tmp_path / legacy).read_text(encoding="utf-8") == "# Legacy accepted body\n\nEvidence."
    assert not (tmp_path / expected_report_relative(**kwargs)).exists()
    with pytest.raises(RouteContractError):
        materialize_inline_report(
            "# Unsafe",
            expected_report_path="../outside.md",
            **kwargs,
        )


def test_short_report_preserves_distinct_numbered_roles_in_one_team(tmp_path: Path) -> None:
    kwargs = _route_kwargs(tmp_path)
    roles = ("short-reports-dev", "short-reports-dev1", "short-reports-dev2")
    expected = (".plan/short-reports/DEV_turn1.md",
                ".plan/short-reports/DEV1_turn1.md",
                ".plan/short-reports/DEV2_turn1.md")
    paths = tuple(expected_report_relative(**{**kwargs, "physical_role": role}) for role in roles)
    assert paths == expected
    for role, path in zip(roles, paths):
        report = tmp_path / path
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(f"verified {role}", encoding="utf-8")
    for role, path in zip(roles, paths):
        proof = validate_file_report(path, **{**kwargs, "physical_role": role})
        assert proof.path == path


def test_short_report_resolves_exact_team_role_turn_and_fingerprints(tmp_path: Path) -> None:
    kwargs = _route_kwargs(tmp_path)
    path = expected_report_relative(**kwargs)
    report = tmp_path / path
    report.parent.mkdir(parents=True)
    report.write_text("# DEV\n\ncomplete\n", encoding="utf-8")

    evidence = validate_file_report(path, **kwargs)

    assert evidence.path == path
    assert evidence.size == len(report.read_bytes())
    assert len(evidence.sha256) == 64


@pytest.mark.parametrize(
    "path",
    (
        ".plan/short-reports/REVIEW_turn1.md",
        ".plan/short-reports/DEV_turn2.md",
        ".plan/other-team/DEV_turn1.md",
        ".plan/short-reports/../other-team/DEV_turn1.md",
    ),
)
def test_short_report_wrong_role_turn_team_or_traversal_fails_closed(
    tmp_path: Path, path: str
) -> None:
    kwargs = _route_kwargs(tmp_path)
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("not the expected report", encoding="utf-8")

    with pytest.raises(RouteContractError):
        validate_file_report(path, **kwargs)


def test_short_report_multiple_role_turn_matches_fail_closed(tmp_path: Path) -> None:
    kwargs = _route_kwargs(tmp_path)
    path = expected_report_relative(**kwargs)
    report = tmp_path / path
    report.parent.mkdir(parents=True)
    report.write_text("canonical", encoding="utf-8")
    (report.parent / "DEV_backup_turn1.md").write_text("ambiguous", encoding="utf-8")

    with pytest.raises(RouteContractError, match="exactly one"):
        validate_file_report(path, **kwargs)


def test_report_result_route_only_binds_to_exact_expected_report() -> None:
    expected = ".plan/short-reports/DEV_turn1.md"
    report = (
        "# DEV\n\nVerified.\n"
        'CDPA-RESULT report-key: {"route":"DONE"}\n'
    )

    decision = parse_report_result(
        report,
        result_key="report-key",
        expected_report_path=expected,
        source_role="DEV",
        closing_role="DEV",
        allowed_routes=("PAUSE", "DONE"),
    )

    assert decision.route == "DONE"
    assert decision.handoff == expected


def test_route_only_response_binds_to_exact_expected_report() -> None:
    expected = ".plan/short-reports/DEV_turn1.md"

    parsed = parse_role_response(
        '{"route":"DONE"}',
        source_role="DEV",
        report_mode="file",
        allowed_routes=("PAUSE", "DONE"),
        closing_role="DEV",
        expected_report_path=expected,
    )

    assert parsed.decision.route == "DONE"
    assert parsed.decision.handoff == expected


def test_route_summary_in_vietnamese_is_metadata_not_report_path() -> None:
    expected = ".plan/short-reports/DEV_turn1.md"
    text = (
        '{"route":"PAUSE","summary":'
        '"Đã sửa parser, 106 test PASS; thiếu grader chính thức nên tạm dừng."}'
    )
    parsed = parse_role_response(
        text,
        source_role="DEV",
        report_mode="file",
        allowed_routes=("PAUSE", "DONE"),
        expected_report_path=expected,
    )
    assert parsed.decision.route == "PAUSE"
    assert parsed.decision.handoff == expected
    assert parsed.decision.summary == "Đã sửa parser, 106 test PASS; thiếu grader chính thức nên tạm dừng."


def test_optional_unknown_route_metadata_is_ignored_but_legacy_path_is_strict() -> None:
    expected = ".plan/short-reports/DEV_turn1.md"
    parsed = parse_role_response(
        '{"route":"DONE","summary":"Hoàn tất","extra":{"ok":true}}',
        source_role="DEV", report_mode="file", allowed_routes=("DONE",),
        closing_role="DEV", expected_report_path=expected,
    )
    assert parsed.decision.handoff == expected
    assert parsed.decision.summary == "Hoàn tất"
    with pytest.raises(RouteContractError, match="does not match"):
        parse_role_response(
            '{"route":"PAUSE","handoff":"Thiếu grader","summary":"Tạm dừng"}',
            source_role="DEV", report_mode="file", allowed_routes=("PAUSE",),
            expected_report_path=expected,
        )


def test_report_footer_accepts_route_and_summary_without_different_path() -> None:
    decision = parse_report_result(
        '# DEV\n\nĐã chạy test.\n'
        'CDPA-RESULT key: {"route":"DONE","summary":"Đã hoàn tất kiểm thử"}\n',
        result_key="key", expected_report_path=".plan/short-reports/DEV_turn1.md",
        source_role="DEV", closing_role="DEV", allowed_routes=("DONE",),
    )
    assert decision.summary == "Đã hoàn tất kiểm thử"


def test_route_only_response_requires_worker_supplied_expected_report() -> None:
    with pytest.raises(RouteContractError, match="requires the exact expected report path"):
        parse_role_response(
            '{"route":"DONE"}',
            source_role="DEV",
            report_mode="file",
            allowed_routes=("PAUSE", "DONE"),
            closing_role="DEV",
        )


def test_legacy_route_handoff_still_requires_exact_expected_report() -> None:
    expected = ".plan/short-reports/short-reports-dev_turn1_cdpa-idem-0123456789abcdef.md"

    parsed = parse_role_response(
        '{"route":"DONE","handoff":"' + expected + '"}',
        source_role="DEV",
        report_mode="file",
        allowed_routes=("PAUSE", "DONE"),
        closing_role="DEV",
        expected_report_path=expected,
    )
    assert parsed.decision.handoff == expected

    with pytest.raises(RouteContractError, match="does not match"):
        parse_role_response(
            '{"route":"DONE","handoff":".plan/short-reports/wrong.md"}',
            source_role="DEV",
            report_mode="file",
            allowed_routes=("PAUSE", "DONE"),
            closing_role="DEV",
            expected_report_path=expected,
        )


def test_persisted_legacy_expected_report_path_is_honored() -> None:
    worker = object.__new__(CDPAWorker)
    legacy = ".plan/short-reports/short-reports-dev_turn1_cdpa-idem-old.md"

    assert worker._expected_workflow_report({}, {"expected_report_path": legacy}) == legacy


def test_new_hop_expected_report_uses_short_path(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    worker = object.__new__(CDPAWorker)
    worker.config = config
    state = {
        "repository": str(tmp_path),
        "team": "short-reports",
        "task_id": "cdpa-idem-0123456789abcdef",
    }
    hop = {
        "physical_role": "short-reports-dev",
        "turn": 2,
    }

    assert worker._expected_workflow_report(state, hop) == ".plan/short-reports/DEV_turn2.md"

def test_worker_pause_summary_is_display_only_and_report_remains_mandatory(tmp_path: Path) -> None:
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task

    _, _, state, worker = setup_task(
        tmp_path, task_id="task-pause-summary", roles=("PLAN", "DEV", "REVIEW")
    )
    hop = _active_hop(state)
    expected = ".plan/" + state["team"] + "/PLAN_turn1.md"
    hop["expected_report_path"] = expected
    report = tmp_path / expected
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# PLAN\\n\\nBlocked by approval.\\n", encoding="utf-8")
    hop["response"] = '{"route":"PAUSE","summary":"Đã chạy test; chờ người dùng duyệt."}'
    hop["state"] = "responded"
    worker._responded(state, hop)

    assert state["status"] == "PAUSED"
    assert state["pause_reason"] == "Đã chạy test; chờ người dùng duyệt."
    assert hop["report_path"] == expected
    assert state["reports"][-1]["summary"] == state["pause_reason"]


def test_worker_admits_route_only_with_persisted_expected_report(tmp_path: Path) -> None:
    from playwright_auto.chatgpt import MessageSnapshot
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task

    _, _, state, worker = setup_task(
        tmp_path, task_id="task-route-only-admission", roles=("PLAN", "DEV", "REVIEW")
    )
    hop = _active_hop(state)
    hop["expected_report_path"] = ".plan/" + state["team"] + "/PLAN_turn1.md"
    response = MessageSnapshot("assistant", "a1", "t1", '{"route":"DEV"}', ("copy",))
    worker._validate_response_candidate(state, hop, response)


def test_worker_routes_short_report_with_exact_file_evidence(tmp_path: Path) -> None:
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task

    _, _, state, worker = setup_task(
        tmp_path, task_id="task-short-report-routing", roles=("PLAN", "DEV", "REVIEW")
    )
    hop = _active_hop(state)
    expected = ".plan/" + state["team"] + "/PLAN_turn1.md"
    hop["expected_report_path"] = expected
    report = tmp_path / expected
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# PLAN\\n\\nVerified.\\n", encoding="utf-8")
    hop["response"] = '{"route":"DEV","summary":"Đã hoàn tất bản sửa và 106 bài kiểm tra."}'
    hop["state"] = "responded"

    worker._responded(state, hop)

    assert hop["route"] == "DEV"
    assert hop["report_path"] == expected
    assert hop["route_summary"] == "Đã hoàn tất bản sửa và 106 bài kiểm tra."
    assert state["route_timeline"][-1]["summary"] == hop["route_summary"]
    assert len(hop["report_sha256"]) == 64
    assert _active_hop(state)["target_role"] == "DEV"
