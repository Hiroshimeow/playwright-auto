from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
from queue import Empty

import pytest

from playwright_auto import cdpa_learning
from playwright_auto.cdpa_learning import LearningEditError, update_learning


BASELINE = """# LEARNING.md

Reusable lessons.

## Browser and tab ownership

- Reopen the saved conversation before resuming.

## Dashboard and operations

- Preserve scroll context during polling.
"""


def _repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "LEARNING.md").write_text(BASELINE, encoding="utf-8")
    return root


def _paused_update(
    repository: str,
    ready,
    release,
    result,
) -> None:
    original_replace = cdpa_learning.os.replace

    def paused_replace(source, target) -> None:
        ready.put("before_replace")
        release.get(timeout=10)
        original_replace(source, target)

    cdpa_learning.os.replace = paused_replace
    try:
        evidence = update_learning(
            repository,
            disposition="REVISED",
            old_text="- Reopen the saved conversation before resuming.",
            new_text="- Reopen the exact saved conversation before resuming.",
        )
        result.put(("ok", evidence.disposition))
    except BaseException as exc:  # pragma: no cover - child-process diagnostics
        result.put(("error", f"{type(exc).__name__}: {exc}"))


def _normal_update(repository: str, result) -> None:
    try:
        evidence = update_learning(
            repository,
            disposition="REVISED",
            old_text="- Preserve scroll context during polling.",
            new_text="- Preserve text selection and scroll context during polling.",
        )
        result.put(("ok", evidence.disposition))
    except BaseException as exc:  # pragma: no cover - child-process diagnostics
        result.put(("error", f"{type(exc).__name__}: {exc}"))


