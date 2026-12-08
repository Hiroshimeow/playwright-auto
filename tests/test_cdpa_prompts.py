from __future__ import annotations

from pathlib import Path

from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_prompts import PromptBuilder
from test_cdpa_core import _prompt_kwargs, write_config


def test_new_prompt_uses_short_report_filename_and_route_only_schema(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    task_id = "cdpa-idem-0123456789abcdef"
    expected = ".plan/short-reports/DEV_turn1.md"
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        task_id=task_id,
        team="short-reports",
        logical_role="DEV",
        physical_role="short-reports-dev",
        allowed_routes=("PAUSE", "DONE"),
        closing_role="DEV",
        expected_report_path=expected,
        report_result_key="report-key",
    )

    prompt = PromptBuilder(config).build(**kwargs).text

    assert expected in prompt
    assert f"_turn1_{task_id}.md" not in prompt
    assert '{"route":"PAUSE|DONE"}' in prompt
    assert '"handoff"' not in prompt[prompt.index("ROUTE\n"):]
    assert f"CDPA-RESULT report-key: " in prompt


def test_legacy_prompt_keeps_exact_handoff_schema(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    expected = ".plan/short-reports/short-reports-dev_turn1_cdpa-idem-old.md"
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        team="short-reports",
        logical_role="DEV",
        physical_role="short-reports-dev",
        allowed_routes=("PAUSE", "DONE"),
        closing_role="DEV",
        expected_report_path=expected,
    )

    prompt = PromptBuilder(config).build(**kwargs).text

    assert '{"route":"PAUSE|DONE","handoff":"' + expected + '"}' in prompt


def test_report_repair_for_new_report_returns_route_only(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    expected = ".plan/short-reports/DEV_turn1.md"

    prompt = PromptBuilder(config).report_repair(
        task_id="task",
        team="short-reports",
        physical_role="short-reports-dev",
        turn=1,
        route="DONE",
        handoff=expected,
        validation_error="missing report",
        report_result_key="result-key",
        workspace=str(tmp_path),
    )

    assert 'CDPA-RESULT result-key: {"route":"DONE"}' in prompt
    assert prompt.endswith('{"route":"DONE"}')
    assert '"handoff"' not in prompt


def test_naming_rule_has_no_task_id_suffix(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)

    assert PromptBuilder(config).naming_rule() == ".plan/<team>/<ROLE>_turn<N>.md"
