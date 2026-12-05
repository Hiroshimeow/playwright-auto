from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence


_ALLOWED_KEYS = frozenset({"composer", "submit", "send", "stop", "message", "new_chat", "model_picker"})


@dataclass(frozen=True)
class SelectorContract:
    key: str
    tag: str | None = None
    visible: bool = True
    enabled: bool = False
    role: str | None = None
    labels: tuple[str, ...] = ()
    testids: tuple[str, ...] = ()
    contenteditable: bool | None = None
    negative_terms: tuple[str, ...] = ()
    scope_selector: str | None = None

    def __post_init__(self) -> None:
        if self.key not in _ALLOWED_KEYS:
            raise ValueError(f"unsupported DOM-heal selector key: {self.key!r}")


@dataclass
class SelectorState:
    baseline_selector: str
    active_selector: str
    source: str = "baseline"
    evidence: dict[str, Any] | None = None
    consecutive_successes: int = 0
    consecutive_failures: int = 0
    generation: int = 0


AiCandidateProvider = Callable[[Mapping[str, Any]], Awaitable[Sequence[str | Mapping[str, Any]]]]


_INSPECT_SELECTOR_JS = r"""([selector, contract]) => {
  const nodes = [...document.querySelectorAll(selector)];
  const visible = (el) => {
    if (!el) return false;
    const style = getComputedStyle(el);
    return Boolean(
      style && style.visibility !== 'hidden' && style.visibility !== 'collapse' &&
      (el.offsetWidth || el.offsetHeight || el.getClientRects().length)
    );
  };
  const enabled = (el) => Boolean(
    el && !el.disabled && el.getAttribute('aria-disabled') !== 'true'
  );
  const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const semantic = (el) => {
    const aria = normalize(el?.getAttribute?.('aria-label'));
    const testid = normalize(el?.getAttribute?.('data-testid'));
    const text = normalize(el?.innerText || el?.textContent);
    const tag = normalize(el?.tagName);
    const role = normalize(el?.getAttribute?.('role'));
    const interactive = (
      ['button', 'a', 'input', 'textarea', 'select', 'option'].includes(tag) ||
      ['button', 'link', 'textbox', 'menuitem', 'tab', 'option'].includes(role) ||
      el?.getAttribute?.('contenteditable') === 'true'
    );
    const positive = normalize([
      aria || (interactive ? text : ''),
      testid
    ].join(' '));
    const negative = normalize([text, aria, testid].join(' '));
    return {positive, negative};
  };

  const matches = nodes.filter((el) => {
    if (contract.scope_selector && !el.closest(contract.scope_selector)) return false;
    if (contract.tag && el.tagName.toLowerCase() !== contract.tag.toLowerCase()) return false;
    if (contract.visible && !visible(el)) return false;
    if (contract.enabled && !enabled(el)) return false;
    if (contract.role && el.getAttribute('role') !== contract.role) return false;
    if (contract.contenteditable !== null &&
        (el.getAttribute('contenteditable') === 'true') !== contract.contenteditable) return false;
    const labels = semantic(el);
    if (contract.negative_terms.some((term) => labels.negative.includes(term.toLowerCase()))) return false;
    if (contract.labels.length &&
        !contract.labels.some((term) => labels.positive.includes(term.toLowerCase()))) return false;
    if (contract.testids.length) {
      const testid = el.getAttribute('data-testid') || '';
      if (!contract.testids.includes(testid)) return false;
    }
    return true;
  });
  const el = matches.length === 1 ? matches[0] : null;
  return {
    ok: matches.length === 1,
    count: matches.length,
    evidence: el ? {
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role'),
      label: el.getAttribute('aria-label'),
      testid: el.getAttribute('data-testid'),
      contenteditable: el.getAttribute('contenteditable'),
      visible: visible(el),
      enabled: enabled(el),
    } : {count: matches.length},
  };
}"""