def test_exact_target_change_is_rejected_without_mutation(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    learning = root / "LEARNING.md"
    changed = BASELINE.replace(
        "- Reopen the saved conversation before resuming.",
        "- Reopen only after accepted-send ownership is verified.",
    )
    learning.write_text(changed, encoding="utf-8")

    with pytest.raises(LearningEditError, match="exact target"):
        update_learning(
            root,
            disposition="REVISED",
            old_text="- Reopen the saved conversation before resuming.",
            new_text="- Reopen the exact saved conversation before resuming.",
        )

    assert learning.read_text(encoding="utf-8") == changed






def test_bullet_edit_cannot_inject_another_lesson_or_section(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    learning = root / "LEARNING.md"
    before = learning.read_text(encoding="utf-8")

    with pytest.raises(LearningEditError, match="one top-level bullet"):
        update_learning(
            root,
            disposition="REVISED",
            old_text="- Preserve scroll context during polling.",
            new_text=(
                "- Preserve text selection and scroll context during polling.\n\n"
                "## Injected unrelated section\n\n"
                "- Add an unrelated lesson."
            ),
        )

    assert learning.read_text(encoding="utf-8") == before
















def test_duplicate_or_sensitive_lesson_is_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path)
    learning = root / "LEARNING.md"
    before = learning.read_text(encoding="utf-8")

    with pytest.raises(LearningEditError, match="duplicate"):
        update_learning(
            root,
            disposition="ADDED",
            old_text="## Dashboard and operations",
            new_text=(
                "## Dashboard and operations\n\n"
                "- Preserve scroll context during polling."
            ),
        )
    assert learning.read_text(encoding="utf-8") == before

    with pytest.raises(LearningEditError, match="sensitive or transient"):
        update_learning(
            root,
            disposition="REVISED",
            old_text="- Preserve scroll context during polling.",
            new_text=(
                "- Read token=secret-value from /home/user/repo for "
                "cdpa-idem-deadbeef."
            ),
        )
    assert learning.read_text(encoding="utf-8") == before












def test_cli_applies_one_exact_edit_and_returns_json(tmp_path: Path, capsys) -> None:
    root = _repository(tmp_path)
    request = {
        "disposition": "REVISED",
        "old_text": "- Preserve scroll context during polling.",
        "new_text": "- Preserve text selection and scroll context during polling.",
    }

    exit_code = cdpa_learning.main(
        ["--repository", str(root)],
        input_text=json.dumps(request),
    )

    assert exit_code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["disposition"] == "REVISED"
    assert output["path"] == "LEARNING.md"
    assert output["size"] == (root / "LEARNING.md").stat().st_size
    assert len(output["sha256"]) == 64


def test_concurrent_guarded_edits_preserve_both_changes(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    context = multiprocessing.get_context("fork" if os.name != "nt" else "spawn")
    ready = context.Queue()
    release = context.Queue()
    result = context.Queue()
    first = context.Process(
        target=_paused_update,
        args=(str(root), ready, release, result),
    )
    second = context.Process(target=_normal_update, args=(str(root), result))

    first.start()
    assert ready.get(timeout=10) == "before_replace"
    second.start()
    release.put("continue")
    first.join(timeout=10)
    second.join(timeout=10)

    assert first.exitcode == 0
    assert second.exitcode == 0
    outcomes = sorted(result.get(timeout=10) for _ in range(2))
    assert outcomes == [("ok", "REVISED"), ("ok", "REVISED")]
    learning = (root / "LEARNING.md").read_text(encoding="utf-8")
    assert "- Reopen the exact saved conversation before resuming." in learning
    assert "- Preserve text selection and scroll context during polling." in learning


def test_oversized_lesson_is_rejected_without_mutation(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    learning = root / "LEARNING.md"
    before = learning.read_text(encoding="utf-8")

    with pytest.raises(LearningEditError, match="bounded edit size"):
        update_learning(
            root,
            disposition="REVISED",
            old_text="- Preserve scroll context during polling.",
            new_text="- " + ("x" * 8_100),
        )

    assert learning.read_text(encoding="utf-8") == before


def test_final_plan_contract_requires_current_acceptance_without_extra_learning_gate() -> None:
    # The v11 PLAN prompt no longer adds a separate post-DONE model pass.
    prompt_paths = (
        Path("prompts/cdpa/PLAN.md"),
        Path("src/playwright_auto/cdpa_defaults/prompts/cdpa/PLAN.md"),
    )
    texts = [path.read_text(encoding="utf-8") for path in prompt_paths]
    assert texts[0] == texts[1]
    for prompt in texts:
        assert "Route implementation or repair to DEV" in prompt
        assert "all required acceptance, and artifacts are verified" in prompt
        assert "no known in-scope failure remaining" in prompt
        assert "Use DONE only as the authorized closing_role" in prompt
        assert "post-DONE model pass" not in prompt


def test_learning_signals_normalize_durable_stall_prompt_budget_and_cross_endpoint():
    stall = cdpa_learning.normalize_learning_signal(
        "stall", role="DEV", facts={"same_state_observations": 3, "progress_events": 0}
    )
    assert stall.kind == "stall"
    assert "durable no-progress" in stall.lesson
    with pytest.raises(LearningEditError, match="durable"):
        cdpa_learning.normalize_learning_signal(
            "stall", role="DEV", facts={"wall_clock_seconds": 900}
        )

    budget = cdpa_learning.normalize_learning_signal(
        "prompt_budget", role="PLAN", facts={"current_chars": 9200, "budget_chars": 10000}
    )
    assert "preserve required protocol" in budget.lesson

    sync = cdpa_learning.normalize_learning_signal(
        "cross_endpoint_sync", role="DEV", facts={"recovered": True}
    )
    assert "never replay Send" in sync.lesson
    assert "endpoint" in sync.lesson.lower()


def test_role_specific_learning_signal_sanitizes_and_deduplicates_through_existing_update(tmp_path: Path):
    root = _repository(tmp_path)
    signal = cdpa_learning.normalize_learning_signal(
        "role_lesson",
        role="DEV",
        facts={"lesson": "Verify selector semantics before activating a recovered locator."},
    )
    evidence = cdpa_learning.update_learning_signal(root, signal)
    assert evidence is not None
    text = (root / "LEARNING.md").read_text(encoding="utf-8")
    assert signal.lesson in text
    assert cdpa_learning.update_learning_signal(root, signal) is None

    with pytest.raises(LearningEditError, match="sensitive or transient"):
        cdpa_learning.normalize_learning_signal(
            "role_lesson",
            role="DEV",
            facts={"lesson": "Use C:\\secret\\task for cdpa-idem-deadbeef."},
        )


def test_incident_learning_signal_keeps_classification_without_transient_ids():
    signal = cdpa_learning.normalize_learning_signal(
        "incident", role="TEST", incident_class="browser_acquisition", facts={}
    )
    assert signal.incident_class == "browser_acquisition"
    assert "browser_acquisition" in signal.lesson


def test_runtime_facts_emit_all_learning_core_signals_through_existing_normalizer():
    signals = cdpa_learning.learning_signals_from_runtime_facts(
        {
            "role_lesson": "Keep recovery evidence separate from action authority.",
            "stall_detected": True,
            "same_state_observations": 4,
            "durable_progress_events": 0,
            "prompt_budget_pressure": True,
            "prompt_chars": 9000,
            "prompt_budget_chars": 10000,
            "cross_endpoint_recovery": True,
        },
        role="DEV",
        incident_class="selector_drift",
    )
    assert [signal.kind for signal in signals] == [
        "incident", "role_lesson", "stall", "prompt_budget", "cross_endpoint_sync"
    ]
    assert all("cdpa-idem" not in signal.lesson for signal in signals)
