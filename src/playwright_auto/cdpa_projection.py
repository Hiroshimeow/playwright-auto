from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .cdpa_commands import workflow_control_matrix
from .cdpa_config import CDPA_ROLES, declared_repository_from_task, remote_repository_from_task
from .cdpa_dependencies import dependency_parent_ids, dependency_readiness
from .cdpa_independent import independent_tags, is_independent_task
from .cdpa_materials import task_context_materials
from .cdpa_runtime_registry import REPORT_RECHECK_PENDING_MESSAGE, held_report_check
from .cdpa_safety import sanitize_text, sanitize_value
from .cdpa_team import (
    dispatch_order_key,
    exact_team_ready_waiters,
    exact_team_reuse_eligible,
    exact_team_waiter_order_key,
    is_active_team_owner,
    is_team_availability_barrier,
)

TERMINAL = frozenset({"DONE", "STOPPED"})
PUBLIC_ROLES = frozenset({"PLAN", "DEV", "TEST", "REVIEW", "AUDIT", "AGENT"})
_PUBLIC_URL = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_ABSOLUTE_PATH = re.compile(
    r"(?:/(?:[^/\s'\"\\]+)){2,}|[A-Za-z]:\\(?:[^\s'\"\\]+\\)+[^\s'\"\\]*"
)


def _public_text(value: object, *, max_chars: int | None) -> str:
    raw = str(value or "")
    text = sanitize_text(raw, max_chars=max_chars or max(1, len(raw)))
    urls: list[str] = []

    def protect_url(match: re.Match[str]) -> str:
        urls.append(match.group(0))
        return f"__CDPA_PUBLIC_URL_{len(urls) - 1}__"

    text = _PUBLIC_URL.sub(protect_url, text)
    text = _ABSOLUTE_PATH.sub("[PRIVATE_PATH]", text)
    for index, url in enumerate(urls):
        text = text.replace(f"__CDPA_PUBLIC_URL_{index}__", url)
    return text