_DISCOVER_SELECTOR_JS = r"""([baseline, contract]) => {
  /* DOM_HEAL_DISCOVER */
  const esc = (value) => CSS.escape(String(value));
  const visible = (el) => Boolean(
    el && getComputedStyle(el).visibility !== 'hidden' &&
    (el.offsetWidth || el.offsetHeight || el.getClientRects().length)
  );
  const scope = contract.scope_selector
    ? document.querySelector(contract.scope_selector)
    : document;
  if (!scope) return [];
  const tag = contract.tag || '*';
  const pool = [...scope.querySelectorAll(tag)].filter((el) => !contract.visible || visible(el));
  const out = [];
  const seen = new Set();
  const push = (selector, source, evidence) => {
    if (!selector || selector === baseline || seen.has(selector)) return;
    seen.add(selector);
    out.push({selector, source, evidence});
  };
  for (const el of pool) {
    const testid = el.getAttribute('data-testid');
    if (testid && (!contract.testids.length || contract.testids.includes(testid))) {
      push(`${tag}[data-testid="${esc(testid)}"]`, 'testid', {testid});
    }
    const role = el.getAttribute('role');
    const aria = el.getAttribute('aria-label');
    const ariaMatchesLabel = Boolean(
      aria && contract.labels.some((label) => aria.toLowerCase().includes(label.toLowerCase()))
    );
    if (
      role && aria &&
      (!contract.role || role === contract.role) &&
      (!contract.labels.length || ariaMatchesLabel)
    ) {
      push(`${tag}[role="${esc(role)}"][aria-label="${esc(aria)}"]`, 'role_label', {role, label: aria});
    }
    if (ariaMatchesLabel) {
      push(`${tag}[aria-label="${esc(aria)}"]`, 'aria_label', {label: aria});
    }
  }
  return out.slice(0, 12);
}"""


def _contract_payload(contract: SelectorContract) -> dict[str, Any]:
    return {
        "tag": contract.tag,
        "visible": contract.visible,
        "enabled": contract.enabled,
        "role": contract.role,
        "labels": list(contract.labels),
        "testids": list(contract.testids),
        "contenteditable": contract.contenteditable,
        "negative_terms": list(contract.negative_terms),
        "scope_selector": contract.scope_selector,
    }


