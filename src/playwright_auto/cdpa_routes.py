from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .cdpa_workflow_agents import validate_workflow_route_key, workflow_closing_role
from .file_lock import exclusive_file_lock, fsync_parent_directory

ROUTES = frozenset({"PLAN", "DEV", "REVIEW", "TEST", "AUDIT", "PAUSE", "DONE"})
_REPORT_MODES = frozenset({"file", "inline"})
_KEYS = frozenset({"route", "handoff"})
_ROUTE_ONLY_KEYS = frozenset({"route"})
REPORT_RESULT_LABEL = "CDPA-RESULT"
_FENCE = re.compile(r"^```json\s*(\{.*\})\s*```$", re.DOTALL | re.IGNORECASE)


class RouteContractError(ValueError):
    pass


def is_provider_content_notice(response: Any) -> bool:
    """Recognize the observed terminal provider UI envelope, never quoted report text."""
    text = str(response or "")
    if len(text) > 2048:
        return False
    compact = " ".join(text.replace("\u2019", "'").split()).casefold()
    notice = (
        "this content can't be shown "
        "this content was flagged for possible cybersecurity risk."
    )
    suffix = (
        " you may be eligible for daybreak blue, which reduces refusals for authorized "
        "defensive work on supported models. other safeguards still apply. learn more"
    )
    return compact in {notice, notice + suffix}


class InlineReportMaterializationError(RouteContractError):
    pass


