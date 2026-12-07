"""Regression guard for FJP SOLO DEV no-fake-PAUSE route policy."""

from pathlib import Path


def test_dev_prompt_mirror_prevents_internal_pause():
    local = Path("prompts/cdpa/DEV.md").read_text(encoding="utf-8")
    packaged = Path("src/playwright_auto/cdpa_defaults/prompts/cdpa/DEV.md").read_text(encoding="utf-8")
    assert local == packaged
    assert len(local.split()) <= 280
    for phrase in (
        "specific external or manual prerequisite needing HUMAN action",
        "Missing TODO, report, commit",
        "report-only repair lock or internal dependency is NEVER PAUSE",
        "operator Resume opens a NEW substantive turn",
        "one checkpoint Git commit per W",
        "SOLO DONE certifies bounded work and reports, NOT global acceptance",
        "Do not require SOLO to spawn teams",
        "Never replay accepted/ambiguous Send",
    ):
        assert phrase in local