class DomHealer:
    """Bounded selector recovery only; it never performs browser actions."""

    def __init__(
        self,
        contracts: Mapping[str, SelectorContract],
        *,
        ai_candidate_provider: AiCandidateProvider | None = None,
        failure_threshold: int = 2,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be positive")
        self._contracts = dict(contracts)
        for key, contract in self._contracts.items():
            if key != contract.key or key not in _ALLOWED_KEYS:
                raise ValueError(f"invalid DOM-heal contract key: {key!r}")
        self._ai_candidate_provider = ai_candidate_provider
        self._failure_threshold = int(failure_threshold)
        self._states: dict[str, SelectorState] = {}

    def state(self, key: str) -> SelectorState:
        return self._states[key]

    async def _inspect(
        self, page: Any, selector: str, contract: SelectorContract
    ) -> dict[str, Any]:
        raw = await page.evaluate(_INSPECT_SELECTOR_JS, [selector, _contract_payload(contract)])
        return dict(raw or {})

    async def _verified(
        self, page: Any, selector: str, contract: SelectorContract
    ) -> tuple[bool, dict[str, Any]]:
        result = await self._inspect(page, selector, contract)
        return bool(result.get("ok")), dict(result.get("evidence") or {})

    async def resolve(
        self,
        page: Any,
        key: str,
        baseline_selector: str,
        contract: SelectorContract | None = None,
    ) -> str:
        if key not in _ALLOWED_KEYS:
            raise ValueError(f"unsupported DOM-heal selector key: {key!r}")
        selected_contract = contract or self._contracts.get(key)
        if selected_contract is None:
            raise ValueError(f"missing DOM-heal contract for {key!r}")
        state = self._states.setdefault(
            key,
            SelectorState(
                baseline_selector=baseline_selector,
                active_selector=baseline_selector,
            ),
        )
        if state.baseline_selector != baseline_selector:
            state.baseline_selector = baseline_selector
            if state.source == "baseline":
                state.active_selector = baseline_selector

        ok, evidence = await self._verified(page, state.active_selector, selected_contract)
        if ok:
            self.report_success(key, evidence=evidence)
            return state.active_selector

        failed_selector = state.active_selector
        rolled_back = self.report_failure(key)
        if rolled_back:
            baseline_ok, baseline_evidence = await self._verified(
                page, state.active_selector, selected_contract
            )
            if baseline_ok:
                self.report_success(key, evidence=baseline_evidence)
                return state.active_selector
        candidates = await page.evaluate(
            _DISCOVER_SELECTOR_JS,
            [baseline_selector, _contract_payload(selected_contract)],
        )
        for item in list(candidates or ()):
            if not isinstance(item, Mapping):
                continue
            selector = str(item.get("selector") or "").strip()
            if not selector or selector == failed_selector:
                continue
            valid, verified_evidence = await self._verified(page, selector, selected_contract)
            if valid:
                self._activate(
                    key,
                    selector,
                    str(item.get("source") or "deterministic"),
                    verified_evidence,
                )
                return selector

        if self._ai_candidate_provider is not None:
            request = {
                "key": key,
                "baseline_selector": baseline_selector,
                "contract": _contract_payload(selected_contract),
            }
            ai_candidates = await self._ai_candidate_provider(request)
            for item in ai_candidates or ():
                if isinstance(item, Mapping):
                    selector = str(item.get("selector") or "").strip()
                else:
                    selector = str(item or "").strip()
                if not selector or selector == failed_selector:
                    continue
                valid, verified_evidence = await self._verified(page, selector, selected_contract)
                if valid:
                    self._activate(key, selector, "ai", verified_evidence)
                    return selector

        raise LookupError(f"no verified selector replacement for {key!r}")

    def _activate(
        self,
        key: str,
        selector: str,
        source: str,
        evidence: Mapping[str, Any] | None,
    ) -> None:
        state = self._states[key]
        state.active_selector = selector
        state.source = source
        state.evidence = dict(evidence or {})
        state.consecutive_successes = 1
        state.consecutive_failures = 0

    def report_success(
        self, key: str, *, evidence: Mapping[str, Any] | None = None
    ) -> None:
        state = self._states[key]
        state.consecutive_successes += 1
        state.consecutive_failures = 0
        if evidence is not None:
            state.evidence = dict(evidence)

    def report_failure(self, key: str) -> bool:
        state = self._states[key]
        state.consecutive_successes = 0
        state.consecutive_failures += 1
        if (
            state.source != "baseline"
            and state.consecutive_failures >= self._failure_threshold
        ):
            state.active_selector = state.baseline_selector
            state.source = "baseline"
            state.evidence = None
            state.consecutive_failures = 0
            state.generation += 1
            return True
        return False


CHATGPT_SELECTOR_CONTRACTS = {
    "composer": SelectorContract(
        key="composer",
        role="textbox",
        visible=True,
        enabled=True,
        contenteditable=True,
    ),
    "submit": SelectorContract(
        key="submit",
        tag="button",
        visible=True,
        enabled=True,
        labels=("send", "submit"),
        negative_terms=("stop", "cancel"),
    ),
    "send": SelectorContract(
        key="send",
        tag="button",
        visible=True,
        enabled=True,
        labels=("send",),
        negative_terms=("stop", "cancel"),
    ),
    "stop": SelectorContract(
        key="stop",
        tag="button",
        visible=True,
        enabled=True,
        labels=("stop",),
        negative_terms=("send", "submit"),
    ),
    "message": SelectorContract(key="message", visible=True),
    "new_chat": SelectorContract(
        key="new_chat",
        visible=True,
        enabled=True,
        labels=("new chat", "create new chat"),
        negative_terms=("delete", "archive"),
    ),
    "model_picker": SelectorContract(
        key="model_picker",
        tag="button",
        visible=True,
        enabled=True,
        labels=("select chatgpt model", "model"),
        negative_terms=("send", "stop"),
    ),
}

_default_chatgpt_healer = DomHealer(CHATGPT_SELECTOR_CONTRACTS)


async def resolve_chatgpt_selector(page: Any, key: str, baseline_selector: str) -> str:
    return await _default_chatgpt_healer.resolve(page, key, baseline_selector)
