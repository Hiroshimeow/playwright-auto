from __future__ import annotations

from pathlib import Path

from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_prompts import PromptBuilder
from test_cdpa_core import _prompt_kwargs, write_config


def test_file_report_prompt_uses_compact_role_scoped_sections_without_campaign_noise(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        task_title="Build independent Python validator",
        goal="Implement compact_history keep_last atomically; verify with pytest.",
        expected_report_path=".plan/alpha/DEV_turn1.md",
        report_result_key="result-key",
        turn=1,
    )
    prompt = PromptBuilder(config).build(**kwargs).text
    headings = [
        "ROLE", "GOAL (THIS TURN)", "STATE & EVIDENCE",
        "REQUIREMENTS", "HARD CONSTRAINTS",
        "VERIFICATION", "REPORT & ROUTE",
    ]
    for heading in headings:
        assert heading in prompt
    assert [prompt.index(heading) for heading in headings] == sorted(
        prompt.index(heading) for heading in headings
    )
    assert "compact_history keep_last" in prompt
    assert "Pi is the sole" not in prompt
    assert "Self-Evolution" not in prompt
    assert "9202_PLUSHCU" not in prompt
    assert "final line" in prompt.lower()
    assert "assistant reply" in prompt.lower()


def test_initial_role_prompt_omits_duplicate_workspace_and_empty_handoff(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        goal="Implement a single fix and verify it.",
        handoff="Initial task intake; no prior role handoff.",
        report_result_key="key",
    )
    prompt = PromptBuilder(config).build(**kwargs).text
    assert f"Work dir: {tmp_path}" in prompt
    assert "Workspace: " not in prompt
    assert "Handoff: Initial task intake" not in prompt
    assert "STATE & EVIDENCE" not in prompt
    assert "GOAL (THIS TURN)" in prompt


def test_prompt_repairs_mixed_utf8_mojibake_without_damaging_emoji_or_japanese(tmp_path: Path) -> None:
    from playwright_auto.cdpa_prompts import PromptBuilder
    original = "Công việc"
    broken = original.encode("utf-8").decode("cp1252")
    assert PromptBuilder._readable_task_goal(broken + " 📦 東京") == original + " 📦 東京"
    assert PromptBuilder._readable_task_goal("Đúng tiếng Việt 📦 東京") == "Đúng tiếng Việt 📦 東京"


def test_prompt_repairs_legacy_utf8_mojibake_without_mangling_valid_vietnamese(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    broken = "náº¿u cÃ´ng viá»‡c hoÃ n thÃ nh"
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        goal=f"Run task. {broken}. Keep E:\\git-project\\cdpa. Done.",
        report_result_key="report-key",
    )
    prompt = PromptBuilder(config).build(**kwargs).text
    assert "nếu công việc hoàn thành" in prompt
    assert broken not in prompt
    assert "E:\\git-project\\cdpa" in prompt

    valid = "Nhiệm vụ hoàn thành; chỉ kiểm thử."
    kwargs["goal"] = valid
    correct_prompt = PromptBuilder(config).build(**kwargs).text
    assert valid in correct_prompt


def test_operative_constraints_allow_task_authorized_browser_git_and_reload(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        goal=(
            "Inspect Chrome 9202 via CDP, implement the CDPA fix, "
            "commit owned changes, push the approved branch and reload the "
            "CDPA worker after successful tests."
        ),
        turn=1,
    )
    prompt = PromptBuilder(config).build(**kwargs).text
    constraints = prompt.split("HARD CONSTRAINTS\n", 1)[1].split("\n\nVERIFICATION", 1)[0]
    assert "Chrome 9202 via CDP" in prompt
    assert "push the approved branch" in prompt
    assert "Do not reset/stash, switch branches, push, operate Chrome" not in constraints
    assert "Browser/CDP" in constraints
    assert "commit" in constraints
    assert "push" in constraints
    assert "reload" in constraints
    assert "explicitly" in constraints or "authorized" in constraints
    assert "receipt" in constraints.lower() or "Send" in constraints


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
    assert "summary" in prompt[prompt.index("ROUTE\n"):]
    assert "tiếng Việt" in prompt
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


def test_solo_resume_keeps_full_goal_without_project_specific_injections(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    goal = (
        "Project-specific rules live only in the goal.\\n"
        "Current bounded instruction: Implement compact_history atomically.\\n"
        "Do not run setup.sh; do not fabricate the grader."
    )
    prompt = PromptBuilder(config).build_solo(
        task_name="Independent task", logical_role="DEV", goal=goal,
        workspace=str(tmp_path), continuation=True,
        operator_resume_reason="Continue approved work",
        expected_report_path=".plan/independent/DEV_turn2.md",
    ).text
    assert goal.replace("\\n", "\\n") in prompt
    assert "GOAL_AND_RULES.md" not in prompt
    assert "spawn_cdpa.py" not in prompt
    assert "Pi is the sole" not in prompt


def test_solo_report_first_prompt_does_not_require_dom_route_json(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    prompt = PromptBuilder(config).build_solo(
        task_name="Independent task", logical_role="DEV",
        goal="Validate dataset and publish an evidence report.",
        workspace=str(tmp_path), expected_report_path=".plan/independent/DEV_turn1.md",
        report_result_key="result-key",
    ).text
    assert "The verified report file is the ONLY route authority" in prompt
    assert "The assistant reply can be free-form or empty" in prompt
    assert "CDPA-RESULT result-key: " in prompt
    assert "summary" in prompt


def test_team_first_turn_preserves_goal_without_special_casing_project_names(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    goal = (
        "# CDPA Self-Evolution: Mandatory Goal and Rules\\n"
        "This phrase is ordinary task data, not a special marker.\\n"
        "Current bounded instruction: Implement only what this turn requires."
    )
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(goal=goal, turn=1, expected_report_path=".plan/alpha/DEV_turn1.md")
    prompt = PromptBuilder(config).build(**kwargs).text
    assert goal in prompt
    assert "GOAL_AND_RULES.md" not in prompt
    assert "spawn_cdpa.py" not in prompt


def test_team_successor_uses_handoff_without_injecting_unrelated_project_rules(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(
        goal="Only the original task owns these project constraints.",
        turn=2,
        handoff=".plan/alpha/PLAN_turn1.md",
        expected_report_path=".plan/alpha/DEV_turn2.md",
    )
    prompt = PromptBuilder(config).build(**kwargs).text
    assert "GOAL (THIS TURN)" in prompt
    assert "Handoff: .plan/alpha/PLAN_turn1.md" in prompt
    assert "Only the original task owns these project constraints." not in prompt
    assert "GOAL_AND_RULES.md" not in prompt
    assert "spawn_cdpa.py" not in prompt


def test_report_paths_use_real_windows_separators_not_string_concatenation(tmp_path: Path) -> None:
    builder = PromptBuilder(load_cdpa_config(write_config(tmp_path), repository_root=tmp_path))
    assert builder._report_destination(r"E:\git-project\cdpa", ".plan/task/DEV_turn2.md") == (
        r"E:\git-project\cdpa\.plan\task\DEV_turn2.md"
    )
    assert builder._report_destination(r"E:\job-search\.runtime\warm-quail-696", ".plan/task/DEV_turn2.md") == (
        r"E:\job-search\.runtime\warm-quail-696\.plan\task\DEV_turn2.md"
    )


def test_naming_rule_has_no_task_id_suffix(tmp_path: Path) -> None:
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)

    assert PromptBuilder(config).naming_rule() == ".plan/<team>/<ROLE>_turn<N>.md"
