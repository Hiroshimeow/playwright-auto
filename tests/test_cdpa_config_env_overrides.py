"""Environment-driven CDPA endpoint overrides (CDPA_CDP_URL / CDPA_EVOLUTION_BROWSER_ENDPOINT_ID)."""

from __future__ import annotations

import json
from pathlib import Path

from playwright_auto.cdpa_config import load_cdpa_config


def write_config(root: Path) -> Path:
    path = root / "cdpa.yaml"
    path.write_text(
        json.dumps(
            {
                "paths": {
                    "plans_root": ".plan",
                    "constructors": {
                        role: f"prompts/cdpa/{role}.md"
                        for role in ("PLAN", "DEV", "REVIEW", "TEST", "AUDIT")
                    },
                    "independent_rule": "prompts/cdpa/INDEPENDENT_RULE.md",
                    "response_guide": "prompts/cdpa/RESPONSE_GUIDE.md",
                },
                "roles": ["PLAN", "DEV", "REVIEW", "TEST", "AUDIT"],
                "dashboard": {"url": "http://127.0.0.1:9224", "port": 9224, "poll_seconds": 1},
                "browser": {"cdp_url": "http://127.0.0.1:9222", "workspace_timeout_seconds": 15},
                "route_repair": {"max_attempts": 3},
                "response": {"timeout_seconds": 7200, "refresh_after_seconds": 1200, "stable_ms": 1000, "poll_ms": 100},
                "independent_agents": {"seed_builtins": False, "idle_close_seconds": 60},
                "cleanup": {"terminal_idle_seconds": 3600},
                "worker": {"poll_seconds": 1},
                "retrospective": {
                    "enabled": True,
                    "evolution_enabled": True,
                    "evolution_browser_endpoint_id": "http://127.0.0.1:9202",
                },
                "delays": {"minimum_seconds": 1.0, "maximum_seconds": 1.5, "multipliers": {"send": 3}},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    for role in ("PLAN", "DEV", "REVIEW", "TEST", "AUDIT"):
        target = root / "prompts" / "cdpa" / f"{role}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# {role}\nConstructor for {role}.\n", encoding="utf-8")
    (root / "prompts" / "cdpa" / "INDEPENDENT_RULE.md").write_text(
        "INDEPENDENT_AGENT_OPERATING_RULE\nAct directly and use explicit completion controls.\n",
        encoding="utf-8",
    )
    (root / "prompts" / "cdpa" / "RESPONSE_GUIDE.md").write_text(
        "RESPONSE_GUIDE\nReport results plainly.\n", encoding="utf-8"
    )
    return path


def test_config_uses_file_endpoints_without_env_overrides(tmp_path: Path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    assert config.cdp_url == "http://127.0.0.1:9222"
    assert config.evolution_browser_endpoint_id == "http://127.0.0.1:9202"
    assert config.browser_endpoints[0]["cdp_url"] == "http://127.0.0.1:9222"


def test_cdp_url_env_override_replaces_browser_endpoint_and_seed(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("CDPA_CDP_URL", "http://127.0.0.1:9333")
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    assert config.cdp_url == "http://127.0.0.1:9333"
    # The seeded legacy endpoint must follow the override so config.cdp_url and
    # the endpoint registry never disagree.
    assert config.browser_endpoints[0]["cdp_url"] == "http://127.0.0.1:9333"


def test_evolution_endpoint_env_override_replaces_file_binding(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("CDPA_EVOLUTION_BROWSER_ENDPOINT_ID", "http://127.0.0.1:9333")
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    assert config.evolution_browser_endpoint_id == "http://127.0.0.1:9333"


def test_blank_env_overrides_fall_back_to_file_values(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CDPA_CDP_URL", "  ")
    monkeypatch.setenv("CDPA_EVOLUTION_BROWSER_ENDPOINT_ID", "")
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    assert config.cdp_url == "http://127.0.0.1:9222"
    assert config.evolution_browser_endpoint_id == "http://127.0.0.1:9202"
