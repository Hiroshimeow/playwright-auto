from pathlib import PureWindowsPath

from playwright_auto.cdpa_prompts import PromptBuilder
from test_cdpa_core import _prompt_kwargs, write_config
from playwright_auto.cdpa_config import load_cdpa_config


def test_nested_workspace_report_does_not_resolve_from_parent_git_root(tmp_path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    nested = tmp_path / "nested" / "workspace"
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(workspace=str(nested), expected_report_path=".plan/alpha/PLAN_turn1_task-1.md")
    prompt = PromptBuilder(config).build(**kwargs).text
    assert str(nested / ".plan/alpha/PLAN_turn1_task-1.md") in prompt
    assert f"Work dir: {nested}" in prompt


def test_remote_windows_workspace_report_is_unambiguous_on_any_worker_host(tmp_path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    kwargs = _prompt_kwargs(config, tmp_path)
    kwargs.update(workspace=r"E:\work\nested", expected_report_path=".plan/alpha/PLAN_turn1_task-1.md")
    prompt = PromptBuilder(config).build(**kwargs).text
    assert str(PureWindowsPath(r"E:\work\nested\.plan\alpha\PLAN_turn1_task-1.md")) in prompt


def test_normal_role_prompt_uses_readable_routes_not_machine_declared_aliases(tmp_path):
    import asyncio
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task, FakeActions

    _config, _store, state, worker = setup_task(tmp_path)
    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FakeActions()))

    prompt = hop["prompt"]
    assert "ROUTE_CONTRACT" not in prompt
    assert "declared_1" not in prompt
    assert "Choose the next role" in prompt
    assert "CDPA validates" in prompt


def test_report_repair_repeats_exact_workspace_destination(tmp_path):
    import asyncio
    from playwright_auto.cdpa_routes import expected_report_relative
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task, FakeActions

    config, _store, state, worker = setup_task(tmp_path)
    hop = _active_hop(state)
    path = expected_report_relative(repository_root=tmp_path, plans_root=config.plans_root,
        team=state["team"], physical_role=hop["physical_role"], turn=hop["turn"], task_id=state["task_id"])
    hop.update(kind="report_repair", locked_route="DONE", locked_handoff=path, validation_error="report missing")
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    absolute = str(tmp_path / path)
    assert hop["prompt"].count(absolute) == 1
    assert f"{path}/{path}" not in hop["prompt"]
    assert hop["prompt"].startswith("CDPA_REPORT_REPAIR — Reason: report missing")
    assert "FILESYSTEM_SCOPE:" not in hop["prompt"]
    assert "ROUTE_CONTRACT" not in hop["prompt"]
    assert hop["prompt"].count(f"Write the complete role report to exactly: {path}") == 1
    assert "Authorized endpoint tools:" not in hop["prompt"]
    assert "@mcp-thinkbook" not in hop["prompt"]
    assert len(hop["prompt"]) <= 1000


def test_route_repair_leads_with_role_and_validation_error_without_filesystem_scope_prefix(tmp_path):
    import asyncio
    from playwright_auto.cdpa_routes import expected_report_relative
    from playwright_auto.cdpa_worker import _active_hop
    from test_cdpa_worker import setup_task, FakeActions

    config, _store, state, worker = setup_task(tmp_path)
    hop = _active_hop(state)
    path = expected_report_relative(repository_root=tmp_path, plans_root=config.plans_root,
        team=state["team"], physical_role=hop["physical_role"], turn=hop["turn"], task_id=state["task_id"])
    hop.update(kind="route_repair", validation_error="response must contain only one route JSON object")
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    absolute = str(tmp_path / path)
    assert hop["prompt"].startswith(f"You are {hop['physical_role']} repairing the route response")
    assert "FILESYSTEM_SCOPE:" not in hop["prompt"]
    assert f"Destination: {absolute}" in hop["prompt"]
    assert "Validation error: response must contain only one route JSON object" in hop["prompt"]