def normalize_report_mode(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("report_mode must be 'file' or 'inline'")
    mode = value.strip().lower()
    if mode not in _REPORT_MODES:
        raise ValueError("report_mode must be 'file' or 'inline'")
    return mode


def effective_report_mode(
    value: Any,
    *,
    control_repository: str | Path,
    execution_repository: str | Path,
) -> str:
    del control_repository, execution_repository
    mode = normalize_report_mode(value)
    if mode != "file":
        raise ValueError("report_mode='inline' is no longer supported; workflow reports are file-only")
    return "file"


@dataclass(frozen=True)
class RouteDecision:
    route: str
    handoff: str
    summary: str | None = None


@dataclass(frozen=True)
class ParsedRoleResponse:
    decision: RouteDecision
    inline_report: str | None


@dataclass(frozen=True)
class ReportEvidence:
    path: str
    sha256: str
    size: int


def _decode(source: str) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise RouteContractError(f"duplicate route field {key!r}")
            result[key] = value
        return result

    try:
        value = json.loads(source, object_pairs_hook=pairs)
    except json.JSONDecodeError as exc:
        raise RouteContractError(f"invalid route JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise RouteContractError("route response must be a JSON object")
    return value


def parse_route_response(
    text: str,
    *,
    source_role: str | None = None,
    allowed_routes: Sequence[str] | None = None,
    closing_role: str | None = None,
    allow_non_plan_done: bool = False,
    expected_report_path: str | None = None,
) -> RouteDecision:
    source = str(text).strip()
    match = _FENCE.fullmatch(source)
    if match:
        source = match.group(1)
    elif not (source.startswith("{") and source.endswith("}")):
        raise RouteContractError("response must contain only one route JSON object")
    value = _decode(source)
    # The route is an authority field. Additional UI metadata never changes
    # routing or the required report identity.
    if "route" not in value:
        raise RouteContractError("route response must contain a route")
    if not isinstance(value["route"], str):
        raise RouteContractError("route must be a string")
    route = value["route"].strip().upper()
    expected = str(expected_report_path or "").strip()
    if "handoff" not in value:
        if not expected:
            raise RouteContractError(
                "route-only response requires the exact expected report path"
            )
        handoff = expected
    else:
        if not isinstance(value["handoff"], str):
            raise RouteContractError("handoff must be a string")
        handoff = value["handoff"].strip()
    if allowed_routes is None:
        allowed = ROUTES
    else:
        try:
            # WAIT is a reserved control token that appears only when the caller admits it.
            allowed = frozenset(
                str(item).strip().upper()
                if str(item).strip().upper() in {"PAUSE", "DONE", "WAIT"}
                else validate_workflow_route_key(item)
                for item in allowed_routes
            )
        except ValueError as exc:
            raise RouteContractError(str(exc)) from exc
    if route not in allowed:
        if allowed_routes is not None:
            raise RouteContractError(
                f"route {route!r} is not selected or unavailable"
            )
        raise RouteContractError(f"unsupported route {route!r}")
    if not handoff:
        raise RouteContractError("handoff must not be empty")
    if expected and handoff != expected:
        raise RouteContractError("route handoff does not match the exact expected report path")
    effective_closing_role = (
        validate_workflow_route_key(closing_role)
        if closing_role is not None
        else (workflow_closing_role(allowed) or "PLAN")
    )
    if (
        route == "DONE"
        and not allow_non_plan_done
        and str(source_role or "").strip().upper() != effective_closing_role
    ):
        raise RouteContractError(f"only {effective_closing_role} may route DONE")
    raw_summary = value.get("summary")
    summary = (
        " ".join(raw_summary.split())[:400]
        if isinstance(raw_summary, str) and raw_summary.strip()
        else None
    )
    return RouteDecision(route, handoff, summary)


def parse_report_result(
    text: str,
    *,
    result_key: str,
    expected_report_path: str,
    source_role: str,
    closing_role: str,
    allowed_routes: Sequence[str],
) -> RouteDecision:
    body, _, footer = text.rstrip().rpartition("\n")
    prefix = f"{REPORT_RESULT_LABEL} {result_key}: "
    if not result_key or not body.strip() or not footer.startswith(prefix):
        raise RouteContractError("report needs a final result for the exact request")
    decision = parse_route_response(
        footer[len(prefix):], source_role=source_role,
        closing_role=closing_role, allowed_routes=allowed_routes,
        expected_report_path=expected_report_path,
    )
    if decision.handoff != expected_report_path:
        raise RouteContractError("report result handoff does not match the expected report")
    return decision


def parse_report_route(text: str) -> str:
    """Read the explicit route in a legacy report used during operator Resume."""
    lines = [line.rstrip() for line in text.rstrip().splitlines()]
    label = r"(?:Route(?: verdict)?:|\*\*Route(?: verdict)?:\*\*)"
    token = r"[A-Z][A-Z0-9_]{0,31}"
    declarations = [line for line in lines if re.match(label, line)]
    if len(declarations) == 1:
        declaration = declarations[0]
        match = re.fullmatch(
            label + rf"[ \t]+({token}|\*\*{token}\*\*|`{token}`)(?:[.;](?: [^\r\n]+)?)?",
            declaration,
        )
        if match:
            route = match[1].strip("*`")
            if lines[-1] == declaration:
                return route
            if route == "PAUSE":
                # A report can declare a hold before describing its prerequisite.
                # Only admit it in the opening metadata, never in body prose/examples.
                body = lines[1:] if lines[0].startswith("# ") else lines
                header = "\n".join(body).lstrip("\n").partition("\n\n")[0].splitlines()
                if declaration in header and all(
                    re.match(r"\*\*[^*]+:\*\*[ \t]+|" + label, line) for line in header
                ):
                    return route
    if not declarations and lines:
        body = lines[1:] if lines[0].startswith("# ") else lines
        opening = next((line for line in body if line.strip()), "")
        legacy_routes = {
            match[1]
            for match in (
                re.fullmatch(rf"\*\*Decision: ({token})\.\*\*(?: .*)?", opening),
                re.fullmatch(rf"\*\*Next role: ({token})\.\*\*(?: .*)?", lines[-1]),
            )
            if match is not None
        }
        if len(legacy_routes) == 1:
            return legacy_routes.pop()
    raise RouteContractError(
        "report needs one unambiguous route declaration in its opening or footer"
    )


def _contains_route_object(text: str) -> bool:
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and _KEYS.issubset(value):
            return True
    return False


def _split_inline_response(text: str) -> tuple[str, str]:
    source = str(text).strip()
    fence_match = None
    fence_at = -1
    openings = re.finditer(r"(?im)(?:^|\n)(```json)", source)
    for opening in reversed(list(openings)):
        candidate_at = opening.start(1)
        candidate = _FENCE.fullmatch(source[candidate_at:])
        if candidate is not None:
            fence_at = candidate_at
            fence_match = candidate
            break
    if fence_match is not None:
        report = source[:fence_at].rstrip()
        route_source = fence_match.group(1)
    else:
        candidates: list[tuple[int, str]] = []
        for index, character in enumerate(source):
            if character != "{":
                continue
            tail = source[index:].strip()
            try:
                value = _decode(tail)
            except RouteContractError:
                continue
            if set(value) == _KEYS:
                candidates.append((index, tail))
        if not candidates:
            raise RouteContractError(
                "inline response must end with one terminal route JSON object"
            )
        index, route_source = candidates[-1]
        report = source[:index].rstrip()
    if not report.strip():
        raise RouteContractError("inline Markdown report must not be empty")
    if _contains_route_object(report):
        raise RouteContractError(
            "inline response must contain exactly one terminal route JSON object"
        )
    return report, route_source


def parse_role_response(
    text: str,
    *,
    source_role: str,
    report_mode: str = "file",
    allowed_routes: Sequence[str] | None = None,
    closing_role: str | None = None,
    allow_non_plan_done: bool = False,
    expected_report_path: str | None = None,
) -> ParsedRoleResponse:
    mode = str(report_mode).strip().lower()
    if mode not in {"file", "inline"}:
        raise ValueError("report_mode must be 'file' or 'inline'")
    if mode == "file":
        if re.search(r'"handoff"\s*:\s*"INLINE"', str(text), re.IGNORECASE):
            raise RouteContractError(
                "file report mode requires a file report handoff and no inline body"
            )
        return ParsedRoleResponse(
            parse_route_response(
                text,
                source_role=source_role,
                allowed_routes=allowed_routes,
                closing_role=closing_role,
                allow_non_plan_done=allow_non_plan_done,
                expected_report_path=expected_report_path,
            ),
            None,
        )
    report, route_source = _split_inline_response(text)
    decision = parse_route_response(
        route_source,
        source_role=source_role,
        allowed_routes=allowed_routes,
        closing_role=closing_role,
        allow_non_plan_done=allow_non_plan_done,
    )
    if decision.handoff != "INLINE":
        raise RouteContractError('inline report mode requires handoff "INLINE"')
    return ParsedRoleResponse(decision, report)


def _display_path(path: Path, repository_root: Path) -> str:
    try:
        return path.relative_to(repository_root).as_posix()
    except ValueError:
        return str(path)


def _report_role_name(physical_role: str) -> str:
    value = str(physical_role).strip()
    tail = value.rsplit("-", 1)[-1]
    standard = re.fullmatch(r"(plan|dev|review|test|audit)\d*", tail, re.IGNORECASE)
    if standard:
        return tail.upper()
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", tail):
        raise RouteContractError("physical role does not identify a safe workflow report role")
    return tail.upper()


def expected_report_relative(
    *,
    plans_root: str | Path,
    repository_root: str | Path,
    team: str,
    physical_role: str,
    turn: int,
    task_id: str,
) -> str:
    del task_id
    root = Path(repository_root).expanduser().resolve()
    configured = Path(plans_root).expanduser()
    plans = (configured if configured.is_absolute() else root / configured).resolve()
    role = _report_role_name(physical_role)
    expected = plans / str(team) / f"{role}_turn{int(turn)}.md"
    return _display_path(expected, root)


def _validated_report_location(
    handoff: str,
    *,
    repository_root: str | Path,
    plans_root: str | Path,
    team: str,
    physical_role: str,
    turn: int,
    task_id: str,
) -> tuple[Path, Path, Path]:
    root = Path(repository_root).expanduser().resolve()
    configured = Path(plans_root).expanduser()
    plans = (configured if configured.is_absolute() else root / configured).resolve()
    team_root = (plans / str(team)).resolve()
    role = _report_role_name(physical_role)
    canonical = team_root / f"{role}_turn{int(turn)}.md"
    legacy = team_root / f"{physical_role}_turn{int(turn)}_{task_id}.md"
    raw = Path(str(handoff).strip()).expanduser()
    unresolved = raw if raw.is_absolute() else root / raw
    candidate = Path(os.path.abspath(unresolved))
    try:
        candidate.relative_to(team_root)
    except ValueError as exc:
        raise RouteContractError("report path escapes the assigned team") from exc
    if candidate == legacy:
        return root, team_root, candidate
    if candidate != canonical:
        raise RouteContractError(
            f"report path must exactly match {_display_path(canonical, root)}"
        )
    matches = [
        path
        for path in team_root.glob(f"{role}_*turn{int(turn)}.md")
        if path.parent == team_root
    ]
    if matches and (len(matches) != 1 or Path(os.path.abspath(matches[0])) != canonical):
        raise RouteContractError("report role and turn must resolve to exactly one file in the assigned team")
    return root, team_root, candidate



def validate_file_report(
    handoff: str,
    *,
    repository_root: str | Path,
    plans_root: str | Path,
    team: str,
    physical_role: str,
    turn: int,
    task_id: str,
) -> ReportEvidence:
    """Validate and fingerprint one exact local workflow report artifact."""
    _, evidence = read_file_report(
        handoff,
        repository_root=repository_root,
        plans_root=plans_root,
        team=team,
        physical_role=physical_role,
        turn=turn,
        task_id=task_id,
    )
    if evidence.size == 0:
        raise RouteContractError("report file is empty")
    return evidence


def read_file_report(
    handoff: str,
    *,
    repository_root: str | Path,
    plans_root: str | Path,
    team: str,
    physical_role: str,
    turn: int,
    task_id: str,
    max_bytes: int | None = None,
) -> tuple[bytes, ReportEvidence]:
    """Read and fingerprint the exact report, including an empty file."""
    root, team_root, target = _validated_report_location(
        handoff,
        repository_root=repository_root,
        plans_root=plans_root,
        team=team,
        physical_role=physical_role,
        turn=turn,
        task_id=task_id,
    )
    if target.parent.resolve() != team_root:
        raise RouteContractError("report path must not traverse symlinks")
    if target.is_symlink():
        raise RouteContractError("report path must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(target, flags)
    except FileNotFoundError as exc:
        raise RouteContractError("report file is missing") from exc
    except OSError as exc:
        if target.is_symlink():
            raise RouteContractError("report path must not be a symlink") from exc
        raise RouteContractError("report file could not be opened safely") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise RouteContractError("report path must be a regular file")
        if max_bytes is not None and before.st_size > max_bytes:
            raise RouteContractError("report is too large for route recovery")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    if max_bytes is not None and len(data) > max_bytes:
        raise RouteContractError("report is too large for route recovery")
    if (
        before.st_dev != after.st_dev
        or before.st_ino != after.st_ino
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or len(data) != after.st_size
    ):
        raise RouteContractError("report file changed during validation")
    return data, ReportEvidence(
        _display_path(target, root),
        hashlib.sha256(data).hexdigest(),
        len(data),
    )


_HANDOFF_ABSOLUTE_MD = re.compile(
    r"[A-Za-z]:[\\/](?:[^\s\"'<>|\\/]+[\\/])*[^\s\"'<>|\\/]+\.md(?!\w)(?!\.\w)",
    re.IGNORECASE,
)
_HANDOFF_POSIX_MD = re.compile(
    r"(?<![\w:/.-])((?:/[^\s\"'<>|/]+)+\.md)(?!\w)(?!\.\w)", re.IGNORECASE
)
_HANDOFF_RELATIVE_MD = re.compile(
    r"(?<![\w.\\/-])((?:[\w.-]+[\\/])+[\w.-]+\.md)(?!\w)(?!\.\w)", re.IGNORECASE
)


def handoff_report_evidence(
    handoff: str,
    *,
    repository_root: str | Path,
    modified_after: float | None = None,
) -> ReportEvidence | None:
    """Fingerprint the single report file a free-form handoff references.

    Solo tasks keep a minimal route contract: on DONE the agent names its
    result in the handoff, which may point at the report file it wrote.
    Register that file only when exactly one candidate validates as a
    regular, non-empty Markdown file inside the repository. When
    ``modified_after`` (epoch seconds) is given, only files modified at
    or after it qualify, so a merely cited pre-existing file is not
    mistaken for this hop's report.
    """
    root = Path(repository_root).expanduser().resolve()
    candidates: list[Path] = []
    seen: set[str] = set()
    for match in _HANDOFF_ABSOLUTE_MD.finditer(str(handoff or "")):
        raw = match.group(0)
        if raw.lower() not in seen:
            seen.add(raw.lower())
            candidates.append(Path(raw))
    for match in _HANDOFF_POSIX_MD.finditer(str(handoff or "")):
        raw = match.group(1)
        if raw.lower() not in seen:
            seen.add(raw.lower())
            candidates.append(Path(raw))
    for match in _HANDOFF_RELATIVE_MD.finditer(str(handoff or "")):
        raw = match.group(1)
        if raw.lower() not in seen:
            seen.add(raw.lower())
            candidates.append(root / raw)
    validated: dict[str, ReportEvidence] = {}
    for candidate in candidates:
        try:
            target = candidate.resolve()
            target.relative_to(root)
            if target.is_symlink() or not target.is_file():
                continue
            info = target.stat()
            if info.st_size <= 0 or info.st_size > 10_000_000:
                continue
            if (
                modified_after is not None
                and info.st_mtime < modified_after - 2.0
            ):
                continue
            data = target.read_bytes()
        except (OSError, RuntimeError, ValueError):
            continue
        if not data:
            continue
        display = _display_path(target, root)
        validated[display] = ReportEvidence(
            display,
            hashlib.sha256(data).hexdigest(),
            len(data),
        )
    if len(validated) != 1:
        return None
    return next(iter(validated.values()))


def materialize_inline_report(
    report: str,
    *,
    expected_report_path: str,
    repository_root: str | Path,
    plans_root: str | Path,
    team: str,
    physical_role: str,
    turn: int,
    task_id: str,
) -> ReportEvidence:
    body = str(report)
    if not body.strip():
        raise RouteContractError("inline Markdown report must not be empty")
    expected_relative = expected_report_relative(
        plans_root=plans_root,
        repository_root=repository_root,
        team=team,
        physical_role=physical_role,
        turn=turn,
        task_id=task_id,
    )
    legacy_relative = (
        Path(expected_relative).parent
        / f"{physical_role}_turn{int(turn)}_{task_id}.md"
    ).as_posix()
    if str(expected_report_path).strip() not in {expected_relative, legacy_relative}:
        raise RouteContractError("inline expected report path is inconsistent")
    _root, team_root, target = _validated_report_location(
        str(expected_report_path).strip(),
        repository_root=repository_root,
        plans_root=plans_root,
        team=team,
        physical_role=physical_role,
        turn=turn,
        task_id=task_id,
    )
    if target.is_symlink():
        raise RouteContractError("report path must not be a symlink")
    data = body.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.with_suffix(target.suffix + ".lock")
    if lock.is_symlink():
        raise RouteContractError("report lock path must not be a symlink")
    temporary: Path | None = None
    try:
        with exclusive_file_lock(lock):
            if target.parent.resolve() != team_root or target.is_symlink():
                raise RouteContractError("report path must not traverse symlinks")
            if target.exists():
                if not target.is_file():
                    raise RouteContractError(
                        "inline report path already contains different content"
                    )
                existing = target.read_bytes()
                if existing != data:
                    try:
                        same_text = existing.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") == body.replace("\r\n", "\n").replace("\r", "\n")
                    except UnicodeDecodeError:
                        same_text = False
                    if not same_text:
                        raise RouteContractError(
                            "inline report path already contains different content"
                        )
                    data = existing
            else:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=target.parent,
                    prefix=target.name + ".",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
                temporary = None
                fsync_parent_directory(target)
    except OSError as exc:
        raise InlineReportMaterializationError(
            "inline report materialization failed"
        ) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return ReportEvidence(str(target), hashlib.sha256(data).hexdigest(), len(data))
