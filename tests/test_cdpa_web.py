from pathlib import Path

import pytest

from playwright_auto import cdpa_cli


def test_web_dispatches_without_submitting_task(monkeypatch):
    from playwright_auto import cdpa_web

    seen = []
    monkeypatch.setattr(cdpa_web, "main", lambda argv: seen.append(argv) or 0)
    assert cdpa_cli.main(["web", "--session", "task-1", "snapshot"]) == 0
    assert seen == [["--session", "task-1", "snapshot"]]


def test_snapshot_is_compact_and_isolated(tmp_path):
    from playwright_auto.cdpa_web import build_command

    command = build_command(
        Path("agent-browser"), "task-1", "snapshot", [], 8000, tmp_path / "config.json"
    )
    assert command[-3:] == ["snapshot", "-i", "-c"]
    assert command[command.index("--session") + 1] == "cdpa-web-task-1"
    assert command[command.index("--max-output") + 1] == "8000"
    assert "--content-boundaries" in command
    assert "--cdp" not in command
    assert "--auto-connect" not in command


@pytest.mark.parametrize(
    "session,operation,args",
    [
        ("../foreign", "snapshot", []),
        ("task", "open", ["file:///private"]),
        ("task", "open", ["javascript:alert(1)"]),
        ("task", "snapshot", ["--cdp", "9222"]),
        ("task", "eval", ["document.cookie"]),
        ("task", "click", ["--auto-connect"]),
        ("task", "fill", ["@e1", "--cdp=9222"]),
    ],
)
def test_rejects_unsafe_or_unsupported_arguments(tmp_path, session, operation, args):
    from playwright_auto.cdpa_web import build_command

    with pytest.raises(ValueError):
        build_command(Path("agent-browser"), session, operation, args, 8000, tmp_path / "config.json")


def test_read_and_diff_are_bounded(tmp_path):
    from playwright_auto.cdpa_web import build_command

    def make(operation, args):
        return build_command(Path("agent-browser"), "task", operation, args, 1024, tmp_path / "config.json")

    assert make("read", ["main"])[-3:] == ["get", "text", "main"]
    assert make("diff", [])[-2:] == ["diff", "snapshot"]


def test_environment_does_not_inherit_browser_profile_or_connection(tmp_path):
    from playwright_auto.cdpa_web import browser_environment

    env = browser_environment(
        {"PATH": "test", "AGENT_BROWSER_PROFILE": "shared", "AGENT_BROWSER_AUTO_CONNECT": "1",
         "AGENT_BROWSER_HOME": "foreign", "AGENT_BROWSER_SOCKET_DIR": "foreign"},
        tmp_path / "runtime", tmp_path / "package"
    )
    assert env["PATH"] == "test"
    assert "AGENT_BROWSER_PROFILE" not in env
    assert "AGENT_BROWSER_AUTO_CONNECT" not in env
    assert env["AGENT_BROWSER_HOME"] == str(tmp_path / "package")
    assert env["AGENT_BROWSER_SOCKET_DIR"] == str(tmp_path / "runtime")


def test_output_budget_is_enforced():
    from playwright_auto.cdpa_web import bounded_output

    result = bounded_output("\x1b[32m" + "x" * 2000 + "\x1b[0m", 256)
    assert len(result) <= 256
    assert "\x1b" not in result
    assert "truncated" in result.lower()
