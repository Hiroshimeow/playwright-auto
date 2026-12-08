"""ChatGPT model and thinking-effort gate for owned CDPA pages."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import re
import time
from typing import Any, Mapping

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .chatgpt_errors import ModelVerificationError, PageOwnershipError
from .chatgpt_models import ChatGPTState

DEFAULT_MODEL_PREFERENCE = "5.6"
FALLBACK_MODEL_NAME = "Latest"
DEFAULT_THINKING_EFFORT = "xhigh"

@dataclass(frozen=True)
class ModelSpec:
    key: str
    aliases: tuple[str, ...]
    exact_title_patterns: tuple[str, ...]
    loose_title_patterns: tuple[str, ...] = ()
    parsed_versions: tuple[str, ...] = ()
    parsed_matches: tuple[tuple[str | None, str | None], ...] = ()
    fallback_key: str | None = None
    allowed_efforts: frozenset[str] = frozenset({"xhigh", "high", "pro"})


DEFAULT_MODEL_CATALOG: dict[str, ModelSpec] = {
    "5.6": ModelSpec(
        key="5.6",
        aliases=("5.6", "gpt-5.6", "gpt5.6", "5.6 sol", "gpt-5.6 sol"),
        exact_title_patterns=(r"^(?:gpt-5\.6(?:\s|$)|5\.6$)",),
        loose_title_patterns=(r"\bgpt-5\.6\b",),
        parsed_matches=(("5.6", None),),
        fallback_key="latest",
    ),
    "latest": ModelSpec(
        key="latest",
        aliases=("latest",),
        exact_title_patterns=(r"^latest$",),
        parsed_matches=((None, None), ("6", "Pro")),
    ),
    "6.2": ModelSpec(
        key="6.2",
        aliases=("6.2", "gpt-6.2", "gpt6.2"),
        exact_title_patterns=(r"^gpt-6\.2(?:\s|$)",),
        parsed_matches=(("6.2", None),),
    ),
    "6": ModelSpec(
        key="6",
        aliases=("6", "gpt-6", "gpt6"),
        exact_title_patterns=(r"^gpt-6(?:\s|$)",),
        parsed_matches=(("6", None),),
    ),
}

_THINKING_EFFORT_ALIASES = {
    "": DEFAULT_THINKING_EFFORT,
    "xhigh": "xhigh",
    "extra high": "xhigh",
    "extrahigh": "xhigh",
    "high": "high",
    "pro": "pro",
}

_EFFORT_LABELS = {
    "xhigh": "Extra High",
    "high": "High",
    "pro": "Pro",
}

_EFFORT_SLIDER_INDEX = {
    "Instant": 0,
    "Medium": 1,
    "High": 2,
    "Extra High": 3,
    "Pro": 4,
}

_PICKER_LABEL_PATTERN = re.compile(
    r"(?:Thinking effort )?(?:(?:GPT[- ]?)?(6\.2|5\.6|6)(?: Sol| Thinking)? )?"
    r"(Extra High|High|Pro|Medium|Low|Instant)",
    re.IGNORECASE,
)

_INSPECT_FREE_THINK_JS = """() => {
  const visible = (element) => {
    if (!element) return false;
    const style = window.getComputedStyle(element);
    return Boolean(
      style &&
      style.visibility !== 'hidden' &&
      style.visibility !== 'collapse' &&
      (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
    );
  };
  const scope = document.querySelector('form') || document.body;
  if (!scope) return {count: 0, pressed: null, disabled: null};
  const collect = (root) => [...root.querySelectorAll('button')].filter((element) => {
    if (!visible(element)) return false;
    const text = (element.innerText || element.textContent || '').replace(/\\s+/g, ' ').trim();
    return text === 'Think';
  });
  let matches = collect(scope);
  if (matches.length === 0 && scope !== document.body) matches = collect(document);
  if (matches.length !== 1) {
    return {count: matches.length, pressed: null, disabled: null};
  }
  const button = matches[0];
  const dataState = (button.getAttribute('data-state') || '').toLowerCase();
  const pressed = button.getAttribute('aria-pressed') === 'true' ||
    button.getAttribute('aria-checked') === 'true' ||
    ['on', 'checked', 'active'].includes(dataState);
  return {
    count: 1,
    pressed: pressed ? 'true' : 'false',
    disabled: Boolean(button.disabled || button.getAttribute('aria-disabled') === 'true'),
  };
}"""

_INSPECT_OPEN_MODEL_RADIOS_JS = """() => {
  const visible = (element) => {
    if (!element) return false;
    if (element.closest('[aria-hidden="true"], [data-active="false"]')) return false;
    const style = window.getComputedStyle(element);
    return Boolean(
      style &&
      style.visibility !== 'hidden' &&
      style.visibility !== 'collapse' &&
      (element.offsetWidth || element.offsetHeight || element.getClientRects().length)
    );
  };
  const openMenus = [...document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]')].filter(visible);
  const scope = openMenus.length ? openMenus[openMenus.length - 1] : document;
  return [...scope.querySelectorAll('[role="menuitemradio"]')].map((element, index) => ({
    index,
    visible: visible(element),
    text: (element.innerText || element.textContent || '').trim(),
    checked: element.getAttribute('aria-checked') === 'true',
    disabled: element.getAttribute('aria-disabled') === 'true' || Boolean(element.disabled),
  })).filter((item) => item.visible);
}"""


@dataclass(frozen=True)
class ParsedPickerLabel:
    model_version: str | None
    effort: str


@dataclass(frozen=True)
class ModelRadioOption:
    index: int
    text: str
    checked: bool
    disabled: bool


def _catalog(catalog: Mapping[str, ModelSpec] | None = None) -> Mapping[str, ModelSpec]:
    selected = DEFAULT_MODEL_CATALOG if catalog is None else catalog
    if not isinstance(selected, Mapping) or not selected:
        raise ValueError("model catalog must not be empty")
    alias_owners: dict[str, str] = {}
    matcher_owners: dict[str, str] = {}
    allowed_efforts = frozenset({"xhigh", "high", "pro"})
    for key, spec in selected.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("model catalog keys must be non-empty strings")
        if not isinstance(spec, ModelSpec):
            raise ValueError(f"model catalog entry {key!r} must be ModelSpec")
        if spec.key != key:
            raise ValueError(f"model catalog key mismatch for {key!r}")
        if not spec.aliases or not all(isinstance(alias, str) and alias.strip() for alias in spec.aliases):
            raise ValueError(f"model catalog aliases malformed for {key!r}")
        if not spec.exact_title_patterns:
            raise ValueError(f"model catalog requires an exact matcher for {key!r}")
        for pattern in (*spec.exact_title_patterns, *spec.loose_title_patterns):
            if not isinstance(pattern, str) or not pattern:
                raise ValueError(f"model catalog matcher malformed for {key!r}")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"model catalog matcher malformed for {key!r}") from exc
            owner = matcher_owners.setdefault(pattern, key)
            if owner != key:
                raise ValueError(f"ambiguous model catalog matcher {pattern!r}")
        normalized_aliases = {key.lower(), *(" ".join(alias.strip().lower().split()) for alias in spec.aliases)}
        for alias in normalized_aliases:
            owner = alias_owners.setdefault(alias, key)
            if owner != key:
                raise ValueError(f"ambiguous model preference alias {alias!r}")
        if spec.fallback_key is not None and spec.fallback_key not in selected:
            raise ValueError(f"model catalog fallback {spec.fallback_key!r} for {key!r} is unknown")
        if not spec.allowed_efforts or not set(spec.allowed_efforts) <= allowed_efforts:
            raise ValueError(f"model catalog effort set malformed for {key!r}")
        if not all(isinstance(version, str) and version.strip() for version in spec.parsed_versions):
            raise ValueError(f"model catalog parsed_versions malformed for {key!r}")
        for parsed in spec.parsed_matches:
            if (
                not isinstance(parsed, tuple)
                or len(parsed) != 2
                or (parsed[0] is not None and not isinstance(parsed[0], str))
                or (parsed[1] is not None and not isinstance(parsed[1], str))
            ):
                raise ValueError(f"model catalog parsed_matches malformed for {key!r}")

    probes: set[str] = set()
    for key, spec in selected.items():
        for raw in (key, *spec.aliases):
            probe = " ".join(raw.strip().lower().split())
            if probe:
                probes.add(probe)
                if not probe.startswith("gpt-"):
                    probes.add(f"gpt-{probe}")
    for probe in probes:
        owners = {
            key
            for key, spec in selected.items()
            if any(
                re.search(pattern, probe, re.IGNORECASE)
                for pattern in (*spec.exact_title_patterns, *spec.loose_title_patterns)
            )
        }
        if len(owners) > 1:
            raise ValueError(
                f"overlapping model catalog matchers for {probe!r}: {sorted(owners)!r}"
            )

    for start in selected:
        seen: set[str] = set()
        current: str | None = start
        while current is not None:
            if current in seen:
                raise ValueError(f"model catalog fallback cycle detected from {start!r}")
            seen.add(current)
            current = selected[current].fallback_key
    return selected


def parse_model_catalog(value: object | None) -> dict[str, ModelSpec]:
    """Parse a strict JSON-compatible model catalog into validated model specs."""
    if value is None:
        return dict(DEFAULT_MODEL_CATALOG)
    if not isinstance(value, Mapping) or not value:
        raise ValueError("model catalog must be a non-empty object")

    allowed_fields = {
        "aliases",
        "exact_title_patterns",
        "loose_title_patterns",
        "parsed_versions",
        "parsed_matches",
        "fallback_key",
        "allowed_efforts",
    }

    def _string_tuple(raw: object, *, field: str, required: bool = False) -> tuple[str, ...]:
        if raw is None and not required:
            return ()
        if not isinstance(raw, (list, tuple)) or isinstance(raw, (str, bytes)):
            raise ValueError(f"model catalog {field} must be an array")
        result = tuple(str(item).strip() for item in raw if isinstance(item, str))
        if len(result) != len(raw) or any(not item for item in result) or (required and not result):
            raise ValueError(f"model catalog {field} must contain non-empty strings")
        return result

    parsed: dict[str, ModelSpec] = {}
    for raw_key, raw_entry in value.items():
        if not isinstance(raw_key, str) or not raw_key.strip() or raw_key != raw_key.strip():
            raise ValueError("model catalog keys must be non-empty trimmed strings")
        key = raw_key
        if not isinstance(raw_entry, Mapping):
            raise ValueError(f"model catalog entry {key!r} must be an object")
        unknown = set(raw_entry) - allowed_fields
        if unknown:
            raise ValueError(
                f"unknown model catalog fields for {key!r}: {sorted(map(str, unknown))!r}"
            )

        aliases = _string_tuple(raw_entry.get("aliases"), field=f"{key}.aliases", required=True)
        exact_patterns = _string_tuple(
            raw_entry.get("exact_title_patterns"),
            field=f"{key}.exact_title_patterns",
            required=True,
        )
        loose_patterns = _string_tuple(
            raw_entry.get("loose_title_patterns"),
            field=f"{key}.loose_title_patterns",
        )
        parsed_versions = _string_tuple(
            raw_entry.get("parsed_versions"),
            field=f"{key}.parsed_versions",
        )

        raw_matches = raw_entry.get("parsed_matches", ())
        if not isinstance(raw_matches, (list, tuple)) or isinstance(raw_matches, (str, bytes)):
            raise ValueError(f"model catalog {key}.parsed_matches must be an array")
        parsed_matches: list[tuple[str | None, str | None]] = []
        for item in raw_matches:
            if (
                not isinstance(item, (list, tuple))
                or len(item) != 2
                or (item[0] is not None and (not isinstance(item[0], str) or not item[0].strip()))
                or (item[1] is not None and (not isinstance(item[1], str) or not item[1].strip()))
            ):
                raise ValueError(f"model catalog {key}.parsed_matches entries must be [version, effort]")
            parsed_matches.append(
                (
                    item[0].strip() if isinstance(item[0], str) else None,
                    item[1].strip() if isinstance(item[1], str) else None,
                )
            )

        fallback_raw = raw_entry.get("fallback_key")
        if fallback_raw is not None and (
            not isinstance(fallback_raw, str) or not fallback_raw.strip()
        ):
            raise ValueError(f"model catalog {key}.fallback_key must be a non-empty string or null")
        fallback_key = fallback_raw.strip() if isinstance(fallback_raw, str) else None

        raw_efforts = raw_entry.get("allowed_efforts", ("xhigh", "high", "pro"))
        efforts = _string_tuple(
            raw_efforts,
            field=f"{key}.allowed_efforts",
            required=True,
        )
        allowed_efforts = frozenset(efforts)
        if not allowed_efforts <= {"xhigh", "high", "pro"}:
            raise ValueError(f"model catalog effort set malformed for {key!r}")

        parsed[key] = ModelSpec(
            key=key,
            aliases=aliases,
            exact_title_patterns=exact_patterns,
            loose_title_patterns=loose_patterns,
            parsed_versions=parsed_versions,
            parsed_matches=tuple(parsed_matches),
            fallback_key=fallback_key,
            allowed_efforts=allowed_efforts,
        )

    return dict(_catalog(parsed))


def model_catalog_dom_rules(
    catalog: Mapping[str, ModelSpec] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return browser-safe matching rules from the same validated catalog."""
    selected = _catalog(catalog)
    return {
        key: {
            "exactPatterns": list(spec.exact_title_patterns),
            "loosePatterns": list(spec.loose_title_patterns),
            "fallbackKey": spec.fallback_key,
            "parsedMatches": [list(match) for match in spec.parsed_matches],
            "parsedVersions": list(spec.parsed_versions),
        }
        for key, spec in selected.items()
    }


def _model_spec(model_key: str, catalog: Mapping[str, ModelSpec] | None = None) -> ModelSpec:
    selected = _catalog(catalog)
    spec = selected.get(model_key)
    if spec is None or spec.key != model_key:
        raise ValueError(f"unknown model preference {model_key!r}")
    return spec


def normalize_model_preference(
    value: object | None,
    *,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> str:
    """Normalize a requested ChatGPT model preference using one reusable catalog."""
    selected = _catalog(catalog)
    raw = (
        DEFAULT_MODEL_PREFERENCE
        if value is None
        else " ".join(str(value).strip().lower().split())
    )
    if not raw:
        raw = DEFAULT_MODEL_PREFERENCE
    matches = {
        key
        for key, spec in selected.items()
        if raw == key.lower() or raw in {
            " ".join(alias.strip().lower().split()) for alias in spec.aliases
        }
    }
    if len(matches) > 1:
        raise ValueError(f"ambiguous model preference alias {raw!r}")
    if not matches:
        allowed = ", ".join(selected)
        raise ValueError(f"model_preference must be one of: {allowed}")
    return next(iter(matches))


def _validate_model_effort(
    model_preference: str,
    effort_key: str,
    *,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> None:
    spec = _model_spec(model_preference, catalog)
    if effort_key not in spec.allowed_efforts:
        raise ModelVerificationError(
            f"model_verification_blocked: effort {effort_key!r} unavailable for model {model_preference!r}",
            reason_code="effort_unavailable",
            retryable=False,
        )


def normalize_thinking_effort(value: object | None) -> str:
    """Normalize a requested ChatGPT thinking effort to xhigh, high, or pro."""
    if value is None:
        return DEFAULT_THINKING_EFFORT
    raw = " ".join(str(value).strip().lower().replace("_", " ").replace("-", " ").split())
    canonical = _THINKING_EFFORT_ALIASES.get(raw)
    if canonical is None:
        raise ValueError("thinking_effort must be one of: xhigh, high, pro")
    return canonical


def effort_label_for(effort_key: object | None) -> str:
    return _EFFORT_LABELS[normalize_thinking_effort(effort_key)]


def acceptable_effort_labels(effort_key: object | None) -> frozenset[str]:
    canonical = normalize_thinking_effort(effort_key)
    if canonical == "high":
        return frozenset({"High", "Extra High", "Pro"})
    if canonical == "pro":
        return frozenset({"Pro"})
    return frozenset({"Extra High", "Pro"})


def parse_model_picker_label(text: str) -> ParsedPickerLabel | None:
    """Read compact, expanded and GPT-prefixed model/effort labels."""
    normalized = " ".join(str(text or "").split())
    match = _PICKER_LABEL_PATTERN.fullmatch(normalized)
    if match is None:
        return None
    effort = next(
        (label for label in _EFFORT_SLIDER_INDEX if label.lower() == match[2].lower()),
        match[2],
    )
    return ParsedPickerLabel(model_version=match[1], effort=effort)


def _version_from_model_attr(value: object) -> str | None:
    """The selected model label can be hidden while only effort is visible."""
    normalized = str(value or "").strip().lower().replace("_", "-")
    # Prefer the longest numeric version so GPT-6.2 is never mistaken for GPT-6.
    match = re.search(r"(?<![a-z0-9])gpt[- ]?(5[-.]6|6[-.]2|6)(?![.\d])", normalized)
    return match[1].replace("-", ".") if match else None


def _parsed_matches_spec(parsed: ParsedPickerLabel, spec: ModelSpec) -> bool:
    if parsed.model_version in spec.parsed_versions:
        return True
    return any(
        parsed.model_version == version
        and (effort is None or parsed.effort == effort)
        for version, effort in spec.parsed_matches
    )


def _matches_model_preference(
    parsed: ParsedPickerLabel,
    *,
    model_preference: str,
    fallback_latest_active: bool,
    allow_latest_fallback: bool,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> bool:
    spec = _model_spec(model_preference, catalog)
    if model_preference == "latest":
        # Provider-default follows the currently selected version. A compact
        # label need not expose which provider model Latest resolves to.
        return True
    if _parsed_matches_spec(parsed, spec):
        return True
    if (fallback_latest_active or allow_latest_fallback) and spec.fallback_key:
        return _parsed_matches_spec(parsed, _model_spec(spec.fallback_key, catalog))
    return False


def _radio_exact_title_matches(
    text: str,
    model_key: str,
    *,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> bool:
    spec = _model_spec(model_key, catalog)
    first_line = " ".join(str(text or "").splitlines()[0:1]).strip().lower()
    return any(re.search(pattern, first_line, re.IGNORECASE) for pattern in spec.exact_title_patterns)


def _radio_matches_model(
    text: str,
    model_key: str,
    *,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> bool:
    if _radio_exact_title_matches(text, model_key, catalog=catalog):
        return True
    normalized = " ".join(str(text or "").lower().split())
    spec = _model_spec(model_key, catalog)
    return any(re.search(pattern, normalized, re.IGNORECASE) for pattern in spec.loose_title_patterns)


def _has_composer_draft(snapshot: Any) -> bool:
    return bool(
        str(getattr(snapshot, "composer_text", "") or "").strip()
        or getattr(snapshot, "attachment_markers", ())
    )


async def _verify_ownership_unchanged(client: Any, before: Any) -> None:
    after = await client.assert_ownership()
    for name in ("page_id", "page_role", "page_team", "page_task_id"):
        if getattr(after, name, None) != getattr(before, name, None):
            raise PageOwnershipError("owned page identity changed during model selection")


async def _record_verified(client: Any, detail: str) -> None:
    from .chatgpt import record_page_action

    await record_page_action(client.page, "model_gate", "verified", detail=detail)


async def _inspect_free_think(page: Any) -> dict[str, Any] | None:
    custom = getattr(page, "inspect_free_think", None)
    if callable(custom):
        return await custom()
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return None
    try:
        result = await evaluate(_INSPECT_FREE_THINK_JS)
    except Exception:
        return None
    return result if isinstance(result, dict) else None


async def _click_free_think(page: Any, timeout_ms: int) -> None:
    custom = getattr(page, "click_free_think", None)
    if callable(custom):
        await custom(timeout_ms=timeout_ms)
        return
    button = page.locator("form button").filter(has_text=re.compile(r"^\s*Think\s*$"))
    if await button.count() != 1:
        button = page.locator("button").filter(has_text=re.compile(r"^\s*Think\s*$"))
    await button.click(force=True, timeout=timeout_ms)


async def _ensure_free_think_locked(
    client: Any,
    snapshot: Any,
    info: dict[str, Any],
    *,
    allow_change: bool,
) -> str:
    count = int(info.get("count") or 0)
    if count != 1:
        raise ModelVerificationError(
            "model_verification_blocked: Think toggle is ambiguous or unavailable on Free tab"
        )
    if info.get("pressed") == "true":
        await _record_verified(client, "Think")
        return "Think"
    if not allow_change:
        raise ModelVerificationError(
            "model_verification_blocked: Free Think toggle is not enabled"
        )
    if _has_composer_draft(snapshot):
        raise ModelVerificationError(
            "model_verification_blocked: cannot enable Think with a composer draft"
        )
    if info.get("disabled"):
        raise ModelVerificationError(
            "model_verification_blocked: Free Think toggle is disabled"
        )
    action_timeout = min(max(int(getattr(client, "timeout_ms", 8_000) or 8_000), 1_000), 8_000)
    stage = "enable Free Think toggle"
    try:
        await _click_free_think(client.page, action_timeout)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            latest = await _inspect_free_think(client.page)
            if latest and latest.get("pressed") == "true":
                break
            await asyncio.sleep(0.05)
        else:
            raise ModelVerificationError(
                "model_verification_blocked: Think toggle activation not observable"
            )
        stage = "verify owned page after Think activation"
        await _verify_ownership_unchanged(client, snapshot)
    except (ModelVerificationError, PageOwnershipError):
        raise
    except Exception as exc:
        raise ModelVerificationError(
            f"model_verification_blocked: could not {stage} ({type(exc).__name__})"
        ) from exc
    await _record_verified(client, "Think")
    return "Think"


async def _read_paid_picker(
    picker: Any, *, timeout_ms: int = 2_000
) -> ParsedPickerLabel | None:
    try:
        if await picker.count() != 1 or not await picker.is_visible():
            return None
        try:
            raw_text = await picker.inner_text(timeout=timeout_ms)
        except TypeError:
            raw_text = await picker.inner_text()
        text = " ".join(str(raw_text or "").split())
    except Exception:
        return None
    return parse_model_picker_label(text)


async def _read_paid_picker_dom(
    page: Any, picker: Any, *, timeout_ms: int = 2_000
) -> ParsedPickerLabel | None:
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        with suppress(Exception):
            info = await evaluate(_READ_PICKER_DOM_JS)
            if isinstance(info, dict) and "count" in info and "visible" in info:
                if info.get("count") != 1 or not info.get("visible"):
                    return None
                parsed = parse_model_picker_label(str(info.get("text") or ""))
                label_version = _version_from_model_attr(info.get("labelAttr"))
                if parsed is None:
                    # The page may render just the model name; an exact selected
                    # effort attribute is stronger evidence than stale button copy.
                    effort_attr = str(info.get("effortAttr") or "").strip().lower()
                    effort = _EFFORT_LABELS.get(effort_attr)
                    if label_version is not None and effort is not None:
                        return ParsedPickerLabel(label_version, effort)
                    return None
                if parsed.model_version is None and label_version is not None:
                    return ParsedPickerLabel(model_version=label_version, effort=parsed.effort)
                return parsed
    return await _read_paid_picker(picker, timeout_ms=timeout_ms)


async def _click_with_optional_force(
    locator: Any,
    timeout_ms: int,
    *,
    force: bool = False,
) -> None:
    try:
        if force:
            await locator.click(force=True, timeout=timeout_ms)
        else:
            await locator.click(timeout=timeout_ms)
    except TypeError:
        await locator.click()
    except Exception:
        if force:
            raise
        await locator.click(force=True, timeout=timeout_ms)


async def _scroll_into_view_if_supported(locator: Any, timeout_ms: int) -> None:
    scroll = getattr(locator, "scroll_into_view_if_needed", None)
    if callable(scroll):
        with suppress(Exception):
            await scroll(timeout=timeout_ms)


async def _press_with_optional_timeout(locator: Any, key: str, timeout_ms: int) -> None:
    try:
        await locator.press(key, timeout=timeout_ms)
    except TypeError:
        await locator.press(key)


async def _wait_for_count(locator: Any, expected: int = 1, *, timeout_seconds: float = 1.5) -> int:
    deadline = time.monotonic() + timeout_seconds
    count = await locator.count()
    while count != expected and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        count = await locator.count()
    return count


_POWER_ACTIVE_JS = """() => {
  const menus = [...document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]')];
  const scope = menus.length ? menus[menus.length - 1] : document;
  const el = scope.querySelector('[role="menuitem"][aria-label="Power"]');
  if (!el || el.closest('[aria-hidden="true"], [data-active="false"], [inert]')) return false;
  const style = window.getComputedStyle(el);
  if (!style || style.visibility === 'hidden' || style.visibility === 'collapse') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}"""


async def _is_power_active(page: Any, power: Any) -> bool:
    if await power.count() < 1:
        return False
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        try:
            return bool(await evaluate(_POWER_ACTIVE_JS))
        except Exception:
            return False
    return await power.count() == 1


async def _wait_for_power_active(page: Any, power: Any, *, timeout_seconds: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout_seconds
    if await _is_power_active(page, power):
        return True
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if await _is_power_active(page, power):
            return True
    return False


async def _read_open_model_radios(page: Any) -> tuple[list[ModelRadioOption], Any]:
    """Return visible radio options inside the active model-picker menu."""
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            raw = await evaluate(_INSPECT_OPEN_MODEL_RADIOS_JS)
            if raw:
                options = [
                    ModelRadioOption(
                        index=int(item["index"]),
                        text=str(item["text"]),
                        checked=bool(item["checked"]),
                        disabled=bool(item["disabled"]),
                    )
                    for item in raw
                ]
                open_menus = page.locator('[role="menu"][data-radix-menu-content][data-state="open"]')
                scope = open_menus.last if await open_menus.count() > 0 else page
                return options, scope.locator('[role="menuitemradio"]')
            await asyncio.sleep(0.05)
        return [], None
    custom = getattr(page, "read_model_radios", None)
    if callable(custom):
        return await custom()
    return [], None


_READ_PICKER_DOM_JS = """() => {
  const btns = [...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')].filter((btn) => {
    const st = window.getComputedStyle(btn);
    const rect = btn.getBoundingClientRect();
    return st && st.visibility !== 'hidden' && st.visibility !== 'collapse'
      && st.display !== 'none' && rect.width > 0 && rect.height > 0;
  });
  if (btns.length !== 1) return {count: btns.length, visible: false};
  const btn = btns[0];
  let r = btn.getBoundingClientRect();
  if (r.top < 0 || r.bottom > window.innerHeight || r.left < 0 || r.right > window.innerWidth) {
    btn.scrollIntoView({block: 'nearest', inline: 'nearest'});
    r = btn.getBoundingClientRect();
  }
  const labelEl = btn.querySelector('[data-model-selection-label]');
  return {
    count: 1,
    visible: true,
    text: (btn.innerText || btn.textContent || '').replace(/\\s+/g, ' ').trim(),
    expanded: btn.getAttribute('aria-expanded'),
    labelAttr: labelEl ? labelEl.getAttribute('data-model-selection-label') : null,
    effortAttr: btn.getAttribute('data-selected-reasoning-effort'),
    openMenus: document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]').length,
    x: r.left + r.width / 2,
    y: r.top + r.height / 2,
  };
}"""

_INSPECT_MENU_DOM_JS = """() => {
  const inactive = (el) => !el || Boolean(el.closest('[aria-hidden="true"], [data-active="false"], [inert]'));
  const vis = (el) => {
    if (!el || inactive(el)) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.visibility === 'hidden' || st.visibility === 'collapse' || st.display === 'none') {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const menus = [...document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]')].filter(vis);
  if (!menus.length) return {open: false, toggle: null, power: null, radios: []};
  const menu = menus[menus.length - 1];
  const mr = menu.getBoundingClientRect();
  const inside = (r) => r.left >= mr.left - 4 && r.right <= mr.right + 4;
  const toggleEl = menu.querySelector('[role="menuitem"][aria-label="Select model"]');
  const powerEl = menu.querySelector('[role="menuitem"][aria-label="Power"]');
  const sliderEl = powerEl ? powerEl.querySelector('[role="slider"]') : null;
  const toggle = vis(toggleEl) ? (() => {
    const r = toggleEl.getBoundingClientRect();
    return {x: r.left + r.width / 2, y: r.top + r.height / 2, inside: inside(r), active: !inactive(toggleEl)};
  })() : null;
  const power = vis(powerEl) ? (() => {
    const r = powerEl.getBoundingClientRect();
    const rawVal = sliderEl ? sliderEl.getAttribute('aria-valuenow') : null;
    return {
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      val: rawVal !== null ? Number(rawVal) : null,
      inside: inside(r),
      active: !inactive(powerEl),
    };
  })() : null;
  const radios = [...menu.querySelectorAll('[role="menuitemradio"]')].filter(vis).map((el, index) => {
    const r = el.getBoundingClientRect();
    return {
      index,
      text: (el.innerText || el.textContent || '').trim(),
      checked: el.getAttribute('aria-checked') === 'true',
      disabled: el.getAttribute('aria-disabled') === 'true' || Boolean(el.disabled),
      x: r.left + r.width / 2,
      y: r.top + r.height / 2,
      inside: inside(r),
      active: !inactive(el),
    };
  });
  return {open: true, toggle, power, radios};
}"""

_FOCUS_CONTROL_DOM_JS = """(spec) => {
  const vis = (el) => {
    if (!el) return false;
    if (el.closest('[aria-hidden="true"], [data-active="false"], [inert]')) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.visibility === 'hidden' || st.visibility === 'collapse' || st.display === 'none') {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  let el = null;
  if (spec.kind === 'picker') {
    const btns = [...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')];
    if (btns.length === 1 && vis(btns[0])) {
      el = btns[0];
      el.scrollIntoView({block: 'nearest', inline: 'nearest'});
    }
  } else {
    const menus = [...document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]')].filter(vis);
    const scope = menus.length ? menus[menus.length - 1] : null;
    if (scope) {
      if (spec.kind === 'toggle') {
        const candidate = scope.querySelector('[role="menuitem"][aria-label="Select model"]');
        if (vis(candidate)) el = candidate;
      } else if (spec.kind === 'power') {
        const candidate = scope.querySelector('[role="menuitem"][aria-label="Power"]');
        if (vis(candidate)) el = candidate;
      } else if (spec.kind === 'radio') {
        const radios = [...scope.querySelectorAll('[role="menuitemradio"]')].filter(vis);
        el = radios[spec.index] || null;
      }
    }
  }
  if (!el) return false;
  el.focus();
  return document.activeElement === el || el.contains(document.activeElement);
}"""


def _supports_direct_browser_interaction(page: Any) -> bool:
    mouse = getattr(page, "mouse", None)
    keyboard = getattr(page, "keyboard", None)
    return bool(
        callable(getattr(page, "evaluate", None))
        and mouse is not None
        and callable(getattr(mouse, "click", None))
        and keyboard is not None
        and callable(getattr(keyboard, "press", None))
    )


def _choose_model_radio(
    options: list[ModelRadioOption],
    model_preference: str,
    *,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> tuple[ModelRadioOption, bool]:
    spec = _model_spec(model_preference, catalog)
    exact = [
        option
        for option in options
        if not option.disabled
        and _radio_exact_title_matches(option.text, model_preference, catalog=catalog)
    ]
    if len(exact) == 1:
        return exact[0], False
    if len(exact) > 1:
        raise ModelVerificationError(
            f"model_verification_blocked: requested model {model_preference!r} is ambiguous",
            reason_code="model_ambiguous",
            retryable=False,
        )
    loose = [
        option
        for option in options
        if not option.disabled
        and _radio_matches_model(option.text, model_preference, catalog=catalog)
    ]
    if len(loose) == 1:
        return loose[0], False
    if len(loose) > 1:
        raise ModelVerificationError(
            f"model_verification_blocked: requested model {model_preference!r} is ambiguous",
            reason_code="model_ambiguous",
            retryable=False,
        )
    if spec.fallback_key:
        fallback = [
            option
            for option in options
            if not option.disabled
            and _radio_matches_model(option.text, spec.fallback_key, catalog=catalog)
        ]
        if len(fallback) == 1:
            return fallback[0], True
        if len(fallback) > 1:
            raise ModelVerificationError(
                f"model_verification_blocked: fallback model {spec.fallback_key!r} is ambiguous",
                reason_code="model_ambiguous",
                retryable=False,
            )
    raise ModelVerificationError(
        f"model_verification_blocked: requested model {model_preference!r} unavailable",
        reason_code="model_unavailable",
        retryable=False,
    )


async def _poll_until(
    probe_fn: Any,
    *,
    timeout_seconds: float,
    interval: float = 0.05,
) -> Any:
    deadline = time.monotonic() + timeout_seconds
    result = await probe_fn()
    while not result and time.monotonic() < deadline:
        await asyncio.sleep(interval)
        result = await probe_fn()
    return result


async def _select_paid_model_if_supported(
    client: Any,
    page: Any,
    *,
    model_preference: str,
    action_timeout: int,
    parsed: ParsedPickerLabel | None = None,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> bool:
    """Switch model via the 'Select model' submenu; returns True if submenu handled it."""
    spec = _model_spec(model_preference, catalog)
    toggle = page.locator('[role="menuitem"][aria-label="Select model"]')
    if await toggle.count() != 1:
        primary_match = parsed is not None and _parsed_matches_spec(parsed, spec)
        fallback_match = bool(
            parsed is not None
            and spec.fallback_key
            and _parsed_matches_spec(parsed, _model_spec(spec.fallback_key, catalog))
        )
        if not primary_match and not fallback_match:
            raise ModelVerificationError(
                f"model_verification_blocked: requested model {model_preference!r} unavailable",
                reason_code="model_unavailable",
                retryable=False,
            )
        client._fallback_model_active = bool(fallback_match and not primary_match)
        return False
    # Normal click honors Radix pointer/focus transitions without closing the menu prematurely.
    await _click_with_optional_force(toggle, action_timeout)
    options, radios_locator = await _read_open_model_radios(page)
    if not options or radios_locator is None:
        raise ModelVerificationError("model_verification_blocked: model list unavailable")

    chosen, fallback_used = _choose_model_radio(
        options,
        model_preference,
        catalog=catalog,
    )
    await _click_with_optional_force(radios_locator.nth(chosen.index), action_timeout)
    client._fallback_model_active = fallback_used
    return True


async def _wait_until_simple_slider_ready(slider: Any, *, timeout_seconds: float = 1.5) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if await slider.count() == 1 and await slider.get_attribute("aria-valuenow") is not None:
                return
        except Exception:
            pass
        await asyncio.sleep(0.05)


async def _slider_value(get_attr: Any, action_timeout: int) -> str | None:
    try:
        return await get_attr("aria-valuenow", timeout=action_timeout)
    except TypeError:
        return await get_attr("aria-valuenow")


async def _adjust_power_slider(
    power: Any,
    slider: Any,
    *,
    target_effort: str,
    action_timeout: int,
) -> None:
    target_index = _EFFORT_SLIDER_INDEX[target_effort]
    focus = getattr(power, "focus", None)
    if callable(focus):
        with suppress(Exception):
            await focus(timeout=action_timeout)
    get_attr = getattr(slider, "get_attribute", None)
    if not callable(get_attr):
        # Legacy test doubles implement only press("ArrowRight") without aria-valuenow.
        await _press_with_optional_timeout(power, "ArrowRight", action_timeout)
        return
    raw_value = await _slider_value(get_attr, action_timeout)
    if raw_value is None:
        await _press_with_optional_timeout(power, "ArrowRight", action_timeout)
        return
    for _ in range(6):
        current = int(await _slider_value(get_attr, action_timeout))
        if current == target_index:
            return
        key = "ArrowRight" if current < target_index else "ArrowLeft"
        await _press_with_optional_timeout(power, key, action_timeout)
        await asyncio.sleep(0.1)
    if int(await _slider_value(get_attr, action_timeout)) != target_index:
        raise ModelVerificationError(
            f"model_verification_blocked: {target_effort} slider step unreachable"
        )


def _is_retryable_picker_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, PlaywrightTimeoutError)):
        return True
    if isinstance(exc, ModelVerificationError):
        if not getattr(exc, "retryable", True):
            return False
        msg = str(exc)
        return not ("requested model " in msg and " unavailable" in msg)
    return False


async def _is_menu_closed(page: Any, picker: Any | None = None) -> bool:
    open_menu = page.locator('[role="menu"][data-radix-menu-content][data-state="open"]')
    with suppress(Exception):
        if await open_menu.count() > 0:
            return False
    if picker is not None:
        get_attr = getattr(picker, "get_attribute", None)
        if callable(get_attr):
            with suppress(Exception):
                if await get_attr("aria-expanded") == "true":
                    return False
    return True


async def _close_picker_menu(
    page: Any,
    power: Any,
    action_timeout: int,
    picker: Any | None = None,
) -> None:
    if await _is_menu_closed(page, picker):
        return
    keyboard = getattr(page, "keyboard", None)
    has_keyboard = keyboard is not None and callable(getattr(keyboard, "press", None))
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        with suppress(Exception):
            await evaluate("""() => {
              const menus = document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]');
              const target = menus.length ? menus[menus.length - 1] : document.activeElement;
              if (target) {
                target.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, cancelable: true}));
              }
            }""")
    if has_keyboard:
        with suppress(Exception):
            await keyboard.press("Escape")
    elif await power.count() == 1:
        with suppress(Exception):
            await _press_with_optional_timeout(power, "Escape", min(action_timeout, 1_500))
    deadline = time.monotonic() + 0.6
    while time.monotonic() < deadline:
        if await _is_menu_closed(page, picker):
            return
        await asyncio.sleep(0.04)
    if has_keyboard:
        with suppress(Exception):
            await keyboard.press("Escape")


_DOM_DIRECT_SWITCH_JS = """async ({modelPreference, modelRules, targetEffort, needsModelSwitch, targetIndex, timeoutMs}) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const deadline = Date.now() + Math.max(timeoutMs || 4500, 1500);
  const btns = [...document.querySelectorAll('button[aria-label="Select ChatGPT model"]')];
  if (btns.length !== 1) {
    return {supported: true, ok: false, reason_code: 'power_menu_unavailable', retryable: true, message: 'model_verification_blocked: Power menu unavailable'};
  }
  const btn = btns[0];
  const isBtnVisible = () => {
    const st = window.getComputedStyle(btn);
    if (!st || st.visibility === 'hidden' || st.visibility === 'collapse') return false;
    const r = btn.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  if (!isBtnVisible()) {
    return {supported: true, ok: false, reason_code: 'power_menu_unavailable', retryable: true, message: 'model_verification_blocked: Power menu unavailable'};
  }
  const openMenu = () => {
    const menus = [...document.querySelectorAll('[role="menu"][data-radix-menu-content][data-state="open"]')];
    return menus.length ? menus[menus.length - 1] : null;
  };
  const inactive = (el) => !el || Boolean(el.closest('[aria-hidden="true"], [data-active="false"], [inert]'));
  const firePointerOpen = () => {
    btn.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, cancelable: true, composed: true,
      pointerId: 1, pointerType: 'mouse', isPrimary: true, button: 0, buttons: 1,
    }));
    btn.dispatchEvent(new PointerEvent('pointerup', {
      bubbles: true, cancelable: true, composed: true,
      pointerId: 1, pointerType: 'mouse', isPrimary: true, button: 0, buttons: 0,
    }));
  };
  const closeMenu = async () => {
    for (let i = 0; i < 16 && (openMenu() || btn.getAttribute('aria-expanded') === 'true'); i++) {
      const m = openMenu() || btn;
      m.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, cancelable: true}));
      await sleep(35);
    }
  };
  const waitMenu = async (allowRadios) => {
    await closeMenu();
    if (Date.now() >= deadline) return null;
    firePointerOpen();
    let backedUp = false;
    const openStart = Date.now();
    while (Date.now() < deadline) {
      const m = openMenu();
      if (m) {
        const pwr = m.querySelector('[role="menuitem"][aria-label="Power"]');
        const sl = pwr ? pwr.querySelector('[role="slider"]') : null;
        if (pwr && !inactive(pwr) && sl && sl.getAttribute('aria-valuenow') !== null) return m;
        if (allowRadios) {
          const tgl = m.querySelector('[role="menuitem"][aria-label="Select model"]');
          const rds = [...m.querySelectorAll('[role="menuitemradio"]')].filter((r) => !inactive(r));
          if ((tgl && !inactive(tgl)) || rds.length) return m;
        }
      }
      if (!backedUp && Date.now() - openStart > 260) {
        backedUp = true;
        btn.focus({preventScroll: true});
        btn.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));
      }
      await sleep(30);
    }
    return null;
  };
  const ruleFor = (key) => (
    modelRules && typeof modelRules === 'object' && modelRules[key] ? modelRules[key] : null
  );
  const matchPatterns = (patterns, text) => {
    try {
      return (patterns || []).some((pattern) => new RegExp(pattern, 'i').test(text));
    } catch (_) {
      return false;
    }
  };
  const exactMatch = (text, key) => {
    const rule = ruleFor(key);
    if (!rule) return false;
    const first = ((text || '').split(/\\r?\\n/)[0] || '').trim().toLowerCase();
    return matchPatterns(rule.exactPatterns, first);
  };
  const textMatch = (text, key) => {
    if (exactMatch(text, key)) return true;
    const rule = ruleFor(key);
    if (!rule) return false;
    const norm = (text || '').toLowerCase().replace(/\\s+/g, ' ').trim();
    return matchPatterns(rule.loosePatterns, norm);
  };
  const parsePickerLabel = (text) => {
    const norm = (text || '').replace(/\\s+/g, ' ').trim();
    const match = norm.match(/^(?:Thinking effort )?(?:(?:GPT[- ]?)?(6\\.2|5\\.6|6)(?: Sol| Thinking)? )?(Extra High|High|Pro|Medium|Low|Instant)$/i);
    if (!match) return null;
    const effort = ({'extra high':'Extra High', high:'High', pro:'Pro', medium:'Medium', low:'Low', instant:'Instant'})[match[2].toLowerCase()];
    return {version: match[1] || null, effort};
  };
  const parsedRuleMatches = (parsed, key) => {
    const rule = ruleFor(key);
    if (!parsed || !rule) return false;
    if ((rule.parsedVersions || []).includes(parsed.version)) return true;
    return (rule.parsedMatches || []).some(([version, effort]) => (
      parsed.version === version && (effort === null || parsed.effort === effort)
    ));
  };
  const chooseUnique = (items, key) => {
    const exact = items.filter((item) => exactMatch(item.innerText || item.textContent, key));
    if (exact.length > 1) return {item: null, ambiguous: true};
    if (exact.length === 1) return {item: exact[0], ambiguous: false};
    const loose = items.filter((item) => textMatch(item.innerText || item.textContent, key));
    if (loose.length > 1) return {item: null, ambiguous: true};
    return {item: loose.length === 1 ? loose[0] : null, ambiguous: false};
  };
  const isDisabled = (el) => el.getAttribute('aria-disabled') === 'true' || Boolean(el.disabled);

  let menu = await waitMenu(needsModelSwitch);
  if (!menu) {
    await closeMenu();
    return {supported: true, ok: false, reason_code: 'power_menu_unavailable', retryable: true, message: 'model_verification_blocked: Power menu unavailable'};
  }
  let fallbackUsed = false;
  if (needsModelSwitch) {
    let radios = [...menu.querySelectorAll('[role="menuitemradio"]')].filter((r) => !inactive(r));
    if (!radios.length) {
      const toggle = menu.querySelector('[role="menuitem"][aria-label="Select model"]');
      if (!toggle || inactive(toggle)) {
        const curText = (btn.innerText || btn.textContent || '').replace(/\\s+/g, ' ').trim();
        const parsedCurrent = parsePickerLabel(curText);
        const rule = ruleFor(modelPreference);
        if (!rule) {
          await closeMenu();
          return {
            supported: true, ok: false, reason_code: 'model_unavailable', retryable: false,
            message: `model_verification_blocked: requested model '${modelPreference}' unavailable`,
          };
        }
        const primaryMatches = (
          parsedRuleMatches(parsedCurrent, modelPreference) || textMatch(curText, modelPreference)
        );
        const fallbackMatches = Boolean(
          rule.fallbackKey
          && (parsedRuleMatches(parsedCurrent, rule.fallbackKey) || textMatch(curText, rule.fallbackKey))
        );
        if (!primaryMatches && !fallbackMatches) {
          await closeMenu();
          return {
            supported: true, ok: false, reason_code: 'model_unavailable', retryable: false,
            message: `model_verification_blocked: requested model '${modelPreference}' unavailable`,
          };
        }
        fallbackUsed = !primaryMatches && fallbackMatches;
      } else {
        toggle.click();
        while (Date.now() < deadline) {
          menu = openMenu();
          radios = menu ? [...menu.querySelectorAll('[role="menuitemradio"]')].filter((r) => !inactive(r)) : [];
          if (radios.length) break;
          await sleep(30);
        }
        if (!radios.length) {
          await closeMenu();
          return {supported: true, ok: false, reason_code: 'model_list_unavailable', retryable: true, message: 'model_verification_blocked: model list unavailable'};
        }
      }
    }
    if (radios.length) {
      const enabled = radios.filter((r) => !isDisabled(r));
      const requested = chooseUnique(enabled, modelPreference);
      if (requested.ambiguous) {
        await closeMenu();
        return {
          supported: true, ok: false, reason_code: 'model_ambiguous', retryable: false,
          message: `model_verification_blocked: requested model '${modelPreference}' is ambiguous`,
        };
      }
      let chosen = requested.item;
      const requestedRule = ruleFor(modelPreference);
      if (!chosen && requestedRule && requestedRule.fallbackKey) {
        const fallback = chooseUnique(enabled, requestedRule.fallbackKey);
        if (fallback.ambiguous) {
          await closeMenu();
          return {
            supported: true, ok: false, reason_code: 'model_ambiguous', retryable: false,
            message: `model_verification_blocked: fallback model '${requestedRule.fallbackKey}' is ambiguous`,
          };
        }
        chosen = fallback.item;
        fallbackUsed = Boolean(chosen);
      }
      if (!chosen) {
        await closeMenu();
        return {
          supported: true, ok: false, reason_code: 'model_unavailable', retryable: false,
          message: `model_verification_blocked: requested model '${modelPreference}' unavailable`,
        };
      }
      chosen.click();
      while (Date.now() < deadline) {
        menu = openMenu();
        if (!menu) break;
        const activeRds = [...menu.querySelectorAll('[role="menuitemradio"]')].filter((r) => !inactive(r));
        const pwr = menu.querySelector('[role="menuitem"][aria-label="Power"]');
        const sl = pwr ? pwr.querySelector('[role="slider"]') : null;
        if (!activeRds.length && pwr && !inactive(pwr) && sl && sl.getAttribute('aria-valuenow') !== null) break;
        await sleep(30);
      }
      menu = openMenu();
      if (!menu) {
        menu = await waitMenu(false);
      }
    }
  }
  menu = openMenu();
  const power = menu ? menu.querySelector('[role="menuitem"][aria-label="Power"]') : null;
  const slider = power && !inactive(power) ? power.querySelector('[role="slider"]') : null;
  if (!slider || slider.getAttribute('aria-valuenow') === null) {
    await closeMenu();
    return {supported: true, ok: false, reason_code: 'effort_slider_unavailable', retryable: true, message: 'model_verification_blocked: Effort slider unavailable'};
  }
  slider.focus({preventScroll: true});
  let cur = Number(slider.getAttribute('aria-valuenow'));
  for (let step = 0; step < 6 && cur !== targetIndex; step++) {
    const key = cur < targetIndex ? 'ArrowRight' : 'ArrowLeft';
    const kc = cur < targetIndex ? 39 : 37;
    slider.dispatchEvent(new KeyboardEvent('keydown', {key, code: key, keyCode: kc, which: kc, bubbles: true, cancelable: true}));
    await sleep(35);
    cur = Number(slider.getAttribute('aria-valuenow'));
  }
  if (cur !== targetIndex) {
    await closeMenu();
    return {supported: true, ok: false, reason_code: 'slider_step_unreachable', retryable: true, message: `model_verification_blocked: ${targetEffort} slider step unreachable`};
  }
  await closeMenu();
  await sleep(40);
  const labelEl = btn.querySelector('[data-model-selection-label]');
  return {
    supported: true,
    ok: true,
    fallback_used: fallbackUsed,
    picker_text: (btn.innerText || btn.textContent || '').replace(/\\s+/g, ' ').trim(),
    label_attr: labelEl ? labelEl.getAttribute('data-model-selection-label') : null,
    effort_attr: btn.getAttribute('data-selected-reasoning-effort'),
  };
}"""


async def _run_dom_direct_attempt(
    client: Any,
    *,
    model_preference: str,
    target_effort: str,
    needs_model_switch: bool,
    wait_seconds: float,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> bool:
    result = await client.page.evaluate(
        _DOM_DIRECT_SWITCH_JS,
        {
            "modelPreference": model_preference,
            "modelRules": model_catalog_dom_rules(catalog),
            "targetEffort": target_effort,
            "needsModelSwitch": needs_model_switch,
            "targetIndex": _EFFORT_SLIDER_INDEX[target_effort],
            "timeoutMs": int(max(wait_seconds, 2.0) * 1000),
        },
    )
    if not isinstance(result, dict) or result.get("supported") is not True:
        return False
    if not result.get("ok"):
        raise ModelVerificationError(
            str(result.get("message") or "model_verification_blocked: Power menu unavailable"),
            reason_code=str(result.get("reason_code") or "model_verification_blocked"),
            retryable=bool(result.get("retryable", True)),
        )
    client._fallback_model_active = bool(result.get("fallback_used", False))
    return True


async def _activate_direct_control(
    page: Any,
    *,
    mode: str,
    kind: str,
    coords: tuple[float, float] | None = None,
    radio_index: int | None = None,
) -> None:
    if mode == "keyboard":
        spec: dict[str, Any] = {"kind": kind}
        if radio_index is not None:
            spec["index"] = radio_index
        if await page.evaluate(_FOCUS_CONTROL_DOM_JS, spec):
            await page.keyboard.press("Enter")
            return
    if coords is not None:
        await page.mouse.click(coords[0], coords[1])


async def _open_direct_paid_menu(
    page: Any,
    *,
    mode: str,
    wait_seconds: float,
    allow_radios: bool = False,
) -> dict[str, Any]:
    picker_info = await page.evaluate(_READ_PICKER_DOM_JS)
    if not picker_info or not picker_info.get("visible"):
        raise ModelVerificationError("model_verification_blocked: Power menu unavailable")

    def _ready(st: dict[str, Any] | None) -> bool:
        if not st or not st.get("open"):
            return False
        power = st.get("power")
        if power and power.get("val") is not None and (power.get("active", True) or power.get("inside")):
            return True
        return bool(allow_radios and st.get("radios"))

    if picker_info.get("expanded") == "true":
        existing = await page.evaluate(_INSPECT_MENU_DOM_JS)
        if _ready(existing):
            return existing
        await _close_picker_menu(page, page.locator('[role="menuitem"][aria-label="Power"]'), 2_000)
        picker_info = await page.evaluate(_READ_PICKER_DOM_JS)
        if not picker_info or not picker_info.get("visible"):
            raise ModelVerificationError("model_verification_blocked: Power menu unavailable")

    coords = (float(picker_info["x"]), float(picker_info["y"]))
    await _activate_direct_control(page, mode=mode, kind="picker", coords=coords)
    state = await _poll_until(
        lambda: _poll_direct_menu(page, _ready),
        timeout_seconds=min(wait_seconds, 2.0),
    )
    if not state:
        raise ModelVerificationError("model_verification_blocked: Power menu unavailable")
    return state


async def _poll_direct_menu(page: Any, predicate: Any) -> dict[str, Any] | None:
    st = await page.evaluate(_INSPECT_MENU_DOM_JS)
    return st if predicate(st) else None


async def _run_direct_paid_attempt(
    client: Any,
    *,
    mode: str,
    model_preference: str,
    target_effort: str,
    needs_model_switch: bool,
    wait_seconds: float,
    parsed: ParsedPickerLabel | None = None,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> None:
    page = client.page
    menu_state = await _open_direct_paid_menu(
        page, mode=mode, wait_seconds=wait_seconds, allow_radios=needs_model_switch
    )
    if needs_model_switch:
        if not menu_state.get("radios"):
            toggle = menu_state.get("toggle")
            if toggle is None:
                spec = _model_spec(model_preference, catalog)
                primary_match = parsed is not None and _parsed_matches_spec(parsed, spec)
                fallback_match = bool(
                    parsed is not None
                    and spec.fallback_key
                    and _parsed_matches_spec(parsed, _model_spec(spec.fallback_key, catalog))
                )
                if not primary_match and not fallback_match:
                    raise ModelVerificationError(
                        f"model_verification_blocked: requested model {model_preference!r} unavailable",
                        reason_code="model_unavailable",
                        retryable=False,
                    )
                client._fallback_model_active = bool(fallback_match and not primary_match)
            else:
                toggle_coords = (float(toggle["x"]), float(toggle["y"]))
                await _activate_direct_control(page, mode=mode, kind="toggle", coords=toggle_coords)

                def _radios_ready(st: dict[str, Any] | None) -> bool:
                    radios = (st or {}).get("radios") or []
                    return bool(radios and all(r.get("active", True) or r.get("inside") for r in radios))

                menu_state = await _poll_until(
                    lambda: _poll_direct_menu(page, _radios_ready),
                    timeout_seconds=min(wait_seconds, 2.0),
                )
                if not menu_state:
                    raise ModelVerificationError("model_verification_blocked: model list unavailable")
        raw_radios = menu_state.get("radios") or []
        if raw_radios:
            options = [
                ModelRadioOption(
                    index=int(item["index"]),
                    text=str(item["text"]),
                    checked=bool(item["checked"]),
                    disabled=bool(item["disabled"]),
                )
                for item in raw_radios
            ]
            chosen, fallback_used = _choose_model_radio(
                options,
                model_preference,
                catalog=catalog,
            )
            raw_chosen = next(item for item in raw_radios if int(item["index"]) == chosen.index)
            radio_coords = (float(raw_chosen["x"]), float(raw_chosen["y"]))
            await _activate_direct_control(
                page,
                mode=mode,
                kind="radio",
                coords=radio_coords,
                radio_index=chosen.index,
            )
            client._fallback_model_active = fallback_used

            def _after_radio_ready(st: dict[str, Any] | None) -> bool:
                if not st or not st.get("open"):
                    return True
                power = st.get("power")
                return bool(
                    not st.get("radios")
                    and power
                    and (power.get("active", True) or power.get("inside"))
                    and power.get("val") is not None
                )

            menu_state = await _poll_until(
                lambda: _poll_direct_menu(page, _after_radio_ready),
                timeout_seconds=wait_seconds,
            )
            if not menu_state or not menu_state.get("open"):
                menu_state = await _open_direct_paid_menu(page, mode=mode, wait_seconds=wait_seconds)

    power = menu_state.get("power") if menu_state else None
    if not power or power.get("val") is None:
        menu_state = await _poll_until(
            lambda: _poll_direct_menu(
                page,
                lambda st: bool(
                    st and st.get("open") and st.get("power") and st["power"].get("val") is not None
                ),
            ),
            timeout_seconds=1.5,
        )
        power = menu_state.get("power") if menu_state else None
    if not power or power.get("val") is None:
        raise ModelVerificationError("model_verification_blocked: Effort slider unavailable")

    target_index = _EFFORT_SLIDER_INDEX[target_effort]
    await page.evaluate(_FOCUS_CONTROL_DOM_JS, {"kind": "power"})
    current: int | None = int(power["val"])
    for _ in range(6):
        if current == target_index:
            break
        await page.keyboard.press("ArrowRight" if current < target_index else "ArrowLeft")
        await asyncio.sleep(0.06)
        latest = await page.evaluate(_INSPECT_MENU_DOM_JS)
        latest_power = (latest or {}).get("power")
        if not latest_power or latest_power.get("val") is None:
            current = None
            break
        current = int(latest_power["val"])
    if current != target_index:
        raise ModelVerificationError(
            f"model_verification_blocked: {target_effort} slider step unreachable"
        )
    await _close_picker_menu(page, page.locator('[role="menuitem"][aria-label="Power"]'), 2_000)


async def _open_locator_picker_menu(
    page: Any,
    picker: Any,
    power: Any,
    slider: Any,
    *,
    action_timeout: int,
    wait_seconds: float,
) -> None:
    click_timeout = min(action_timeout, 2_000)
    get_attr = getattr(picker, "get_attribute", None)
    if callable(get_attr):
        with suppress(Exception):
            if await get_attr("aria-expanded") == "true":
                await _close_picker_menu(page, power, action_timeout, picker=picker)
    await _scroll_into_view_if_supported(picker, click_timeout)
    # Main Radix picker trigger preserves force=True per existing contract; radios inside avoid force.
    await _click_with_optional_force(picker, click_timeout, force=True)
    if not await _wait_for_power_active(page, power, timeout_seconds=wait_seconds):
        expanded = None
        if callable(get_attr) and callable(getattr(page, "evaluate", None)):
            with suppress(Exception):
                expanded = await get_attr("aria-expanded")
        if expanded == "false":
            await _click_with_optional_force(picker, click_timeout, force=False)
        if not await _wait_for_power_active(page, power, timeout_seconds=wait_seconds):
            raise ModelVerificationError("model_verification_blocked: Power menu unavailable")
    if await _wait_for_count(slider, 1, timeout_seconds=wait_seconds) != 1:
        await _close_picker_menu(page, power, action_timeout, picker=picker)
        raise ModelVerificationError("model_verification_blocked: Effort slider unavailable")


async def _run_locator_paid_attempt(
    client: Any,
    picker: Any,
    power: Any,
    slider: Any,
    *,
    model_preference: str,
    target_effort: str,
    needs_model_switch: bool,
    parsed: ParsedPickerLabel | None,
    action_timeout: int,
    wait_seconds: float,
    catalog: Mapping[str, ModelSpec] | None = None,
) -> None:
    page = client.page
    await _open_locator_picker_menu(
        page, picker, power, slider, action_timeout=action_timeout, wait_seconds=wait_seconds
    )
    if needs_model_switch:
        switched = await _select_paid_model_if_supported(
            client,
            page,
            model_preference=model_preference,
            action_timeout=action_timeout,
            parsed=parsed,
            catalog=catalog,
        )
        if switched:
            menu_dismissed = False
            if callable(getattr(page, "evaluate", None)):
                get_attr = getattr(picker, "get_attribute", None)
                settle_deadline = time.monotonic() + 0.8
                while time.monotonic() < settle_deadline:
                    if await _is_power_active(page, power):
                        break
                    if callable(get_attr):
                        with suppress(Exception):
                            if await get_attr("aria-expanded") == "false":
                                menu_dismissed = True
                                break
                    await asyncio.sleep(0.05)
            if menu_dismissed or not await _wait_for_power_active(
                page,
                power,
                timeout_seconds=0.8 if callable(getattr(page, "evaluate", None)) else 1.0,
            ):
                await _open_locator_picker_menu(
                    page, picker, power, slider, action_timeout=action_timeout, wait_seconds=wait_seconds
                )
            await _wait_until_simple_slider_ready(slider)
    await _adjust_power_slider(
        power, slider, target_effort=target_effort, action_timeout=action_timeout
    )
    await _close_picker_menu(page, power, action_timeout, picker=picker)


async def _ensure_paid_picker_locked(
    client: Any,
    snapshot: Any,
    picker: Any,
    *,
    allow_change: bool,
) -> str:
    catalog = _catalog(getattr(client, "model_catalog", None))
    model_preference = normalize_model_preference(
        getattr(client, "target_model", None),
        catalog=catalog,
    )
    effort_key = normalize_thinking_effort(getattr(client, "target_effort", None))
    _validate_model_effort(model_preference, effort_key, catalog=catalog)
    target_effort = effort_label_for(effort_key)
    acceptable = acceptable_effort_labels(effort_key)
    has_draft = _has_composer_draft(snapshot)

    def _matches_target(label: ParsedPickerLabel | None, *, allow_fallback: bool = False) -> bool:
        return bool(
            label is not None
            and _matches_model_preference(
                label,
                model_preference=model_preference,
                fallback_latest_active=bool(getattr(client, "_fallback_model_active", False)),
                allow_latest_fallback=allow_fallback,
                catalog=catalog,
            )
        )

    action_timeout = min(max(int(getattr(client, "timeout_ms", 8_000) or 8_000), 1_000), 8_000)
    read_timeout = min(action_timeout, 2_000)
    parsed = await _read_paid_picker_dom(client.page, picker, timeout_ms=read_timeout)
    if parsed is None and allow_change and not has_draft:
        # Recover if a prior Radix menu was left open showing "Thinking effort".
        await _close_picker_menu(
            client.page,
            client.page.locator('[role="menuitem"][aria-label="Power"]'),
            read_timeout,
            picker=picker,
        )
        parsed = await _read_paid_picker_dom(client.page, picker, timeout_ms=read_timeout)

    if (
        parsed is not None
        and parsed.effort in acceptable
        and _matches_target(parsed, allow_fallback=not allow_change)
    ):
        # Already correct or stronger than requested. Do not reopen a Radix
        # picker merely to reproduce an exact label or downgrade effort.
        detail = f"{parsed.model_version} {parsed.effort}" if parsed.model_version else parsed.effort
        await _record_verified(client, detail)
        return parsed.effort

    if not allow_change:
        raise ModelVerificationError(
            f"model_verification_blocked: exact task tab does not show required {target_effort}",
            retryable=False,
        )
    # An unrecognized compact label is not proof that the model is wrong.
    # On a newly opened clean tab, attempt to select it from the real picker
    # instead of failing immediately on text parsing.
    if has_draft:
        raise ModelVerificationError(
            "model_verification_blocked: cannot switch model with a composer draft",
            reason_code="draft_conflict",
            retryable=False,
        )

    wait_seconds = min(max(action_timeout / 1000.0, 1.5), 3.0)
    power = client.page.locator('[role="menuitem"][aria-label="Power"]')
    slider = power.locator('[role="slider"]')
    direct_browser = _supports_direct_browser_interaction(client.page)
    strategies = (
        ("dom_direct", "keyboard", "mouse", "locator")
        if direct_browser
        else ("locator", "locator", "locator")
    )
    stage = "open model picker"

    try:
        for attempt, strategy in enumerate(strategies):
            if strategy in {"mouse", "locator"} and direct_browser:
                await _close_picker_menu(client.page, power, read_timeout, picker=picker)
                bring_to_front = getattr(client.page, "bring_to_front", None)
                if callable(bring_to_front):
                    with suppress(Exception):
                        await bring_to_front()
                await asyncio.sleep(0.2)
                settled = await _read_paid_picker_dom(client.page, picker, timeout_ms=read_timeout)
                if settled is not None and settled.effort == target_effort and _matches_target(settled, allow_fallback=False):
                    parsed = settled
                    break
                if settled is not None:
                    parsed = settled

            needs_model_switch = not _matches_target(parsed, allow_fallback=False)
            stage = f"select model and effort ({strategy})"
            try:
                if strategy == "dom_direct":
                    if not await _run_dom_direct_attempt(
                        client,
                        model_preference=model_preference,
                        target_effort=target_effort,
                        needs_model_switch=needs_model_switch,
                        wait_seconds=wait_seconds,
                        catalog=catalog,
                    ):
                        continue
                elif strategy in {"keyboard", "mouse"}:
                    await _run_direct_paid_attempt(
                        client,
                        mode=strategy,
                        model_preference=model_preference,
                        target_effort=target_effort,
                        needs_model_switch=needs_model_switch,
                        wait_seconds=wait_seconds,
                        parsed=parsed,
                        catalog=catalog,
                    )
                else:
                    await _run_locator_paid_attempt(
                        client,
                        picker,
                        power,
                        slider,
                        model_preference=model_preference,
                        target_effort=target_effort,
                        needs_model_switch=needs_model_switch,
                        parsed=parsed,
                        action_timeout=action_timeout,
                        wait_seconds=wait_seconds,
                        catalog=catalog,
                    )
            except (ModelVerificationError, TimeoutError, PlaywrightTimeoutError) as exc:
                await _close_picker_menu(client.page, power, read_timeout, picker=picker)
                if _is_retryable_picker_error(exc) and attempt < len(strategies) - 1:
                    await asyncio.sleep(0.25)
                    continue
                raise

            deadline = time.monotonic() + (1.2 if direct_browser else 1.0)
            updated = await _read_paid_picker_dom(client.page, picker, timeout_ms=read_timeout)
            while (
                updated is None
                or updated.effort != target_effort
                or not _matches_target(updated, allow_fallback=False)
            ) and time.monotonic() < deadline:
                await asyncio.sleep(0.08)
                updated = await _read_paid_picker_dom(client.page, picker, timeout_ms=read_timeout)
            if (
                updated is not None
                and updated.effort == target_effort
                and _matches_target(updated, allow_fallback=False)
            ):
                parsed = updated
                break
            parsed = updated or parsed
        else:
            if parsed is None or parsed.effort not in acceptable:
                raise ModelVerificationError(
                    f"model_verification_blocked: {target_effort} selection not observable"
                )
        if parsed is None or parsed.effort != target_effort or not _matches_target(parsed, allow_fallback=False):
            raise ModelVerificationError(
                f"model_verification_blocked: {target_effort} selection not observable"
            )
        stage = "verify owned page after model selection"
        await _verify_ownership_unchanged(client, snapshot)
    except (ModelVerificationError, PageOwnershipError):
        raise
    except Exception as exc:
        await _close_picker_menu(client.page, power, read_timeout, picker=picker)
        raise ModelVerificationError(
            f"model_verification_blocked: could not {stage} ({type(exc).__name__})"
        ) from exc

    detail = f"{parsed.model_version} {parsed.effort}" if parsed.model_version else parsed.effort
    await _record_verified(client, detail)
    return parsed.effort


async def ensure_model_and_effort_locked(
    client: Any,
    snapshot: Any,
    *,
    allow_change: bool = True,
) -> str | None:
    """Verify or configure model/thinking effort for Free Think or Paid picker UIs."""
    allow_change = (
        allow_change
        and not getattr(snapshot, "stop_visible", False)
        and getattr(snapshot, "state", None) is not ChatGPTState.RESPONDING
    )
    if not getattr(client, "model_effort_gate_required", False):
        # Gate not required: never touch the paid picker or fail closed on absence,
        # but opportunistically enable the Free-tier Think pill when it is the only control.
        try:
            optional_picker_count = await client.page.get_by_role(
                "button", name="Select ChatGPT model"
            ).count()
        except Exception:
            return None
        if optional_picker_count != 0:
            return None
        optional_info = await _inspect_free_think(client.page)
        if optional_info is None or int(optional_info.get("count") or 0) != 1:
            return None
        return await _ensure_free_think_locked(
            client, snapshot, optional_info, allow_change=allow_change
        )

    picker = client.page.get_by_role("button", name="Select ChatGPT model")
    picker_count = await picker.count()
    free_info = await _inspect_free_think(client.page) if picker_count == 0 else None
    if (
        allow_change
        and _supports_direct_browser_interaction(client.page)
        and picker_count == 0
        and (free_info is None or int(free_info.get("count") or 0) == 0)
    ):
        # Allow newly navigated SPA pages a short hydration settle before failing closed.
        hydrate_deadline = time.monotonic() + 1.5
        while time.monotonic() < hydrate_deadline:
            await asyncio.sleep(0.1)
            picker_count = await picker.count()
            if picker_count > 0:
                break
            free_info = await _inspect_free_think(client.page)
            if free_info is not None and int(free_info.get("count") or 0) > 0:
                break

    if picker_count > 1:
        raise ModelVerificationError(
            "model_verification_blocked: ambiguous model picker on task tab",
            reason_code="picker_ambiguous",
            retryable=False,
        )
    if picker_count == 1 and await picker.is_visible():
        return await _ensure_paid_picker_locked(
            client, snapshot, picker, allow_change=allow_change
        )

    if free_info is None:
        free_info = await _inspect_free_think(client.page)
    if free_info is not None and int(free_info.get("count") or 0) > 0:
        # A Free account has no paid model picker: its only meaningful
        # capability is Think. Never compare paid model/effort labels to Free UI,
        # even if a shared endpoint record still names a paid model.
        return await _ensure_free_think_locked(
            client, snapshot, free_info, allow_change=allow_change
        )

    raise ModelVerificationError(
        "model_verification_blocked: exact task tab model control is unavailable"
    )