def _public_role(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    upper = text.upper()
    if upper in PUBLIC_ROLES:
        return upper
    tail = re.split(r"[-_:]", text)[-1].upper()
    return tail if tail in PUBLIC_ROLES else None


def _public_chat_url(value: object) -> str | None:
    parsed = urlsplit(str(value or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in {"chatgpt.com", "www.chatgpt.com"}:
        return None
    return urlunsplit(("https", "chatgpt.com", parsed.path or "/", "", ""))


_PRIVATE_IDENTITY_KEYS = frozenset(
    {
        "accepted_user_message_id",
        "accepted_user_turn_id",
        "active_request_id",
        "binding_page_id",
        "conversation_id",
        "conversation_url",
        "page_id",
        "page_url",
        "request_id",
        "terminal_assistant_message_id",
        "user_message_id",
        "user_turn_id",
    }
)

_PRIVATE_PUBLIC_KEYS = frozenset(
    {
        "active_request_id",
        "conversation_id",
        "conversation_url",
        "control_repository",
        "cwd",
        "handoff_sha256",
        "ledger_path",
        "manifest_path",
        "page_id",
        "page_url",
        "prompt",
        "prompt_sha256",
        "receipt",
        "receipt_sha256",
        "report_path",
        "repository",
        "request_id",
        "response",
        "response_sha256",
        "root",
        "system_prompt",
        "terminal_assistant_message_id",
        "user_message_id",
        "user_turn_id",
        "workspace",
    }
)


def _public_value(value: object) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _public_value(item)
            for key, item in value.items()
            if str(key).casefold() not in _PRIVATE_PUBLIC_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_public_value(item) for item in value]
    if isinstance(value, str):
        return _public_text(value, max_chars=4000)
    return sanitize_value(value)


def _private_identity_values(value: object) -> tuple[str, ...]:
    identities: set[str] = set()

    def collect(item: object) -> None:
        if isinstance(item, Mapping):
            for key, child in item.items():
                if str(key).casefold() in _PRIVATE_IDENTITY_KEYS and isinstance(child, str):
                    identity = child.strip()
                    if len(identity) >= 8:
                        identities.add(identity)
                collect(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                collect(child)

    collect(value)
    return tuple(sorted(identities, key=len, reverse=True))


def _redact_private_identities(value: object, identities: Sequence[str]) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            public_key = str(key)
            if public_key == "chat_url":
                result[public_key] = _public_chat_url(item)
            else:
                result[public_key] = _redact_private_identities(item, identities)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact_private_identities(item, identities) for item in value]
    if isinstance(value, str):
        for identity in identities:
            value = value.replace(identity, "[PRIVATE_IDENTITY]")
    return value


def _public_handoff(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return Path(text.replace("\\", "/")).name or None


def _public_hop(hop: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "hop_id": hop.get("hop_id"),
        "kind": str(hop.get("kind") or "normal"),
        "state": str(hop.get("state") or ""),
        "logical_role": _public_role(hop.get("target_role") or hop.get("physical_role")),
        "physical_role": hop.get("physical_role"),
        "source_role": _public_role(hop.get("source_role")),
        "route": _public_role(hop.get("route")),
        "summary": _public_text(hop.get("route_summary"), max_chars=400) or None,
        "turn": hop.get("turn"),
        "input": _public_text(hop.get("prompt"), max_chars=None),
        "handoff": _public_handoff(hop.get("handoff")),
        "expected_report": _public_handoff(hop.get("expected_report_path")),
    }


def _role_inputs(raw: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    latest: dict[str, dict[str, Any]] = {}
    active_hop_id = raw.get("active_hop_id")
    active: dict[str, Any] | None = None
    for hop in raw.get("hops") or []:
        if not isinstance(hop, Mapping):
            continue
        public = _public_hop(hop)
        role = public.get("logical_role")
        if role and (public.get("input") or public.get("handoff")):
            previous = latest.get(role)
            current_order = (int(public.get("turn") or 0), int(public.get("hop_id") or 0))
            previous_order = (
                int((previous or {}).get("turn") or 0),
                int((previous or {}).get("hop_id") or 0),
            )
            if previous is None or current_order >= previous_order:
                latest[role] = public
        if hop.get("hop_id") == active_hop_id:
            active = public
    return latest, active


@dataclass(frozen=True)
class TaskProjection:
    task_id: str
    team: str
    status: str
    surface: str
    active_role: str | None
    updated_at: str
    summary: dict[str, Any]
    detail: dict[str, Any]
    private: dict[str, Any]


def _endpoint_id(value: object) -> str | None:
    return str(value or "").strip() or None


def task_lookup_endpoints(raw: Mapping[str, Any]) -> frozenset[str]:
    """Endpoint ids _roles() checks against endpoint_connected for this task.

    The single reader of endpoint_connected is _roles(): for every role it uses
    the role's endpoint, else the task's endpoint. A change of
    endpoint_connected for an endpoint outside this set cannot change the
    task's projection.
    """
    source = raw.get("roles") if isinstance(raw.get("roles"), Mapping) else {}
    task_endpoint = _endpoint_id(raw.get("browser_endpoint_id"))
    return frozenset(
        endpoint
        for value in source.values()
        if isinstance(value, Mapping)
        for endpoint in [_endpoint_id(value.get("browser_endpoint_id")) or task_endpoint]
        if endpoint is not None
    )


def _role_page_lookup(
    browser_pages: Sequence[Mapping[str, Any]],
) -> tuple[dict[tuple[str | None, str], Mapping[str, Any]], dict[str, list[Mapping[str, Any]]]]:
    pages: dict[tuple[str | None, str], Mapping[str, Any]] = {}
    candidates: dict[str, list[Mapping[str, Any]]] = {}
    for page in browser_pages:
        page_key = str(page.get("page_id") or "").strip()
        if not page_key:
            continue
        endpoint_key = str(page.get("endpoint_id") or "").strip() or None
        pages[(endpoint_key, page_key)] = page
        candidates.setdefault(page_key, []).append(page)
    return pages, candidates


def _role_browser_inputs(
    raw: Mapping[str, Any],
    pages: Mapping[tuple[str | None, str], Mapping[str, Any]],
    candidates: Mapping[str, list[Mapping[str, Any]]],
    browser_connected: bool | None,
    endpoint_connected: Mapping[str, bool] | None,
) -> Iterator[tuple[str, Mapping[str, Any], str | None, Mapping[str, Any], bool | None]]:
    source = raw.get("roles") if isinstance(raw.get("roles"), Mapping) else {}
    task_endpoint = _endpoint_id(raw.get("browser_endpoint_id"))
    for logical_role, value in source.items():
        if not isinstance(value, Mapping):
            continue
        page_id = str(value.get("page_id") or "") or None
        role_endpoint = _endpoint_id(value.get("browser_endpoint_id"))
        lookup_endpoint = role_endpoint or task_endpoint
        page = None
        if page_id:
            page = pages.get((lookup_endpoint, page_id))
            if page is None and lookup_endpoint is not None and endpoint_connected is None:
                page = pages.get((None, page_id))
            if page is None and lookup_endpoint is None and len(candidates.get(page_id, ())) == 1:
                page = candidates[page_id][0]
        page = page or {}
        endpoint_observed = lookup_endpoint is not None and endpoint_connected is not None
        if endpoint_observed and lookup_endpoint not in endpoint_connected:
            online: bool | None = None
        elif endpoint_observed and not endpoint_connected[lookup_endpoint]:
            online = None
        elif endpoint_observed:
            online = bool(page.get("online"))
        elif browser_connected is False:
            online = None
        elif browser_connected is True:
            online = bool(page.get("online"))
        else:
            online = bool(page.get("online", value.get("online")))
        yield logical_role, value, role_endpoint, page, online


def projection_browser_key(
    browser: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    *,
    availability_only: bool = False,
) -> tuple[Any, ...]:
    """Browser inputs of command rows or of the dashboard's offline Resume action."""
    connected = browser.get("connected")
    if availability_only and connected is not True:
        return (False,)
    pages, candidates = _role_page_lookup(browser.get("pages", ()))
    endpoints = None if availability_only else browser.get("endpoint_connected")
    roles = (
        role for task in tasks
        for role in _role_browser_inputs(task, pages, candidates, connected, endpoints)
    )
    if availability_only:
        return connected, tuple(online for _, _, _, _, online in roles)
    return connected, tuple(
        (online, _public_chat_url(page.get("url") or value.get("page_url")))
        for _, value, _, page, online in roles
    )


def _roles(
    raw: Mapping[str, Any],
    browser_pages: Sequence[Mapping[str, Any]],
    browser_connected: bool | None,
    endpoint_connected: Mapping[str, bool] | None = None,
) -> list[dict[str, Any]]:
    pages, candidates = _role_page_lookup(browser_pages)
    result: list[dict[str, Any]] = []
    for logical_role, value, role_endpoint, page, online in _role_browser_inputs(
        raw, pages, candidates, browser_connected, endpoint_connected,
    ):
        result.append(
            {
                "logical_role": str(logical_role),
                "physical_role": str(value.get("physical_role") or logical_role),
                "browser_endpoint_id": role_endpoint,
                "last_endpoint_id": str(value.get("last_endpoint_id") or "").strip() or None,
                "status": str(value.get("status") or "unknown"),
                "slot_state": str(value.get("slot_state") or "materialized"),
                "materialized_at": value.get("materialized_at"),
                "turn": int(value.get("turn") or 0),
                "online": online,
                "chat_url": _public_chat_url(
                    page.get("url") or value.get("page_url")
                ),
                "last_error": sanitize_text(value.get("last_error"), max_chars=500) or None,
                "last_activity_at": value.get("last_activity_at"),
            }
        )
    return result


def _timeline(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for field, level in (
        ("route_timeline", "ROUTE"),
        ("dependency_events", "DEPENDENCY"),
        ("queue_events", "QUEUE"),
        ("control_events", "CONTROL"),
    ):
        for index, event in enumerate(raw.get(field) or []):
            if not isinstance(event, Mapping):
                continue
            kind = str(event.get("kind") or event.get("event") or level.casefold())
            source = _public_role(event.get("source_role"))
            destination = _public_role(event.get("route") or event.get("target_role"))
            if level == "ROUTE" and source and destination:
                message = f"{source} → {destination}"
            elif level == "ROUTE" and destination:
                message = f"Route → {destination}"
            elif level == "CONTROL":
                message = _public_text(
                    f"{kind.replace('_', ' ')}: {event.get('result') or event.get('route') or 'recorded'}",
                    max_chars=1000,
                )
            else:
                message = _public_text(
                    event.get("message") or event.get("reason") or event.get("error") or kind.replace("_", " "),
                    max_chars=1000,
                )
            if level == "ROUTE" and event.get("summary"):
                message += " · " + _public_text(event["summary"], max_chars=400)
            items.append(
                {
                    "key": f"{field}:{index}",
                    "at": str(event.get("at") or event.get("updated_at") or event.get("created_at") or ""),
                    "level": level,
                    "kind": kind,
                    "status": str(event.get("status") or ""),
                    "message": message,
                    "source_role": source,
                    "route": destination,
                    "hop_id": event.get("hop_id") or event.get("new_hop_id"),
                }
            )
    for index, error in enumerate(raw.get("errors") or []):
        if isinstance(error, Mapping):
            at = str(error.get("at") or "")
            message = error.get("error") or error.get("message")
            kind = str(error.get("kind") or error.get("code") or "error")
        else:
            at = ""
            message = error
            kind = "error"
        items.append(
            {
                "key": f"error:{index}",
                "at": at,
                "level": "ERROR",
                "kind": kind,
                "status": "",
                "message": _public_text(message, max_chars=1000),
                "source_role": None,
                "route": None,
                "hop_id": None,
            }
        )
    items.sort(key=lambda item: (item["at"], item["key"]), reverse=True)
    return items


def _surface(
    raw: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
    roles: Sequence[Mapping[str, Any]],
    browser_connected: bool | None,
) -> tuple[str, str]:
    task_id = str(raw.get("task_id") or "")
    replaced = bool(raw.get("replaced_by_task_id")) or any(
        str(item.get("replaces_task_id") or "") == task_id for item in tasks
    )
    status = str(raw.get("status") or "INBOX").upper()
    independent = raw.get("independent")
    if (
        isinstance(independent, Mapping)
        and independent.get("board_projection_hidden_at")
        and not independent.get("deleted_at")
    ):
        return ("off_board", "hidden")
    if browser_connected is False:
        return (
            ("offline_recoverable", "unknown")
            if replaced or status in TERMINAL
            else ("active", "unknown")
        )
    online = any(role.get("online") is True for role in roles)
    unknown = any(role.get("online") is None for role in roles)
    if not online and unknown:
        return (
            ("offline_recoverable", "unknown")
            if replaced or status in TERMINAL
            else ("active", "unknown")
        )
    if replaced or status in TERMINAL:
        return ("offline_recoverable", "terminal_tab_present") if online else ("history", "terminal")
    return ("active", "online") if online else ("offline_recoverable", "offline")


def _latest_wait_value(raw: Mapping[str, Any], key: str) -> tuple[Any, Mapping[str, Any] | None]:
    for hop in reversed(list(raw.get("hops") or ())):
        wait = hop.get("wait") if isinstance(hop, Mapping) else None
        if isinstance(wait, Mapping) and wait.get(key):
            return wait.get(key), hop
    return None, None


def _browser_control(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Phase 1.5 evidence derived from the existing DOM projection stored on hops."""
    dom, dom_hop = _latest_wait_value(raw, "browser_control")
    allow_last, _ = _latest_wait_value(raw, "mcp_allow_last")
    retry, _ = _latest_wait_value(raw, "provider_retry")
    deferred, _ = _latest_wait_value(raw, "provider_retry_deferred")
    reconciliation, _ = _latest_wait_value(raw, "terminal_reconciliation")
    if not any((dom, allow_last, retry, deferred, reconciliation)):
        return None
    dom = dom if isinstance(dom, Mapping) else {}
    wait = dom_hop.get("wait") if isinstance(dom_hop, Mapping) else {}
    clicks = sum(
        int((hop.get("wait") or {}).get("mcp_allow_click_count") or 0)
        for hop in raw.get("hops") or ()
        if isinstance(hop, Mapping) and isinstance(hop.get("wait"), Mapping)
    )
    retry_decision = (
        {key: retry.get(key) for key in ("result", "attempted_at", "completed_at", "error", "original_prompt_resent")}
        if isinstance(retry, Mapping)
        else {"result": "deferred", "reason": deferred.get("reason")}
        if isinstance(deferred, Mapping)
        else None
    )
    return _public_value(
        {
            "hop_id": (dom_hop or {}).get("hop_id"),
            "stop_visible": dom.get("stop_visible"),
            "retry_visible": dom.get("retry_visible"),
            "composer_nonempty": dom.get("composer_nonempty"),
            "permission_prompt_count": max(
                int(dom.get("permission_node_count") or 0),
                int(dom.get("permission_allow_count") or 0),
            ),
            "permission_click_count": clicks,
            "last_permission_click": dict(allow_last) if isinstance(allow_last, Mapping) else None,
            "controller_decision": (wait or {}).get("controller_decision"),
            "controller_reason": (wait or {}).get("controller_reason"),
            "retry_decision": retry_decision,
            "terminal_reconciliation": (
                {
                    key: reconciliation.get(key)
                    for key in ("source", "result", "route", "report", "continuation_id", "error", "checked_at")
                }
                if isinstance(reconciliation, Mapping)
                else None
            ),
        }
    )


def _async_continuations(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    registry = raw.get("async_continuations")
    records = (
        [item for item in (registry or {}).values() if isinstance(item, Mapping)]
        if isinstance(registry, Mapping)
        else []
    )
    records.sort(key=lambda item: str(item.get("registered_at") or ""), reverse=True)
    projected = []
    for record in records[:20]:
        callback = record.get("callback") if isinstance(record.get("callback"), Mapping) else None
        source_results = (
            record.get("source_results")
            if isinstance(record.get("source_results"), Mapping)
            else {}
        )
        projected.append(
            _public_value(
                {
                    "continuation_id": record.get("continuation_id"),
                    "state": record.get("state"),
                    "role": record.get("role_key"),
                    "source_kind": record.get("source_kind") or "external_script",
                    "source_refs": list(record.get("source_refs") or ()),
                    "source_results": dict(source_results),
                    "source_acknowledged_at": record.get("source_acknowledged_at"),
                    "target_ref": dict(record.get("target_ref") or {}),
                    "completion_policy": record.get("completion_policy") or "all",
                    "timeout_at": record.get("timeout_at"),
                    "cycle_validation": dict(record.get("cycle_validation") or {}),
                    "job_id": record.get("job_id"),
                    "provider_job_id": record.get("provider_job_id"),
                    "wake_policy": record.get("wake_policy"),
                    "failure_policy": record.get("failure_policy"),
                    "registered_at": record.get("registered_at"),
                    "waiting_since": record.get("waiting_since"),
                    "callback": (
                        {
                            key: callback.get(key)
                            for key in (
                                "status",
                                "exit_code",
                                "summary",
                                "material_ids",
                                "received_at",
                            )
                        }
                        if callback is not None
                        else None
                    ),
                    "wake": dict(record.get("wake") or {}) or None,
                }
            )
        )
    return projected


def _provider_jobs(raw: Mapping[str, Any]) -> list[dict[str, Any]]:
    registry = raw.get("provider_jobs")
    if not isinstance(registry, Mapping):
        return []
    jobs = [dict(item) for item in registry.values() if isinstance(item, Mapping)]
    jobs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return [
        _public_value(
            {
                key: job.get(key)
                for key in (
                    "provider_job_id",
                    "provider_id",
                    "execution_mode",
                    "state",
                    "created_at",
                    "started_at",
                    "deadline_at",
                    "completed_at",
                    "stdout_ref",
                    "stderr_ref",
                    "result_ref",
                    "error",
                    "metadata",
                )
            }
        )
        for job in jobs[:50]
    ]


def _problem(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    status = str(raw.get("status") or "").upper()
    if status == "BLOCKED":
        message = raw.get("block_reason") or "Task is blocked"
        if message == REPORT_RECHECK_PENDING_MESSAGE and held_report_check(raw, time()) is None:
            message = (
                "The accepted turn did not return a complete result. Automatic report-only checks are unavailable for this held state. "
                "If a valid report becomes available, select Resume to check it again."
            )
        return {
            "kind": "BLOCKED",
            "code": str(raw.get("block_code") or "blocked"),
            "message": _public_text(message, max_chars=1000),
            "role": raw.get("active_role"),
            "hop_id": raw.get("active_hop_id"),
            "at": str(raw.get("updated_at") or ""),
        }
    if status == "WAITING":
        waiting = raw.get("waiting") if isinstance(raw.get("waiting"), Mapping) else {}
        return {
            "kind": "WAITING",
            "code": str(raw.get("waiting_code") or waiting.get("reason") or "waiting"),
            "message": _public_text(raw.get("waiting_reason") or waiting.get("reason") or "Task is waiting", max_chars=1000),
            "role": raw.get("active_role"),
            "hop_id": raw.get("active_hop_id"),
            "at": str(raw.get("updated_at") or ""),
        }
    return None


def _int_or_zero(value: object) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _hydrate_file_report_evidence(
    raw: Mapping[str, Any],
    report_path: str,
    *,
    repository: str,
    repository_allowed_roots: Sequence[str | Path] = (),
    declared_hash: str = "",
    declared_size: int = 0,
) -> tuple[str, str, int, str] | None:
    team = str(raw.get("team") or "").strip()
    primary_repository = str(raw.get("repository") or "").strip()
    if not repository or not team or not report_path:
        return None
    repository_root = Path(repository).expanduser().resolve()
    primary_root = Path(primary_repository).expanduser().resolve() if primary_repository else None
    allowed_roots = tuple(Path(root).expanduser().resolve() for root in repository_allowed_roots)
    if repository_root != primary_root and not any(
        repository_root.is_relative_to(root) for root in allowed_roots
    ):
        return None

    team_root = repository_root / ".plan" / team
    path = Path(report_path).expanduser()
    lexical = Path(os.path.abspath(path if path.is_absolute() else repository_root / path))
    try:
        relative = lexical.relative_to(team_root)
    except ValueError:
        return None
    if not relative.parts:
        return None

    current = repository_root
    for part in (".plan", team, *relative.parts):
        current /= part
        if current.is_symlink():
            return None
    try:
        candidate = lexical.resolve(strict=True)
        resolved_team_root = team_root.resolve(strict=True)
    except (FileNotFoundError, OSError):
        return None
    if not candidate.is_relative_to(resolved_team_root) or not candidate.is_file():
        return None
    try:
        size = candidate.stat().st_size
    except OSError:
        return None
    if declared_hash and declared_size > 0:
        if size != declared_size:
            return None
        return str(candidate), declared_hash, declared_size, str(repository_root)
    try:
        body = candidate.read_bytes()
    except OSError:
        return None
    return str(candidate), hashlib.sha256(body).hexdigest(), len(body), str(repository_root)


def _report_rows(
    raw: Mapping[str, Any],
    *,
    public_task_id: str | None = None,
    report_id_prefix: str = "",
    source_task_id: str | None = None,
    generation: int | None = None,
    repository_allowed_roots: Sequence[str | Path] = (),
    recover_routed_hops: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    task_id = str(public_task_id or raw.get("task_id") or "")
    source_id = str(source_task_id or raw.get("task_id") or "")
    team = str(raw.get("team") or "").strip()
    primary_repository = str(raw.get("repository") or "").strip()
    task_text = str(raw.get("task_text") or "")
    public: list[dict[str, Any]] = []
    private: dict[str, dict[str, Any]] = {}
    source_reports = [
        dict(report)
        for report in raw.get("reports") or []
        if isinstance(report, Mapping)
    ]
    if recover_routed_hops:
        legacy_solo_result = raw.get("workflow_mode") == "solo" and raw.get("status") == "DONE"
        represented = {report["hop_id"] for report in source_reports if report.get("hop_id")}
        legacy_reports = [report for report in source_reports if not report.get("hop_id")]
        routed_reports = []
        for hop in raw.get("hops") or []:
            if not isinstance(hop, Mapping) or str(hop.get("state") or "") != "routed":
                continue
            report_path = str(hop.get("report_path") or "").strip()
            if report_path:
                evidence = {
                    "path": report_path,
                    "sha256": hop.get("report_sha256"),
                    "size": hop.get("report_size"),
                }
            else:
                handoff = hop.get("routed_handoff")
                if (
                    not legacy_solo_result
                    or source_reports
                    or hop.get("route") != "DONE"
                    or hop.get("expected_report_path")
                    or not isinstance(handoff, str)
                    or not handoff.strip()
                ):
                    continue
                evidence = {"content": handoff}
            role = str(hop.get("target_role") or "")
            physical_role = str(hop.get("physical_role") or "")
            turn = _int_or_zero(hop.get("turn"))
            timestamps = hop.get("timestamps") if isinstance(hop.get("timestamps"), Mapping) else {}
            routed_reports.append({
                "report_id": f"hop-{hop.get('hop_id')}",
                "hop_id": hop.get("hop_id"),
                **evidence,
                "role": role,
                "physical_role": physical_role,
                "turn": turn,
                "created_at": timestamps.get("routed_at"),
            })
        # Old index entries have no producing hop. Match only unique saved artifact evidence.
        fields = ("path", "sha256", "size", "role", "physical_role", "turn")
        for routed in routed_reports:
            hop_id = routed["hop_id"]
            if hop_id in represented:
                continue
            if routed.get("path") and routed.get("sha256") and routed.get("size"):
                matches = [
                    report for report in legacy_reports
                    if all(report.get(field) == routed.get(field) for field in fields)
                ]
                if len(matches) == 1 and sum(
                    all(item.get(field) == routed.get(field) for field in fields)
                    for item in routed_reports
                ) == 1:
                    matches[0]["hop_id"] = hop_id
                    continue
            source_reports.append(routed)
    for index, report in enumerate(source_reports, start=1):
        if not isinstance(report, Mapping):
            continue
        original_id = str(report.get("report_id") or index)
        report_id = f"{report_id_prefix}{original_id}"
        content = report.get("content")
        encoded = str(content).encode("utf-8") if content is not None else None
        public_row = {
            "report_id": report_id,
            "material_id": report_id,
            "material_url": f"/api/report/{task_id}/{report_id}",
            "physical_role": str(report.get("physical_role") or "") or None,
            "role": str(report.get("role") or "") or None,
            "hop_id": report.get("hop_id"),
            "turn": report.get("turn"),
            "created_at": report.get("created_at") or report.get("at"),
            "summary": _public_text(report.get("summary"), max_chars=1000) or None,
            "outcome": str(report.get("outcome") or "") or None,
            "source_task_id": source_id,
            "generation": generation,
        }
        if encoded is not None:
            public_row.update(
                availability="available",
                url=f"/api/reports/{task_id}/{report_id}",
            )
            private[report_id] = {
                "content": str(content),
                "sha256": str(report.get("sha256") or hashlib.sha256(encoded).hexdigest()),
                "size": _int_or_zero(report.get("size")) or len(encoded),
                "availability": "available",
            }
        else:
            path = str(report.get("path") or "")
            declared_hash = str(report.get("sha256") or "")
            declared_size = _int_or_zero(report.get("size"))
            hydrated = _hydrate_file_report_evidence(
                raw,
                path,
                repository=primary_repository,
                repository_allowed_roots=repository_allowed_roots,
                declared_hash=declared_hash,
                declared_size=declared_size,
            )
            if hydrated is None:
                try:
                    declared_repository = declared_repository_from_task(task_text)
                except ValueError:
                    declared_repository = None
                if declared_repository and declared_repository != primary_repository:
                    hydrated = _hydrate_file_report_evidence(
                        raw,
                        path,
                        repository=declared_repository,
                        repository_allowed_roots=repository_allowed_roots,
                        declared_hash=declared_hash,
                        declared_size=declared_size,
                    )
            if hydrated is not None:
                resolved_path, resolved_hash, resolved_size, resolved_repository = hydrated
                availability = "available"
                public_row["url"] = f"/api/reports/{task_id}/{report_id}"
            else:
                resolved_path = path
                resolved_hash = declared_hash
                resolved_size = declared_size
                resolved_repository = primary_repository
                availability = (
                    "remote_unmirrored"
                    if remote_repository_from_task(task_text) is not None
                    else "unavailable"
                )
            public_row["availability"] = availability
            private[report_id] = {
                "path": resolved_path,
                "sha256": resolved_hash,
                "size": resolved_size,
                "repository": resolved_repository,
                "team": team,
                "availability": availability,
            }
        public.append(public_row)
    return public, private


def _linked_handoff_report(
    locator: Mapping[str, Any], reports: Mapping[str, Mapping[str, Any]],
) -> str | None:
    try:
        route = json.loads(locator.get("content") or "")
    except (TypeError, ValueError):
        return None
    handoff = route.get("handoff") if isinstance(route, dict) else None
    if not isinstance(handoff, str) or not handoff:
        return None
    relative = Path(handoff)
    if relative.anchor or ".." in relative.parts:
        return None
    matches = [
        report_id
        for report_id, report in reports.items()
        if report.get("path") and report.get("repository")
        and Path(report["repository"], report["path"]) == Path(report["repository"], relative)
    ]
    return matches[0] if len(matches) == 1 else None


def _independent_response_rows(
    raw: Mapping[str, Any],
    *,
    public_task_id: str,
    report_id_prefix: str,
    generation: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    represented_hops: set[str] = set()
    legacy_hashes: set[str] = set()
    existing_ids: set[str] = set()
    for index, report in enumerate(raw.get("reports") or [], start=1):
        if not isinstance(report, Mapping):
            continue
        existing_ids.add(str(report.get("report_id") or index))
        hop_id = str(report.get("hop_id") or "").strip()
        if hop_id:
            represented_hops.add(hop_id)
            continue
        content = report.get("content")
        if content is not None:
            legacy_hashes.add(hashlib.sha256(str(content).encode("utf-8")).hexdigest())
            continue
        declared_hash = str(report.get("sha256") or "").lower()
        if re.fullmatch(r"[0-9a-f]{64}", declared_hash):
            legacy_hashes.add(declared_hash)

    independent = raw.get("independent")
    last_outcome = (
        independent.get("last_outcome")
        if isinstance(independent, Mapping)
        and isinstance(independent.get("last_outcome"), Mapping)
        else {}
    )
    synthetic: list[dict[str, Any]] = []
    for hop in raw.get("hops") or []:
        if not isinstance(hop, Mapping) or str(hop.get("state") or "") != "responded":
            continue
        content = str(hop.get("response") or "")
        hop_id = _int_or_zero(hop.get("hop_id"))
        if not content.strip() or not hop_id:
            continue
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        report_id = f"hop{hop_id}-response"
        if (
            str(hop_id) in represented_hops
            or digest in legacy_hashes
            or report_id in existing_ids
        ):
            continue
        timestamps = hop.get("timestamps")
        if not isinstance(timestamps, Mapping):
            timestamps = {}
        declared_hash = str(hop.get("response_sha256") or "").lower()
        synthetic.append(
            {
                "report_id": report_id,
                "physical_role": hop.get("physical_role"),
                "role": hop.get("target_role"),
                "turn": hop.get("turn"),
                "created_at": (
                    timestamps.get("responded_at")
                    or raw.get("updated_at")
                    or raw.get("created_at")
                ),
                "content": content,
                "sha256": declared_hash if declared_hash == digest else digest,
                "summary": last_outcome.get("summary"),
                "outcome": last_outcome.get("outcome"),
            }
        )
    return _report_rows(
        {"task_id": raw.get("task_id"), "reports": synthetic},
        public_task_id=public_task_id,
        report_id_prefix=report_id_prefix,
        source_task_id=str(raw.get("task_id") or ""),
        generation=generation,
    )


def _independent_lifecycle(
    raw: Mapping[str, Any],
    tasks: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    independent = raw.get("independent")
    if not isinstance(independent, Mapping):
        return [], [], {}
    agent_key = str(independent.get("agent_key") or "")
    generations = (
        [raw]
        if not agent_key
        else [
            item for item in tasks
            if isinstance(item.get("independent"), Mapping)
            and str(item["independent"].get("agent_key") or "") == agent_key
        ]
    )
    generations.sort(
        key=lambda item: (
            _int_or_zero(item["independent"].get("agent_generation")),
            str(item.get("updated_at") or item.get("created_at") or ""),
        ),
        reverse=True,
    )
    history: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    private: dict[str, dict[str, Any]] = {}
    selected_task_id = str(raw.get("task_id") or "")
    for item in generations:
        metadata = item["independent"]
        generation = _int_or_zero(metadata.get("agent_generation"))
        item_reports, item_private = _report_rows(
            item,
            public_task_id=selected_task_id,
            report_id_prefix=f"g{generation}-",
            source_task_id=str(item.get("task_id") or ""),
            generation=generation,
        )
        response_reports, response_private = _independent_response_rows(
            item,
            public_task_id=selected_task_id,
            report_id_prefix=f"g{generation}-",
            generation=generation,
        )
        item_reports.extend(response_reports)
        item_private.update(response_private)
        reports.extend(item_reports)
        private.update(item_private)
        active_event = metadata.get("active_event")
        if not isinstance(active_event, Mapping):
            active_event = {}
        history.append({
            "task_id": str(item.get("task_id") or ""),
            "agent_key": agent_key,
            "generation": generation,
            "status": str(item.get("status") or "").upper(),
            "active_action": str(item.get("active_action") or "") or None,
            "created_at": str(item.get("created_at") or "") or None,
            "started_at": str(item.get("started_at") or "") or None,
            "updated_at": str(item.get("updated_at") or "") or None,
            "completed_at": str(item.get("completed_at") or "") or None,
            "stopped_at": str(item.get("stopped_at") or "") or None,
            "previous_task_id": str(metadata.get("previous_task_id") or "") or None,
            "successor_task_id": str(metadata.get("successor_task_id") or "") or None,
            "enabled": bool(metadata.get("enabled")),
            "cycle": _int_or_zero(metadata.get("cycle")),
            "max_cycles": _int_or_zero(metadata.get("max_cycles")),
            "trigger_type": str(active_event.get("trigger_type") or "") or None,
            "target_task_id": str(active_event.get("target_task_id") or "") or None,
            "last_outcome": _public_value(metadata.get("last_outcome")),
            "report_count": len(item_reports),
        })
    reports.sort(
        key=lambda item: (
            _int_or_zero(item.get("generation")),
            str(item.get("created_at") or ""),
        ),
        reverse=True,
    )
    return history, reports, private


def _maintenance_reports(raw: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    task_id = str(raw.get("task_id") or "")
    maintenance = raw.get("maintenance") if isinstance(raw.get("maintenance"), Mapping) else {}
    public: list[dict[str, Any]] = []
    private: dict[str, dict[str, Any]] = {}
    for incident in maintenance.get("incidents") or []:
        if not isinstance(incident, Mapping) or not incident.get("report_path"):
            continue
        incident_id = str(incident.get("incident_id") or "")
        if not incident_id:
            continue
        public.append(
            {
                "incident_id": incident_id,
                "state": incident.get("state"),
                "updated_at": incident.get("updated_at"),
                "url": f"/api/maintenance-reports/{task_id}/{incident_id}",
            }
        )
        private[incident_id] = {
            "path": str(incident.get("report_path") or ""),
            "sha256": str(incident.get("report_sha256") or ""),
            "size": _int_or_zero(incident.get("report_size")),
        }
    return public, private


_TASK_STATUSES = frozenset(
    {"INBOX", "RUNNING", "WAITING", "BLOCKED", "PAUSED", "DONE", "STOPPED"}
)


def _waiting_intervention(message: str) -> str:
    return _public_text(f"Intervention required: {message}", max_chars=240)


def build_waiting_order(
    tasks: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    normal_waiting = [
        task
        for task in tasks
        if str(task.get("status") or "").upper() == "WAITING"
        and not is_independent_task(task)
    ]
    if not normal_waiting:
        return {}

    buckets: dict[str, list[Mapping[str, Any]]] = {}
    for task in tasks:
        raw_task_id = task.get("task_id")
        if isinstance(raw_task_id, str) and raw_task_id.strip():
            buckets.setdefault(raw_task_id.strip(), []).append(task)

    ordered_waiting = sorted(normal_waiting, key=exact_team_waiter_order_key)
    fifo_by_id: dict[str, int] = {}
    for task in ordered_waiting:
        task_id = str(task.get("task_id") or "").strip()
        if task_id and task_id not in fifo_by_id:
            fifo_by_id[task_id] = len(fifo_by_id)

    records = {
        task_id: {"rank": None, "fifo": fifo, "intervention": None}
        for task_id, fifo in fifo_by_id.items()
    }
    ambiguous_ids = {
        task_id for task_id, values in buckets.items() if len(values) != 1
    }
    task_by_id = {
        task_id: values[0]
        for task_id, values in buckets.items()
        if len(values) == 1
    }
    local_invalid: dict[str, str] = {}
    parents_by_id: dict[str, tuple[str, ...]] = {}
    for task_id, task in task_by_id.items():
        status = str(task.get("status") or "").upper()
        if status not in _TASK_STATUSES:
            local_invalid[task_id] = _waiting_intervention(
                f"dependency {task_id} has an invalid state"
            )
            parents_by_id[task_id] = ()
            continue
        if status == "DONE":
            parents_by_id[task_id] = ()
            continue
        try:
            parent_ids = dependency_parent_ids(task)
        except ValueError:
            local_invalid[task_id] = _waiting_intervention(
                f"task {task_id} has malformed dependencies"
            )
            parents_by_id[task_id] = ()
            continue
        if len(parent_ids) != len(set(parent_ids)):
            local_invalid[task_id] = _waiting_intervention(
                f"task {task_id} has ambiguous dependencies"
            )
            parents_by_id[task_id] = ()
            continue
        parents_by_id[task_id] = parent_ids

    validation_cache: dict[str, tuple[bool, str | None]] = {}

    def validate(task_id: str, trail: tuple[str, ...] = ()) -> tuple[bool, str | None]:
        cached = validation_cache.get(task_id)
        if cached is not None:
            return cached
        if task_id in trail:
            return False, _waiting_intervention("dependency graph contains a cycle")
        if task_id in ambiguous_ids:
            result = (
                False,
                _waiting_intervention(f"dependency {task_id} is ambiguous"),
            )
            validation_cache[task_id] = result
            return result
        task = task_by_id.get(task_id)
        if task is None:
            return False, _waiting_intervention(f"missing dependency {task_id}")
        if task_id in local_invalid:
            result = False, local_invalid[task_id]
            validation_cache[task_id] = result
            return result
        if str(task.get("status") or "").upper() == "DONE":
            validation_cache[task_id] = (True, None)
            return True, None
        for parent_id in parents_by_id.get(task_id, ()):
            if parent_id in ambiguous_ids:
                result = (
                    False,
                    _waiting_intervention(f"dependency {parent_id} is ambiguous"),
                )
                validation_cache[task_id] = result
                return result
            parent = task_by_id.get(parent_id)
            if parent is None:
                result = (
                    False,
                    _waiting_intervention(f"missing dependency {parent_id}"),
                )
                validation_cache[task_id] = result
                return result
            if str(parent.get("status") or "").upper() == "STOPPED":
                result = (
                    False,
                    _waiting_intervention(f"dependency {parent_id} is STOPPED"),
                )
                validation_cache[task_id] = result
                return result
            valid, reason = validate(parent_id, (*trail, task_id))
            if not valid:
                result = False, reason
                validation_cache[task_id] = result
                return result
        validation_cache[task_id] = (True, None)
        return True, None

    predecessors: dict[str, set[str]] = {task_id: set() for task_id in records}
    for task_id in records:
        valid, reason = validate(task_id)
        if not valid:
            records[task_id]["intervention"] = reason
            continue
        for parent_id in parents_by_id.get(task_id, ()):
            parent = task_by_id.get(parent_id)
            if (
                parent_id in records
                and parent is not None
                and str(parent.get("status") or "").upper() == "WAITING"
                and not is_independent_task(parent)
            ):
                predecessors[task_id].add(parent_id)

    team_waiters: dict[str, list[Mapping[str, Any]]] = {}
    for task in ordered_waiting:
        team = str(task.get("team") or "").strip()
        task_id = str(task.get("task_id") or "").strip()
        if not team or not task_id:
            if task_id in records:
                records[task_id]["intervention"] = _waiting_intervention(
                    "task has no exact-team identity"
                )
            continue
        team_waiters.setdefault(team, []).append(task)
    graph_tasks = list(task_by_id.values())
    for team, waiters in team_waiters.items():
        valid_waiters = [
            task
            for task in waiters
            if not records[str(task.get("task_id") or "").strip()]["intervention"]
        ]
        ready_ids = {
            str(task.get("task_id") or "").strip()
            for task in exact_team_ready_waiters(
                valid_waiters,
                team,
                dependency_tasks=graph_tasks,
            )
        }
        ready = [
            task
            for task in valid_waiters
            if str(task.get("task_id") or "").strip() in ready_ids
        ]
        blocked = [
            task
            for task in valid_waiters
            if str(task.get("task_id") or "").strip() not in ready_ids
        ]
        previous_id: str | None = None
        seen: set[str] = set()
        for task in (*ready, *blocked):
            task_id = str(task.get("task_id") or "").strip()
            if not task_id or task_id in seen:
                continue
            seen.add(task_id)
            if previous_id is not None:
                predecessors[task_id].add(previous_id)
            previous_id = task_id

    rank_cache: dict[str, tuple[int | None, str | None]] = {}

    def rank_for(
        task_id: str,
        trail: tuple[str, ...] = (),
    ) -> tuple[int | None, str | None]:
        cached = rank_cache.get(task_id)
        if cached is not None:
            return cached
        reason = records[task_id]["intervention"]
        if reason:
            result = None, str(reason)
            rank_cache[task_id] = result
            return result
        if task_id in trail:
            return None, _waiting_intervention("projected order contains a cycle")
        highest = 0
        for parent_id in sorted(predecessors[task_id]):
            parent_rank, parent_reason = rank_for(parent_id, (*trail, task_id))
            if parent_rank is None:
                result = None, parent_reason
                rank_cache[task_id] = result
                records[task_id]["intervention"] = parent_reason
                return result
            highest = max(highest, parent_rank)
        result = highest + 1, None
        rank_cache[task_id] = result
        return result

    for task_id in records:
        rank, reason = rank_for(task_id)
        records[task_id]["rank"] = rank
        records[task_id]["intervention"] = reason
    return records


def _v11_lifecycle(raw: Mapping[str, Any], status: str) -> dict[str, str | None]:
    """Project the five v11 lifecycle states without mutating legacy manifests.

    Existing schedulers, durable continuations and browser leases still consume
    legacy statuses until migration is independently tested. Unknown old WAITING
    records must not be silently interpreted as no-lease durable callbacks.
    """
    state = status.upper()
    reason: str | None = None
    outcome: str | None = None
    if state == "INBOX":
        state = "QUEUED"
    elif state == "WAITING":
        waiting = raw.get("waiting") if isinstance(raw.get("waiting"), Mapping) else {}
        code = str(waiting.get("reason") or raw.get("waiting_code") or "").lower()
        if code in {"async_callback", "browser_pool", "team_busy"} or "dependency" in code:
            reason = code
        else:
            state, reason = "PAUSED", "migration_unresolved"
    elif state in {"PAUSED", "BLOCKED"}:
        reason = "legacy_paused" if state == "PAUSED" else "legacy_blocked"
        state = "PAUSED"
    elif state in {"DONE", "STOPPED"}:
        outcome = "done" if state == "DONE" else "stopped"
        state = "TERMINAL"
    elif state != "RUNNING":
        state, reason = "PAUSED", "migration_unresolved"
    return {"state": state, "reason_code": reason, "terminal_outcome": outcome}


def _execution_budget_projection(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Expose saved accounting without initializing or renewing the worker's budget."""
    budget = raw.get("execution_budget")
    if not isinstance(budget, Mapping):
        return None
    epoch, limit, charged = (
        budget.get("epoch"), budget.get("limit"), budget.get("charged_hop_ids")
    )
    if (
        not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1
        or not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        or not isinstance(charged, list)
        or any(
            not isinstance(item, int) or isinstance(item, bool) or item < 1
            for item in charged
        )
        or len(set(charged)) != len(charged)
    ):
        return None
    # Normal Team handoffs are not capped; the worker checks this budget for
    # Solo/Independent executions and registered async wakes.
    enforced_for = ["async_wake"]
    if raw.get("workflow_mode") == "solo" or is_independent_task(raw):
        enforced_for.insert(0, "role_execution")
    used = len(charged)
    return {
        "epoch": epoch,
        "limit": limit,
        "unit": "charged_hops",
        "charged_hops": used,
        "remaining_hops": max(0, limit - used),
        "limit_reached": used >= limit,
        "enforced_for": enforced_for,
    }


def _writer_maintenance_digest(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _stopped_writer_binding_state(
    binding: Mapping[str, Any], evidence: Mapping[str, Any], stop_ids: set[int],
) -> tuple[str, str | None]:
    # Import lazily: the conversation owner imports RuntimeDB, whose projection
    # type is defined in this module. Reuse its terminal attempt vocabulary.
    from .cdpa_conversations import _TERMINAL_ATTEMPT_STATES

    identifier = binding.get("binding_id")
    if (binding.get("binding_status") != "sealed"
            or not all(isinstance(evidence.get(key), Mapping) for key in
                       ("leases", "page_claims", "quarantine", "attempts_by_binding", "commands_by_id"))):
        return "pending", None
    attempts = evidence["attempts_by_binding"].get(identifier)
    if (not isinstance(attempts, (list, tuple))
            or any(not isinstance(item, Mapping) or item.get("owner_binding_id") != identifier
                   or item.get("state") not in _TERMINAL_ATTEMPT_STATES for item in attempts)
            or any(isinstance(lease, Mapping) and lease.get("owner_binding_id") == identifier
                   for lease in evidence["leases"].values())
            or identifier in evidence["page_claims"].values()):
        return "pending", None
    keys = {binding.get("writer_identity_key"), binding.get("provisional_writer_identity_key")} - {None, ""}
    if (not keys or any(key in evidence["quarantine"] for key in keys)
            or any(isinstance(value, Mapping) and identifier in
                   {value.get("binding_id"), value.get("owner_binding_id")}
                   for value in evidence["quarantine"].values())):
        return "pending", None
    for key in keys:
        if key not in evidence["leases"]:
            continue
        lease = evidence["leases"][key]
        if (not isinstance(lease, Mapping) or not isinstance(lease.get("owner_binding_id"), str)
                or not lease["owner_binding_id"].strip()):
            return "pending", None
    if "stopped_writer_release" not in binding:
        return "already_released", "existing_owner"
    proof = binding.get("stopped_writer_release")
    if not isinstance(proof, Mapping):
        return "pending", None
    command = evidence["commands_by_id"].get(proof.get("command_id"))
    if not isinstance(command, Mapping):
        return "pending", None
    payload = command.get("payload")
    if not isinstance(payload, Mapping):
        return "pending", None
    try:
        valid = (
            proof.get("kind") == "stopped_controller_writer_release"
            and type(proof.get("immutable_history")) is bool
            and type(proof.get("observed_at")) in {int, float}
            and 0 < proof["observed_at"] < float("inf")
            and all(isinstance(proof.get(key), str) and bool(proof[key].strip()) for key in
                    ("latest_request_id", "latest_user_message_id", "canonical_conversation_id",
                     "role_key", "target_id", "physical_browser_id"))
            and all(isinstance(proof.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", proof[key])
                    for key in ("command_sha256", "task_sha256", "binding_sha256", "attempts_sha256",
                                "ledger_sha256", "observations_sha256", "evidence_sha256"))
            and proof.get("attempts_sha256") == _writer_maintenance_digest(
                sorted(attempts, key=lambda item: str(item.get("attempt_id")))
            )
            and proof.get("binding_id") == identifier
            and proof.get("task_id") == binding.get("task_id")
            and proof.get("role_key") == binding.get("role_key")
            and proof.get("canonical_conversation_id") == binding.get("canonical_conversation_id")
            and proof.get("stop_control_id") in stop_ids
            and command.get("command_id") == proof.get("command_id")
            and command.get("kind") == "reconcile_stopped_writer"
            and command.get("task_id") == binding.get("task_id")
            and isinstance(command.get("idempotency_key"), str) and bool(command["idempotency_key"])
            and type(command.get("expected_task_version")) is int and command["expected_task_version"] > 0
            and set(payload) == {"binding_id", "stop_control_id", "endpoint_id", "endpoint_cdp_url",
                                 "physical_browser_id", "target_id"}
            and payload.get("binding_id") == identifier
            and payload.get("stop_control_id") == proof.get("stop_control_id")
            and payload.get("endpoint_id") == binding.get("endpoint_id")
            and payload.get("endpoint_cdp_url") == binding.get("endpoint_cdp_url")
            and payload.get("target_id") == proof.get("target_id")
            and payload.get("physical_browser_id") == proof.get("physical_browser_id")
            and proof.get("command_sha256") == _writer_maintenance_digest({
                key: command.get(key) for key in
                ("command_id", "kind", "task_id", "idempotency_key", "expected_task_version", "payload")
            })
            and proof.get("evidence_sha256") == _writer_maintenance_digest({
                key: value for key, value in proof.items() if key != "evidence_sha256"
            })
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        return "pending", None
    if command.get("status") in {"queued", "running"}:
        return "pending_audit", "maintenance"
    result = command.get("result")
    if (command.get("status") != "applied" or not isinstance(result, Mapping)
            or result.get("controller_writer_released") is not True
            or result.get("task_id") != binding.get("task_id") or result.get("binding_id") != identifier
            or result.get("proof") != proof):
        return "pending", None
    return "released", "maintenance"


def _writer_maintenance_projection(
    raw: Mapping[str, Any], evidence: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if raw.get("status") != "STOPPED":
        return None
    evidence = evidence if isinstance(evidence, Mapping) else {}
    values = evidence.get("bindings") or []
    bindings = {value["binding_id"]: value for value in values
                if isinstance(value, Mapping) and isinstance(value.get("binding_id"), str)
                and value.get("task_id") == raw.get("task_id")}
    cleanup = raw.get("cleanup") or {}
    if cleanup.get("phase") != "writer_stop_pending" and not any(
        value.get("stopped_writer_release") for value in bindings.values()
    ):
        return None
    roles = raw.get("roles") or {}
    required = set(bindings)
    uncovered: set[str] = set()
    for hop in raw.get("hops") or []:
        if not isinstance(hop, Mapping):
            uncovered.add("unknown")
            continue
        role = str(hop.get("target_role") or "")
        if not role:
            uncovered.add("unknown")
            continue
        identifier = hop.get("conversation_binding_id")
        record = roles.get(role) or {}
        if not identifier and hop.get("conversation_generation") is not None:
            if hop.get("conversation_generation") == record.get("conversation_generation"):
                identifier = record.get("conversation_binding_id")
        if not identifier:
            uncovered.add(role)
        else:
            required.add(identifier)
            if identifier not in bindings or bindings[identifier].get("role_key") != role:
                uncovered.add(role)
    for role, record in roles.items():
        if not isinstance(record, Mapping) or not _int_or_zero(record.get("turn")):
            continue
        identifier = record.get("conversation_binding_id")
        if not identifier:
            uncovered.add(str(role))
        else:
            required.add(identifier)
            if identifier not in bindings or bindings[identifier].get("role_key") != role:
                uncovered.add(str(role))
    stop_ids = {item["control_id"] for item in raw.get("controls") or []
                if isinstance(item, Mapping) and type(item.get("control_id")) is int
                and item.get("action") == "stop" and item.get("status") == "applied"
                and item.get("confirmed") is True and item.get("origin") == "operator"}
    rows = []
    for identifier in sorted(required):
        binding = bindings.get(identifier)
        state, source = _stopped_writer_binding_state(binding, evidence, stop_ids) if binding else ("pending", None)
        rows.append({"binding_id": identifier, "role": (binding or {}).get("role_key"),
                     "state": state, "source": source})
    released = sum(row["state"] in {"released", "already_released"} for row in rows)
    complete = bool(rows) and not uncovered and released == len(rows)
    return {
        "state": "released" if complete else "partial" if released else "pending",
        "released": complete, "required_bindings": len(rows), "released_bindings": released,
        "pending_audit_bindings": sum(row["state"] == "pending_audit" for row in rows),
        "uncovered_roles": sorted(uncovered), "bindings": rows,
        "scope": "controller_writer_authority",
    }


def writer_maintenance_projections(
    tasks: Sequence[Mapping[str, Any]], evidence: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """task_id -> _writer_maintenance_projection for every task that has one.

    build_task_projection reads the global evidence only through that function,
    and it yields None unless the task is STOPPED. Each task is evaluated with
    only its own bindings, which is exactly the subset the function filters to,
    so the result equals the full-evidence call without rescanning all bindings.
    """
    base = dict(evidence) if isinstance(evidence, Mapping) else {}
    bindings = base.get("bindings") or []
    by_task: dict[str, list[Any]] = {}
    for binding in bindings if isinstance(bindings, (list, tuple)) else ():
        if isinstance(binding, Mapping) and isinstance(binding.get("task_id"), str):
            by_task.setdefault(binding["task_id"], []).append(binding)
    result: dict[str, dict[str, Any]] = {}
    for task in tasks:
        if task.get("status") != "STOPPED":
            continue
        task_id = task.get("task_id")
        scoped = {**base, "bindings": by_task.get(task_id, []) if isinstance(task_id, str) else []}
        value = _writer_maintenance_projection(task, scoped)
        if value is not None and isinstance(task_id, str):
            result[task_id] = value
    return result


def browser_queue_task_ids(tasks: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Task ids waiting for browser admission (INBOX or pool wait) in dispatch order.

    This order is the only cross-task input of queue_position/queue_length.
    """
    queue = sorted(
        (
            item
            for item in tasks
            if not is_independent_task(item)
            and (
                str(item.get("status") or "").upper() == "INBOX"
                or (
                    str(item.get("status") or "").upper() == "WAITING"
                    and isinstance(item.get("waiting"), Mapping)
                    and item["waiting"].get("reason") == "browser_pool"
                )
            )
        ),
        key=dispatch_order_key,
    )
    return tuple(str(item.get("task_id") or "") for item in queue)


def build_task_projection(
    raw: Mapping[str, Any],
    *,
    tasks: Sequence[Mapping[str, Any]],
    waiting_order: Mapping[str, Mapping[str, Any]] | None = None,
    browser_pages: Sequence[Mapping[str, Any]] = (),
    browser_connected: bool | None = None,
    endpoint_connected: Mapping[str, bool] | None = None,
    repository_allowed_roots: Sequence[str | Path] = (),
    writer_maintenance_evidence: Mapping[str, Any] | None = None,
) -> TaskProjection:
    task_id = str(raw.get("task_id") or "")
    team = str(raw.get("team") or "")
    status = str(raw.get("status") or "INBOX").upper()
    replacement_task_id = next(
        (
            str(item.get("task_id") or "")
            for item in tasks
            if str(item.get("replaces_task_id") or "") == task_id
        ),
        None,
    )
    updated_at = str(raw.get("updated_at") or raw.get("created_at") or "")
    roles = _roles(raw, browser_pages, browser_connected, endpoint_connected)
    surface, availability = _surface(raw, tasks, roles, browser_connected)
    independent = raw.get("independent") if isinstance(raw.get("independent"), Mapping) else None
    if independent is not None:
        independent_history, reports, report_private = _independent_lifecycle(raw, tasks)
    else:
        independent_history = []
        reports, report_private = _report_rows(
            raw,
            repository_allowed_roots=repository_allowed_roots,
            recover_routed_hops=True,
        )
    maintenance_reports, maintenance_private = _maintenance_reports(raw)
    raw_materials = raw.get("materials") if isinstance(raw.get("materials"), Mapping) else {}
    materials_private = task_context_materials(raw, tuple(tasks))
    materials_private.update(
        {
            str(material_id): dict(locator)
            for material_id, locator in raw_materials.items()
            if isinstance(locator, Mapping)
        }
    )
    materials_public = [
        {
            "material_id": material_id,
            "source_kind": locator.get("source_kind"),
            "material_type": locator.get("material_type"),
            "version": locator.get("version"),
            "content_length": locator.get("content_length"),
            "url": f"/api/materials/{task_id}/{material_id}",
        }
        for material_id, locator in materials_private.items()
    ]
    existing_material_ids = {
        str(item.get("material_id") or item.get("report_id") or "")
        for item in reports
        if isinstance(item, Mapping)
    }
    role_records = raw.get("roles") if isinstance(raw.get("roles"), Mapping) else {}
    for material_id, locator in materials_private.items():
        if material_id in existing_material_ids:
            continue
        material_type = str(locator.get("material_type") or "").strip().lower()
        if material_type not in {"report", "handoff"}:
            continue
        role_key = str(locator.get("role_key") or raw.get("active_role") or "").strip().upper() or None
        role_record = role_records.get(role_key) if role_key else None
        linked_report_id = (
            _linked_handoff_report(locator, report_private) if material_type == "handoff" else None
        )
        reports.append(
            {
                "report_id": material_id,
                "material_id": material_id,
                "material_url": f"/api/report/{task_id}/{material_id}",
                "physical_role": (
                    str(role_record.get("physical_role") or "") or None
                    if isinstance(role_record, Mapping)
                    else None
                ),
                "role": role_key,
                "turn": locator.get("turn") or (
                    role_record.get("turn") if isinstance(role_record, Mapping) else None
                ),
                "created_at": locator.get("created_at") or raw.get("updated_at"),
                "summary": f"{material_type} · {str(locator.get('source_kind') or 'inline')}",
                "outcome": None,
                "source_task_id": task_id,
                "generation": None,
                "availability": "available",
                "source_kind": locator.get("source_kind"),
                "material_type": material_type,
                "version": locator.get("version"),
                "content_length": locator.get("content_length"),
                **({"linked_report_id": linked_report_id} if linked_report_id else {}),
            }
        )
    timeline = _timeline(raw)
    async_continuations = _async_continuations(raw)
    provider_jobs = _provider_jobs(raw)
    readiness = dependency_readiness(raw, tasks)
    dependency_diagnostics = {
        "state": readiness.projection_state,
        "ready": readiness.ready,
        "waiting_on": list(readiness.waiting_on),
        "stopped": list(readiness.stopped),
        "missing": list(readiness.missing),
    }
    public_waiting_reason = _public_text(raw.get("waiting_reason"), max_chars=500) or None
    if public_waiting_reason:
        for item in tasks:
            dependency_task_id = str(item.get("task_id") or "")
            dependency_team = str(item.get("team") or "")
            if dependency_task_id and dependency_team and dependency_task_id in public_waiting_reason:
                public_waiting_reason = public_waiting_reason.replace(dependency_task_id, dependency_team)
    problem = _problem(raw)
    if problem is not None and str(problem.get("kind") or "") == "WAITING" and public_waiting_reason:
        problem = {**problem, "message": public_waiting_reason}
    role_inputs, active_input = _role_inputs(raw)
    if independent is not None:
        role_inputs = {
            role: {**value, "input": None, "handoff": None}
            for role, value in role_inputs.items()
        }
        if active_input is not None:
            active_input = {**active_input, "input": None, "handoff": None}
    queue = raw.get("queue") if isinstance(raw.get("queue"), Mapping) else {}
    waiting = raw.get("waiting") if isinstance(raw.get("waiting"), Mapping) else {}
    active_role_started_at = None
    if status == "RUNNING" and raw.get("active_role") and raw.get("active_hop_id") is not None:
        for hop in raw.get("hops") or []:
            if not isinstance(hop, Mapping) or hop.get("hop_id") != raw.get("active_hop_id"):
                continue
            timestamps = hop.get("timestamps") if isinstance(hop.get("timestamps"), Mapping) else {}
            active_role_started_at = str(timestamps.get("created_at") or "") or None
            break
    elapsed_end_at = None
    if status != "RUNNING":
        elapsed_end_at = str(
            (
                raw.get("completed_at") if status == "DONE"
                else raw.get("stopped_at") if status == "STOPPED"
                else raw.get("blocked_at") if status == "BLOCKED"
                else waiting.get("since") if status == "WAITING"
                else raw.get("updated_at")
            )
            or updated_at
        ) or None
    title = _public_text(
        str(raw.get("task_text") or raw.get("task_title") or "").splitlines()[0],
        max_chars=240,
    )
    column = str(raw.get("kanban_column") or status).upper()
    if status in TERMINAL:
        column = status
    compact_roles = [
        {
            "logical_role": role["logical_role"],
            "physical_role": role["physical_role"],
            "browser_endpoint_id": role["browser_endpoint_id"],
            "status": role["status"],
            "turn": role["turn"],
            "online": role["online"],
        }
        for role in roles
    ]
    browser_endpoint_ids = list(dict.fromkeys(
        role["browser_endpoint_id"]
        for role in roles
        if role.get("browser_endpoint_id")
    ))
    stop_reason = _public_text(raw.get("stop_reason"), max_chars=500) or None
    waiting_code = str(waiting.get("reason") or raw.get("waiting_reason") or "").lower()
    stop_code = str(stop_reason or "").lower()
    if status == "PAUSED":
        lifecycle_kind = "operator_paused"
        lifecycle_label = "Paused by operator"
    elif status == "WAITING" and "dependency" in waiting_code:
        lifecycle_kind = "dependency_blocked"
        lifecycle_label = "Blocked by dependency"
    elif status == "WAITING" and waiting.get("reason") == "browser_pool":
        lifecycle_kind = "capacity_wait"
        lifecycle_label = "Waiting for browser capacity"
    elif status == "WAITING" and waiting.get("reason") == "async_callback":
        lifecycle_kind = "async_wait"
        lifecycle_label = "Waiting for async callback"
    elif status == "STOPPED" and any(word in stop_code for word in ("supersed", "abandon", "obsolete")):
        lifecycle_kind = "superseded"
        lifecycle_label = "Superseded / abandoned"
    elif status == "STOPPED":
        lifecycle_kind = "stopped"
        lifecycle_label = "Stopped"
    else:
        lifecycle_kind = None
        lifecycle_label = None
    if not browser_endpoint_ids:
        requested_endpoint = str(raw.get("browser_endpoint_id") or "").strip()
        if requested_endpoint:
            browser_endpoint_ids = [requested_endpoint]
    summary = {
        "task_id": task_id,
        "team": team,
        "status": status,
        "v11_lifecycle": _v11_lifecycle(raw, status),
        "column": column,
        "surface": surface,
        "active_role": raw.get("active_role"),
        "active_hop_id": raw.get("active_hop_id"),
        "active_action": raw.get("active_action"),
        "conversation_mode": raw.get("conversation_mode"),
        "model_preference": str(raw.get("model_preference") or "").strip() or None,
        "thinking_effort": str(raw.get("thinking_effort") or "").strip() or None,
        "requested_browser_endpoint_id": (
            None
            if independent is not None
            else str(raw.get("browser_endpoint_id") or "").strip() or None
        ),
        "required_browser_endpoint_id": (
            None
            if independent is not None
            else str(raw.get("required_browser_endpoint_id") or "").strip() or None
        ),
        "browser_endpoint_ids": browser_endpoint_ids,
        "created_at": str(raw.get("created_at") or "") or None,
        "started_at": str(raw.get("started_at") or "") or None,
        "updated_at": updated_at,
        "effective_activity_at": str(raw.get("last_role_activity_at") or updated_at),
        "active_role_started_at": active_role_started_at,
        "running_elapsed_seconds": (
            float(raw.get("running_elapsed_seconds") or 0.0)
            if "running_elapsed_seconds" in raw or "running_since" in raw
            else None
        ),
        "running_since": str(raw.get("running_since") or "") or None,
        "active_role_running_elapsed_seconds": (
            float(raw.get("active_role_running_elapsed_seconds") or 0.0)
            if "active_role_running_elapsed_seconds" in raw
            or "active_role_running_since" in raw
            else None
        ),
        "active_role_running_since": str(raw.get("active_role_running_since") or "") or None,
        "elapsed_end_at": elapsed_end_at,
        "availability": availability,
        "primary_problem": problem,
        "waiting_reason": public_waiting_reason,
        "stop_reason": stop_reason,
        "lifecycle_kind": lifecycle_kind,
        "lifecycle_label": lifecycle_label,
        "block_code": raw.get("block_code"),
        "queue_position": queue.get("position"),
        "queue_length": queue.get("length"),
        "roles": compact_roles,
        "submitted_roles": [str(item) for item in raw.get("submitted_roles") or []],
        "initial_roles": [
            str(item)
            for item in (
                raw.get("initial_roles")
                or (list((raw.get("roles") or {}).keys()) if isinstance(raw.get("roles"), Mapping) else [])
            )
        ],
        "reachable_roles": [str(item) for item in raw.get("reachable_roles") or []],
        "start_role": str(raw.get("start_role") or "") or None,
        "closing_role": str(raw.get("closing_role") or "") or None,
        "route_seq": int(raw.get("route_seq") or 0),
        "max_routes": int(raw.get("max_routes") or 0) if "max_routes" in raw else None,
        "max_routes_is_historical": True,
        "execution_budget": _execution_budget_projection(raw),
        "max_route_repairs": (
            int(raw.get("max_route_repairs") or 0)
            if "max_route_repairs" in raw
            else None
        ),
        "has_reports": bool(reports or maintenance_reports or materials_public),
        "browser_control": _browser_control(raw),
        "async_continuation": (async_continuations[0] if async_continuations else None),
        "task_title": title,
        "parent_task_id": str(raw.get("parent_task_id") or "") or None,
        "version": 0,
    }
    maintenance = _writer_maintenance_projection(raw, writer_maintenance_evidence)
    if maintenance is not None:
        summary["writer_maintenance"] = maintenance
    if status == "WAITING" and independent is None:
        order_map = (
            build_waiting_order(tasks) if waiting_order is None else waiting_order
        )
        summary["waiting_order"] = dict(
            order_map.get(task_id)
            or {
                "rank": None,
                "fifo": len(order_map),
                "intervention": _waiting_intervention(
                    "execution order is unavailable"
                ),
            }
        )
    if independent is None and (
        status == "INBOX" or (status == "WAITING" and waiting.get("reason") == "browser_pool")
    ):
        browser_ids = browser_queue_task_ids(tasks)
        if task_id in browser_ids:
            summary["queue_position"] = browser_ids.index(task_id) + 1
            summary["queue_length"] = len(browser_ids)
            summary["queue_reason"] = (
                summary.get("waiting_reason")
                if waiting.get("reason") == "browser_pool"
                else "Queued for browser worker admission"
            )
            summary["queue_since"] = (
                waiting.get("since")
                if waiting.get("reason") == "browser_pool"
                else raw.get("created_at")
            )
    if independent is not None:
        active_event = (
            independent.get("active_event")
            if isinstance(independent.get("active_event"), Mapping)
            else {}
        )
        job_history = [
            item
            for item in independent.get("job_history") or []
            if isinstance(item, Mapping)
        ]
        run_event_keys = {
            str(item.get("event_key") or "")
            for item in job_history
            if str(item.get("event_key") or "")
        }
        active_event_key = str(active_event.get("event_key") or "")
        if active_event_key:
            run_event_keys.add(active_event_key)
        last_run_at = str(
            active_event.get("occurred_at")
            or (job_history[-1].get("released_at") if job_history else "")
            or ""
        ) or None
        summary["task_mode"] = "independent"
        summary["agent"] = {
            "name": _public_text(
                independent.get("display_name")
                or independent.get("agent_name"),
                max_chars=80,
            ),
            "is_builtin": str(independent.get("agent_key") or "").casefold() in {"maintainers", "monitor"},
            "generation": _int_or_zero(independent.get("agent_generation")),
            "enabled": bool(independent.get("enabled")),
            "deleted_at": str(independent.get("deleted_at") or "") or None,
            "board_visible": not bool(independent.get("board_projection_hidden_at")),
            "trigger_type": str(active_event.get("trigger_type") or "") or None,
            "target_team": str(active_event.get("target_team") or "") or None,
            "target_task_id": str(active_event.get("target_task_id") or "") or None,
            "occurrence_count": _int_or_zero(active_event.get("occurrence_count")),
            "check_count": _int_or_zero(active_event.get("check_count")),
            "cycle": _int_or_zero(independent.get("cycle")),
            "max_cycles": _int_or_zero(independent.get("max_cycles")),
            "browser_endpoint_id": str(independent.get("browser_endpoint_id") or "") or None,
            "tags": independent_tags(independent.get("trigger_settings")),
            "tab_open": bool(
                isinstance((raw.get("roles") or {}).get("AGENT"), Mapping)
                and (raw.get("roles") or {})["AGENT"].get("online")
            ),
            "tab_keep_open_until": str(
                independent.get("tab_keep_open_until") or ""
            ) or None,
            "trigger_settings": _public_value(
                independent.get("trigger_settings") or {}
            ),
            "new_chat_next_job": bool(
                independent.get("new_chat_next_job")
            ),
            "idle_tab_closed_at": str(
                independent.get("idle_tab_closed_at") or ""
            ) or None,
            "last_outcome": _public_value(independent.get("last_outcome")),
            "run_count": len(run_event_keys),
            "run_count_truncated": len(job_history) >= 200,
            "last_run_at": last_run_at,
        }
    bootstrap_context = None
    bootstrap = raw.get("bootstrap") if isinstance(raw.get("bootstrap"), Mapping) else None
    if independent is None and bootstrap is not None:
        role_records = raw.get("roles") if isinstance(raw.get("roles"), Mapping) else {}
        labels = {
            "bootstrap_donor": {
                "source": "Bootstrap / donor branch",
                "fallback": "lazy donor failover",
            },
            "bootstrap_native": {
                "source": "Bootstrap / native branch",
                "fallback": "legacy task",
            },
            "bootstrap_ui": {
                "source": "Bootstrap / UI branch",
                "fallback": "native branch failed",
            },
            "fresh_fallback": {
                "source": "Fresh context",
                "fallback": "bootstrap fallback exhausted",
            },
        }
        bootstrap_context = {
            "bootstrap_id": str(bootstrap.get("bootstrap_id") or "") or None,
            "name": _public_text(bootstrap.get("name"), max_chars=200),
            "roles": {
                str(role): dict(
                    labels.get(
                        record.get("context_source"),
                        {"source": "pending", "fallback": "pending"},
                    )
                )
                for role, record in role_records.items()
                if isinstance(record, Mapping)
            },
        }

    goal_revisions = []
    for revision in raw.get("goal_revisions") or []:
        if not isinstance(revision, Mapping):
            continue
        goal_revisions.append(
            {
                "revision": revision.get("revision"),
                "changed_at": str(revision.get("changed_at") or ""),
                "applies_from_hop_id": revision.get("applies_from_hop_id"),
                "goal": _public_text(revision.get("goal"), max_chars=None),
            }
        )
    detail = {
        **summary,
        "task_text": _public_text(raw.get("task_text"), max_chars=None),
        "effective_goal": _public_text(
            raw.get("effective_goal") or raw.get("task_text"), max_chars=None
        ),
        "goal_revisions": goal_revisions,
        **(
            {"bootstrap_context": bootstrap_context}
            if bootstrap_context is not None
            else {}
        ),
        "roles": roles,
        "active_hop": active_input,
        "active_input": active_input,
        "pause_reason": _public_text(raw.get("pause_reason"), max_chars=1000) or None,
        "role_inputs": role_inputs,
        "timeline": timeline[:50],
        "timeline_total": len(timeline),
        "reports": reports,
        "materials": materials_public,
        "role_slots": _public_value(dict(raw.get("role_slots") or {})),
        "route_contract_id": str(raw.get("route_contract_id") or "") or None,
        "self_route_policy": _public_value(raw.get("self_route_policy") or {}),
        "self_route_counts": _public_value(raw.get("self_route_counts") or {}),
        "route_repair_count": int(raw.get("route_repair_count") or 0),
        "dependency_diagnostics": dependency_diagnostics,
        "async_continuations": async_continuations,
        "provider_jobs": provider_jobs,
        "independent_history": independent_history,
        "maintenance_reports": maintenance_reports,
        "depends_on_task_ids": [str(item) for item in raw.get("depends_on_task_ids") or []],
        "dependencies": [
            {
                "task_id": dependency_id,
                "team": str(dependency.get("team") or "") or dependency_id,
            }
            for dependency_id in [str(item) for item in raw.get("depends_on_task_ids") or []]
            for dependency in [
                next(
                    (
                        item
                        for item in tasks
                        if str(item.get("task_id") or "") == dependency_id
                    ),
                    {},
                )
            ]
        ],
        "replaces_task_id": str(raw.get("replaces_task_id") or "") or None,
        "replacement_task_id": replacement_task_id,
        "immutable_history": bool(replacement_task_id),
        "controls": _public_value([item for item in raw.get("controls") or [] if isinstance(item, Mapping)]),
        **(
            {"control_eligibility": _public_value(workflow_control_matrix(raw))}
            if independent is None
            else {}
        ),
        "cleanup": _public_value(dict(raw.get("cleanup") or {})),
        **(
            {"retrospective": _public_value(dict(raw["retrospective"]))}
            if isinstance(raw.get("retrospective"), Mapping)
            else {}
        ),
        "worktree_archive": _public_value(
            {
                key: raw["worktree_archive"].get(key)
                for key in (
                    "state",
                    "head",
                    "branch",
                    "evidence_root",
                    "prepared_at",
                    "archived_at",
                )
                if isinstance(raw.get("worktree_archive"), Mapping)
            }
        ),
        "attachments": [
            {"name": str(item.get("name") or Path(str(item.get("path") or "")).name)}
            for item in raw.get("attachments") or []
            if isinstance(item, Mapping)
        ],
    }
    private = {
        "manifest_path": str(raw.get("manifest_path") or ""),
        "repository": str(raw.get("repository") or ""),
        "reports": report_private,
        "materials": materials_private,
        "maintenance_reports": maintenance_private,
        "timeline": timeline,
    }
    private_identities = _private_identity_values(raw)
    summary = _redact_private_identities(summary, private_identities)
    detail = _redact_private_identities(detail, private_identities)
    if independent is not None:
        detail["agent"] = dict(detail["agent"])
        detail["agent"]["system_prompt"] = str(
            independent.get("system_prompt") or ""
        )
        detail["agent"]["job_history"] = _public_value(
            [
                item
                for item in independent.get("job_history") or []
                if isinstance(item, Mapping)
            ][-200:]
        )
    # Stable content fingerprints drive no-op DB writes and client detail caching.
    summary["projection_sha256"] = hashlib.sha256(
        json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    detail["projection_sha256"] = hashlib.sha256(
        json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return TaskProjection(
        task_id=task_id,
        team=team,
        status=status,
        surface=surface,
        active_role=str(raw.get("active_role")) if raw.get("active_role") else None,
        updated_at=updated_at,
        summary=summary,
        detail=detail,
        private=private,
    )


def _dashboard_action_task(raw: Mapping[str, Any]) -> dict[str, str]:
    title = _public_text(
        str(raw.get("task_text") or raw.get("task_title") or "").splitlines()[0],
        max_chars=240,
    )
    return {
        "task_id": str(raw.get("task_id") or ""),
        "title": title,
        "status": str(raw.get("status") or "INBOX").upper(),
    }


def _workflow_role_composition(raw: Mapping[str, Any]) -> tuple[str, ...]:
    roles = raw.get("roles")
    if not isinstance(roles, Mapping):
        return ()
    return tuple(role for role in CDPA_ROLES if role in roles)


def build_dashboard_actions(
    tasks: Sequence[Mapping[str, Any]],
    *,
    browser_pages: Sequence[Mapping[str, Any]] = (),
    browser_connected: bool | None = None,
) -> dict[str, Any]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for task in tasks:
        if is_independent_task(task):
            continue
        team = str(task.get("team") or "")
        task_id = str(task.get("task_id") or "")
        if not team or not task_id:
            continue
        grouped.setdefault(team, []).append(task)

    dependency_teams: list[dict[str, Any]] = []
    resume_teams: list[dict[str, Any]] = []
    reuse_teams: list[dict[str, Any]] = []
    for team in sorted(grouped):
        team_tasks = sorted(
            grouped[team],
            key=lambda item: str(item.get("task_id") or ""),
        )
        dependency_tasks = [
            _dashboard_action_task(item)
            for item in team_tasks
            if str(item.get("status") or "").upper() in {"INBOX", "RUNNING", "WAITING"}
        ]
        if dependency_tasks:
            dependency_teams.append(
                {
                    "team": team,
                    "ambiguous": len(dependency_tasks) != 1,
                    "tasks": dependency_tasks,
                }
            )

        barriers = [
            item for item in team_tasks if is_team_availability_barrier(item)
        ]
        if len(barriers) == 1 and is_active_team_owner(barriers[0]):
            owner = barriers[0]
            status = str(owner.get("status") or "INBOX").upper()
            reason: str | None = None
            if status == "BLOCKED":
                reason = "blocked"
            elif status == "PAUSED":
                reason = "paused"
            elif status in {"INBOX", "RUNNING"} and browser_connected is True:
                projection = build_task_projection(
                    owner,
                    tasks=tasks,
                    browser_pages=browser_pages,
                    browser_connected=True,
                )
                if projection.summary.get("availability") == "offline":
                    reason = "offline"
            if reason is not None:
                resume_teams.append(
                    {
                        "team": team,
                        **_dashboard_action_task(owner),
                        "reason": reason,
                    }
                )

        compositions = {
            _workflow_role_composition(item) for item in team_tasks
        }
        if (
            exact_team_reuse_eligible(team_tasks, team)
            and len(compositions) == 1
        ):
            reuse_teams.append(
                {
                    "team": team,
                    "status": "available",
                    "roles": list(compositions.pop()),
                }
            )

    return {
        "dependency_teams": dependency_teams,
        "resume_teams": resume_teams,
        "reuse_teams": reuse_teams,
    }
