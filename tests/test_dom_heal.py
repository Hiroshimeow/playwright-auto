import asyncio

import pytest

from playwright.async_api import async_playwright

from playwright_auto.dom_heal import CHATGPT_SELECTOR_CONTRACTS, DomHealer, SelectorContract


class FakePage:
    def __init__(self, inspections, discovered=()):
        self.inspections = dict(inspections)
        self.discovered = list(discovered)
        self.calls = []
        self.clicked = False

    async def evaluate(self, script, arg):
        self.calls.append((script, arg))
        if "DOM_HEAL_DISCOVER" in script:
            return list(self.discovered)
        selector = arg[0] if isinstance(arg, list) else arg["selector"]
        return dict(self.inspections.get(selector, {"ok": False, "count": 0, "evidence": {}}))

    async def click(self, *_args, **_kwargs):
        self.clicked = True


CONTRACT = SelectorContract(
    key="stop",
    tag="button",
    visible=True,
    enabled=True,
    testids=("stop-button", "response-stop"),
    negative_terms=("send",),
)


def test_deterministic_discovery_is_verified_before_activation():
    page = FakePage(
        {
            "button[data-testid=\"stop-button\"]": {"ok": False, "count": 0, "evidence": {}},
            "button[data-testid=\"response-stop\"]": {
                "ok": True,
                "count": 1,
                "evidence": {"testid": "response-stop", "visible": True, "enabled": True},
            },
        },
        discovered=[
            {
                "selector": "button[data-testid=\"response-stop\"]",
                "source": "testid",
                "evidence": {"testid": "response-stop"},
            }
        ],
    )
    healer = DomHealer({"stop": CONTRACT})

    resolved = asyncio.run(
        healer.resolve(page, "stop", 'button[data-testid="stop-button"]')
    )

    assert resolved == 'button[data-testid="response-stop"]'
    assert healer.state("stop").source == "testid"
    assert healer.state("stop").active_selector == resolved


def test_invalid_discovery_is_rejected_and_ai_fallback_runs_after_local_candidates():
    order = []

    async def ai_provider(request):
        order.append(("ai", request["key"]))
        return ['button[data-testid="response-stop"]']

    class OrderedPage(FakePage):
        async def evaluate(self, script, arg):
            if "DOM_HEAL_DISCOVER" in script:
                order.append(("discover", "stop"))
            return await super().evaluate(script, arg)

    page = OrderedPage(
        {
            "#old-stop": {"ok": False, "count": 0, "evidence": {}},
            ".wrong": {"ok": False, "count": 2, "evidence": {"count": 2}},
            'button[data-testid="response-stop"]': {
                "ok": True,
                "count": 1,
                "evidence": {"testid": "response-stop", "visible": True, "enabled": True},
            },
        },
        discovered=[{"selector": ".wrong", "source": "role", "evidence": {}}],
    )
    healer = DomHealer({"stop": CONTRACT}, ai_candidate_provider=ai_provider)

    resolved = asyncio.run(healer.resolve(page, "stop", "#old-stop"))

    assert resolved == 'button[data-testid="response-stop"]'
    assert order == [("discover", "stop"), ("ai", "stop")]
    assert healer.state("stop").source == "ai"


def test_monitor_failure_rolls_back_before_rediscovery():
    page = FakePage(
        {
            "#baseline": {"ok": False, "count": 0, "evidence": {}},
            "#healed": {"ok": True, "count": 1, "evidence": {"visible": True, "enabled": True}},
        },
        discovered=[{"selector": "#healed", "source": "role", "evidence": {}}],
    )
    healer = DomHealer({"stop": CONTRACT}, failure_threshold=2)
    assert asyncio.run(healer.resolve(page, "stop", "#baseline")) == "#healed"

    page.inspections["#healed"] = {"ok": False, "count": 0, "evidence": {}}
    healer.report_failure("stop")
    rolled = healer.report_failure("stop")

    assert rolled is True
    state = healer.state("stop")
    assert state.active_selector == "#baseline"
    assert state.source == "baseline"
    assert state.generation == 1


def test_healer_only_resolves_selectors_and_never_triggers_browser_actions():
    page = FakePage(
        {"#baseline": {"ok": True, "count": 1, "evidence": {"visible": True, "enabled": True}}}
    )
    healer = DomHealer({"stop": CONTRACT})

    assert asyncio.run(healer.resolve(page, "stop", "#baseline")) == "#baseline"
    assert page.clicked is False
    assert not hasattr(healer, "send_prompt")
    assert not hasattr(healer, "done")


def test_resolve_uses_verified_baseline_on_failure_threshold_rollback():
    page = FakePage(
        {
            "#baseline": {"ok": False, "count": 0, "evidence": {}},
            "#healed": {"ok": True, "count": 1, "evidence": {"visible": True, "enabled": True}},
        },
        discovered=[{"selector": "#healed", "source": "role", "evidence": {}}],
    )
    healer = DomHealer({"stop": CONTRACT}, failure_threshold=2)
    assert asyncio.run(healer.resolve(page, "stop", "#baseline")) == "#healed"

    page.inspections["#healed"] = {"ok": False, "count": 0, "evidence": {}}
    page.inspections["#baseline"] = {"ok": True, "count": 1, "evidence": {"visible": True, "enabled": True}}
    with pytest.raises(LookupError):
        asyncio.run(healer.resolve(page, "stop", "#baseline"))

    assert asyncio.run(healer.resolve(page, "stop", "#baseline")) == "#baseline"
    assert healer.state("stop").source == "baseline"
    assert healer.state("stop").generation == 1


async def _resolve_new_chat_dom(body: str):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(body)
            healer = DomHealer({"new_chat": CHATGPT_SELECTOR_CONTRACTS["new_chat"]})
            resolved = await healer.resolve(
                page,
                "new_chat",
                "button[data-testid='missing-new-chat-control']",
            )
            identity = await page.locator(resolved).evaluate(
                """el => ({
                    tag: el.tagName.toLowerCase(),
                    role: el.getAttribute('role'),
                    label: el.getAttribute('aria-label'),
                    text: (el.innerText || el.textContent || '').trim(),
                })"""
            )
            return resolved, identity, healer.state("new_chat").evidence
        finally:
            await browser.close()


def test_new_chat_recovery_rejects_home_container_with_descendant_new_chat_text():
    resolved, identity, evidence = asyncio.run(
        _resolve_new_chat_dom(
            """
            <nav role="navigation" aria-label="Home">
              <button aria-label="New chat">New chat</button>
            </nav>
            """
        )
    )

    assert identity == {
        "tag": "button",
        "role": None,
        "label": "New chat",
        "text": "New chat",
    }
    assert evidence["label"] == "New chat"
    assert "navigation" not in resolved


def test_new_chat_recovery_accepts_genuine_new_chat_control():
    _, identity, evidence = asyncio.run(
        _resolve_new_chat_dom('<button aria-label="Create new chat">Create new chat</button>')
    )

    assert identity["tag"] == "button"
    assert identity["label"] == "Create new chat"
    assert evidence["label"] == "Create new chat"
