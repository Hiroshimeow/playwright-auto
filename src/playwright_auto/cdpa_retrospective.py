"""Post-completion PLAN retrospective and periodic selective CDPA evolution."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence

from .cdpa_independent import is_independent_task
from .cdpa_safety import sanitize_text
from .file_lock import exclusive_file_lock

DEFAULT_FEEDBACK_REPORT_REL = ".plan/cdpa-improvement-feedback.md"
DEFAULT_EVOLUTION_TEAM_BASE = "cdpa-self-evolution"
DEFAULT_EVOLUTION_INTERVAL_MINUTES = 180.0
RETROSPECTIVE_TIMEOUT_SECONDS = 300.0
RETROSPECTIVE_CANDIDATE_STABLE_SECONDS = 1.0

_STATUS_NO_ISSUES_RE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*|`)?Status(?:\*\*|`)?\s*:\s*`?NO_ISSUES\b`?"
)
_STATUS_ISSUES_FOUND_RE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*|`)?Status(?:\*\*|`)?\s*:\s*`?ISSUES_FOUND\b`?"
)
_FEEDBACK_SECTION_RE = re.compile(
    r"(?ms)^##\s+\[[^\]]+\]\s+Team:\s*`([^`]*)`\s*\(`([^`]+)`\)\s*\r?\n"
    r"(?:(?!^##\s+\[).)*?"
    r"^-\s+\*\*Feedback-Status:\*\*\s*`([A-Z_]+)`[^\r\n]*\r?\n"
    r"(.*?)(?=^##\s+\[|\Z)"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def is_retrospective_eligible(state: Mapping[str, Any]) -> bool:
    """Return True when a finished Team Task should ask PLAN for feedback."""
    if is_independent_task(state):
        return False
    if str(state.get("workflow_mode") or "team").strip().lower() != "team":
        return False
    options = state.get("options") if isinstance(state.get("options"), Mapping) else {}
    if options.get("retrospective_opt_out") is True:
        return False
    roles = state.get("roles") if isinstance(state.get("roles"), Mapping) else {}
    plan_record = roles.get("PLAN") if isinstance(roles.get("PLAN"), Mapping) else None
    if not plan_record:
        return False
    if str(plan_record.get("status") or "").lower() == "unallocated":
        return False
    return bool(plan_record.get("page_id") or plan_record.get("page_url"))


def retrospective_in_progress(state: Mapping[str, Any]) -> bool:
    retro = state.get("retrospective")
    if not isinstance(retro, Mapping):
        return False
    return str(retro.get("status") or "").lower() in {"pending", "waiting"}


def initial_retrospective_state(
    state: Mapping[str, Any],
    *,
    feedback_report_path: Path,
    now: str,
) -> dict[str, Any]:
    task_id = str(state["task_id"])
    manifest_dir = Path(str(state["manifest_path"])).resolve().parent
    return {
        "status": "pending",
        "request_id": f"{task_id}-retro",
        "ledger_path": str((manifest_dir / "retrospective_requests.json").resolve()),
        "created_at": now,
        "sent_at": None,
        "completed_at": None,
        "receipt": None,
        "candidate_fingerprint": "",
        "candidate_since": None,
        "report_path": None,
        "central_report_path": str(feedback_report_path),
        "outcome": None,
        "error": None,
    }


def build_retrospective_prompt(state: Mapping[str, Any]) -> str:
    team = str(state.get("team") or "")
    task_id = str(state.get("task_id") or "")
    repository = str(state.get("repository") or "")
    return (
        "CDPA_POST_TASK_RETROSPECTIVE\n\n"
        f"Team task `{team}` (`{task_id}`, repository `{repository}`) is now DONE.\n"
        "Before closing this session, reflect briefly on real operational issues you or "
        "the workflow encountered while using **MCP device** or **CDPA** during this task:\n"
        "- Were there any bugs, reliability friction, delays, missing tools, or workflow rough edges?\n"
        "- Only report concrete issues actually observed in this session (do not invent hypothetical issues).\n\n"
        "Reply concisely using this format:\n"
        "- `Status: NO_ISSUES` if everything ran smoothly with nothing actionable to fix.\n"
        "- Or `Status: ISSUES_FOUND` followed by bullet items each listing:\n"
        "  - **Component:** `CDPA` | `MCP-Device` | `Workflow`\n"
        "  - **Problem & Evidence:** what failed or caused friction and why\n"
        "  - **Suggested Improvement:** small, concrete, selective improvement\n\n"
        "Do not emit a workflow route JSON for this retrospective message."
    )


def classify_retrospective_response(text: str) -> tuple[str, str]:
    body = sanitize_text(str(text or "").strip(), max_chars=20_000)
    if not body:
        return "NO_ISSUES", "Status: NO_ISSUES\n"
    if _STATUS_NO_ISSUES_RE.search(body) and not _STATUS_ISSUES_FOUND_RE.search(body):
        return "NO_ISSUES", body
    return "ISSUES_FOUND", body


def central_feedback_lock_path(central_report_path: Path) -> Path:
    return central_report_path.parent / f".{central_report_path.name}.lock"


def _ensure_central_header(existing: str) -> str:
    if existing.strip():
        return existing
    return (
        "# CDPA Improvement Feedback Log\n\n"
        "Aggregated post-completion PLAN retrospective findings from completed CDPA teams.\n"
        "Periodic selective evolution evaluates `PENDING` entries and updates `Feedback-Status` "
        "to `APPLIED`, `DEFERRED`, or `REJECTED`.\n\n"
    )


def record_retrospective_feedback(
    state: Mapping[str, Any],
    *,
    response_text: str,
    plans_root: Path,
    central_report_path: Path,
    now: str,
) -> tuple[Path, str]:
    """Persist per-task retrospective markdown and append actionable feedback centrally."""
    team = str(state["team"])
    task_id = str(state["task_id"])
    repository = str(state.get("repository") or "")
    outcome, body = classify_retrospective_response(response_text)

    task_report_path = (plans_root / team / f"{team}-plan-retrospective-{task_id}.md").resolve()
    task_doc = (
        f"# Plan Post-Task Retrospective — {team}\n\n"
        f"- **Task ID:** `{task_id}`\n"
        f"- **Repository:** `{repository}`\n"
        f"- **Completed At:** `{now}`\n"
        f"- **Outcome:** `{outcome}`\n\n"
        f"{body.rstrip()}\n"
    )
    _write_text_atomic(task_report_path, task_doc)

    if outcome == "ISSUES_FOUND":
        with exclusive_file_lock(central_feedback_lock_path(central_report_path)):
            existing = (
                central_report_path.read_text(encoding="utf-8", errors="replace")
                if central_report_path.exists()
                else ""
            )
            already_recorded = any(
                match.group(2).strip() == task_id
                for match in _FEEDBACK_SECTION_RE.finditer(existing)
            )
            if not already_recorded:
                header = _ensure_central_header(existing)
                if not header.endswith("\n\n"):
                    header = header.rstrip("\n") + "\n\n"
                entry = (
                    f"## [{now}] Team: `{team}` (`{task_id}`)\n"
                    f"- **Repository:** `{repository}`\n"
                    f"- **Per-task report:** `{task_report_path}`\n"
                    f"- **Feedback-Status:** `PENDING`\n\n"
                    f"{body.rstrip()}\n\n---\n\n"
                )
                _write_text_atomic(central_report_path, header + entry)

    return task_report_path, outcome


def pending_feedback_entries(central_report_path: Path) -> list[dict[str, str]]:
    """Return all PENDING feedback items from the centralized feedback markdown file."""
    if not central_report_path.is_file():
        return []
    text = central_report_path.read_text(encoding="utf-8", errors="replace")
    pending: list[dict[str, str]] = []
    for match in _FEEDBACK_SECTION_RE.finditer(text):
        team, task_id, status, body = match.groups()
        if status.strip().upper() != "PENDING":
            continue
        pending.append(
            {
                "team": team.strip(),
                "task_id": task_id.strip(),
                "status": "PENDING",
                "body": body.strip(),
            }
        )
    return pending


def evolution_state_path(repository_root: Path) -> Path:
    return (repository_root / ".runtime" / "cdpa-evolution-state.json").resolve()


def _read_evolution_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def has_active_evolution_task(tasks: Iterable[Mapping[str, Any]]) -> bool:
    for task in tasks:
        if is_independent_task(task):
            continue
        team_base = str(task.get("team_base") or task.get("team") or "")
        if (
            team_base != DEFAULT_EVOLUTION_TEAM_BASE
            and not team_base.startswith(f"{DEFAULT_EVOLUTION_TEAM_BASE}-")
        ):
            continue
        if str(task.get("status") or "").upper() not in {"DONE", "STOPPED", "CANCELED"}:
            return True
    return False


def build_self_evolution_task_prompt(
    *,
    repository_root: Path,
    central_report_path: Path,
    pending_entries: Sequence[Mapping[str, str]] | list[Mapping[str, str]],
) -> str:
    pending_ids = ", ".join(f"`{item['task_id']}`" for item in pending_entries[:20])
    return (
        "CDPA SELECTIVE SELF-EVOLUTION CYCLE\n\n"
        f"Target repository: `{repository_root}`\n"
        f"Centralized improvement feedback file: `{central_report_path}`\n"
        f"Pending feedback items ({len(pending_entries)}): {pending_ids}\n\n"
        "Instructions:\n"
        f"1. Read `{repository_root / '.agents' / 'rules' / 'project.md'}`, `{repository_root / 'PROBLEM.md'}`, "
        f"and the `PENDING` entries in `{central_report_path}`.\n"
        "2. Evaluate each `PENDING` entry selectively and critically:\n"
        "   - Reject duplicates, already-resolved items, speculative abstractions, or low-value churn (`HCU-ARCH-001`).\n"
        "   - If an entry points to an external repo (e.g., MCP device outside this repository) that cannot be changed safely here, "
        "record its status accurately without mutating external repositories unless authorized.\n"
        "   - Select only high-value, concrete, evidence-backed improvements inside CDPA.\n"
        "3. Update each evaluated entry's `- **Feedback-Status:** `PENDING`` line in "
        f"`{central_report_path}` to `APPLIED`, `DEFERRED`, or `REJECTED` with a concise 1-line note.\n"
        "4. Implement the selected CDPA improvements cleanly, add focused pytest regressions, run tests + `git diff --check`, "
        "and complete independent REVIEW and TEST before closing DONE.\n"
    )


def maybe_schedule_periodic_self_evolution(
    *,
    config: Any,
    store: Any,
    existing_tasks: Iterable[Mapping[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Create at most one bounded selective self-evolution TeamTask when due and pending feedback exists."""
    if not getattr(config, "evolution_enabled", False):
        return None
    central_path = Path(config.retrospective_feedback_path)
    pending = pending_feedback_entries(central_path)
    if not pending:
        return None
    tasks_list = list(existing_tasks)
    if has_active_evolution_task(tasks_list):
        return None

    current = now or datetime.now(timezone.utc)
    interval_seconds = float(getattr(config, "evolution_interval_minutes", DEFAULT_EVOLUTION_INTERVAL_MINUTES)) * 60.0
    state_file = evolution_state_path(config.repository_root)
    with exclusive_file_lock(state_file.with_suffix(".lock")):
        evo_state = _read_evolution_state(state_file)
        last_at = _parse_iso(evo_state.get("last_triggered_at"))
        if last_at is not None and (current - last_at).total_seconds() < interval_seconds:
            return None
        prompt = build_self_evolution_task_prompt(
            repository_root=config.repository_root,
            central_report_path=central_path,
            pending_entries=pending,
        )
        raw_endpoint = getattr(config, "evolution_browser_endpoint_id", None) or None
        endpoint_id = None
        if raw_endpoint is not None:
            endpoints = getattr(store, "endpoints", None)
            if endpoints is not None:
                try:
                    endpoint_id = str(endpoints.resolve(str(raw_endpoint))["endpoint_id"])
                except Exception:
                    return None
            else:
                endpoint_id = str(raw_endpoint)
        created = store.create_task(
            prompt,
            requested_team=DEFAULT_EVOLUTION_TEAM_BASE,
            roles=("PLAN", "DEV", "REVIEW", "TEST"),
            repository=config.repository_root,
            browser_endpoint_id=endpoint_id,
            retrospective_opt_out=True,
        )
        _write_text_atomic(
            state_file,
            json.dumps(
                {
                    "last_triggered_at": current.isoformat(),
                    "last_task_id": created["task_id"],
                    "last_team": created["team"],
                    "pending_feedback_count": len(pending),
                    "pending_task_ids": [item["task_id"] for item in pending],
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        return created
