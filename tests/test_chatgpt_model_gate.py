"""Model and thinking-effort gate tests for Paid pickers and Free Think tabs."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from playwright_auto import cdpa_cli
from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.chatgpt import ChatGPTPage, UnsafePageStateError
from playwright_auto.chatgpt_model_gate import ModelRadioOption
from playwright_auto.dashboard_api import APIError, DashboardAPI


def owned(team="g6-selfrepair-09-07-regression-retry1", text="", attachments=()):
    return SimpleNamespace(
        page_team=team,
        page_task_id="task-g6",
        page_id="tab-g6",
        page_role="DEV",
        composer_text=text,
        attachment_markers=attachments,
    )


class FakePicker:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return self.page.count

    async def is_visible(self):
        return self.page.count == 1

    async def get_attribute(self, name):
        if name == "aria-expanded":
            return "true" if self.page.menu_open else "false"
        return None

    async def inner_text(self, **_kwargs):
        return "Thinking effort" if self.page.menu_open else self.page.model

    async def click(self, **kwargs):
        self.page.click_kwargs.append(kwargs)
        self.page.clicks += 1
        self.page.menu_open = not self.page.menu_open


class FakeSlider:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return self.page.slider_count

    async def get_attribute(self, name):
        if name == "aria-valuenow":
            return str(self.page.slider_value)
        return None


class FakePower:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return self.page.power_count

    async def focus(self, **_kwargs):
        self.page.power_focused += 1

    def locator(self, selector):
        assert selector == '[role="slider"]'
        return FakeSlider(self.page)

    async def press(self, key, **_kwargs):
        if key == "Escape":
            self.page.menu_open = False
            self.page.escapes += 1
            return
        if key == "ArrowRight":
            self.page.arrows += 1
            self.page.slider_value = min(4, self.page.slider_value + 1)
            self.page._sync_label_from_state()
            return
        if key == "ArrowLeft":
            self.page.arrows += 1
            self.page.slider_value = max(0, self.page.slider_value - 1)
            self.page._sync_label_from_state()
            return
        raise AssertionError(f"unexpected key {key!r}")


class FakeToggle:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return 1 if self.page.available_models is not None else 0

    async def click(self, **kwargs):
        self.page.toggle_clicks += 1
        self.page.model_view_open = True


class FakeRadioItem:
    def __init__(self, page, index):
        self.page = page
        self.index = index

    async def click(self, **kwargs):
        chosen = self.page.available_models[self.index]
        assert not chosen.disabled
        self.page.selected_model_name = chosen.text.splitlines()[0]
        self.page.model_view_open = False
        self.page.model_select_clicks += 1
        self.page._sync_label_from_state()


class FakeRadiosLocator:
    def __init__(self, page):
        self.page = page

    def nth(self, index):
        return FakeRadioItem(self.page, index)


class FakeOpenMenuLocator:
    def __init__(self, page):
        self.page = page

    async def count(self):
        return 1 if self.page.menu_open else 0


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        if key == "Escape":
            self.page.menu_open = False
            self.page.escapes += 1


class FakePaidPage:
    _INDEX_TO_EFFORT = {0: "Instant", 1: "Medium", 2: "High", 3: "Extra High", 4: "Pro"}

    def __init__(
        self,
        model,
        *,
        count=1,
        power_count=1,
        slider_count=1,
        slider_value=None,
        available_models=None,
        selected_model_name=None,
        prefix="",
        after_arrow=None,
    ):
        self.model = model
        self.count = count
        self.power_count = power_count
        self.slider_count = slider_count
        self.prefix = prefix
        self.after_arrow = after_arrow
        self.available_models = available_models
        self.selected_model_name = selected_model_name or (
            "GPT-5.6 Sol" if "5.6" in model else ("GPT-6.2" if "6.2" in model else ("GPT-6" if model.startswith(("6 ", "Thinking effort 6 ")) else "Latest"))
        )
        if slider_value is not None:
            self.slider_value = slider_value
        elif "Extra High" in model:
            self.slider_value = 3
        elif "High" in model:
            self.slider_value = 2
        elif "Pro" in model:
            self.slider_value = 4
        elif "Instant" in model:
            self.slider_value = 0
        else:
            self.slider_value = 1
        self.clicks = 0
        self.arrows = 0
        self.escapes = 0
        self.power_focused = 0
        self.toggle_clicks = 0
        self.model_select_clicks = 0
        self.click_kwargs = []
        self.menu_open = False
        self.model_view_open = False
        self.keyboard = FakeKeyboard(self)

    def _sync_label_from_state(self):
        if self.after_arrow is not None:
            self.model = self.after_arrow
            return
        effort = self._INDEX_TO_EFFORT[self.slider_value]
        version = ""
        if "5.6" in self.selected_model_name:
            version = "5.6 "
        elif "6.2" in self.selected_model_name:
            version = "6.2 "
        elif "6" in self.selected_model_name:
            version = "6 "
        self.model = f"{self.prefix}{version}{effort}"

    def get_by_role(self, role, *, name):
        assert (role, name) == ("button", "Select ChatGPT model")
        return FakePicker(self)

    def locator(self, selector):
        if selector == '[role="menuitem"][aria-label="Power"]':
            return FakePower(self)
        if selector == '[role="menuitem"][aria-label="Select model"]':
            return FakeToggle(self)
        if selector == '[role="menu"][data-radix-menu-content][data-state="open"]':
            return FakeOpenMenuLocator(self)
        raise AssertionError(f"unexpected selector {selector!r}")

    async def read_model_radios(self):
        return list(self.available_models or ()), FakeRadiosLocator(self)


class FakeFreeThinkPage:
    def __init__(self, *, pressed="true", disabled=False, count=1):
        self.pressed = pressed
        self.disabled = disabled
        self.think_count = count
        self.think_clicks = 0

    def get_by_role(self, role, *, name):
        assert (role, name) == ("button", "Select ChatGPT model")
        return SimpleNamespace(count=self._zero, is_visible=self._false)

    async def _zero(self):
        return 0

    async def _false(self):
        return False

    async def inspect_free_think(self):
        return {"count": self.think_count, "pressed": self.pressed, "disabled": self.disabled}

    async def click_free_think(self, **_kwargs):
        self.think_clicks += 1
        if not self.disabled:
            self.pressed = "true"


def probe(
    page,
    snapshot=None,
    *,
    gate_required=True,
    allow_change=True,
    target_model="5.6",
    target_effort="xhigh",
):
    client = ChatGPTPage(page)
    client.model_effort_gate_required = gate_required
    client.target_model = target_model
    client.target_effort = target_effort
    current = snapshot or owned()

    async def ownership():
        return current

    client.assert_ownership = ownership
    result = asyncio.run(
        client._ensure_selfrepair_model_effort_locked(current, allow_change=allow_change)
    )
    return result, page, client


@pytest.mark.parametrize("value", [
    "5.6 Extra High",
    "Thinking effort 5.6 Extra High",
])
def test_default_56_xhigh_is_accepted_without_click(value):
    result, page, _ = probe(FakePaidPage(value))
    assert result == "Extra High"
    assert page.clicks == page.arrows == page.toggle_clicks == 0


def test_requested_high_effort_accepts_56_high_without_click():
    result, page, _ = probe(FakePaidPage("5.6 High"), target_model="5.6", target_effort="high")
    assert result == "High"
    assert page.clicks == page.arrows == 0


def test_paid_correct_higher_effort_is_not_downgraded_or_reselected():
    for target, current in (("high", "Extra High"), ("high", "Pro"), ("xhigh", "Pro")):
        result, page, _ = probe(
            FakePaidPage("5.6 " + current),
            target_model="5.6", target_effort=target,
        )
        assert result == current
        assert page.clicks == page.arrows == page.toggle_clicks == 0


def test_compact_and_gpt_prefixed_model_labels_parse_consistently():
    from playwright_auto.chatgpt_model_gate import (
        parse_model_picker_label, _version_from_model_attr,
    )
    for label, model, effort in (
        ("GPT-6.2 Extra High", "6.2", "Extra High"),
        ("GPT-6 Pro", "6", "Pro"),
        ("GPT-5.6 Sol High", "5.6", "High"),
        ("Thinking effort GPT-6.2 Extra High", "6.2", "Extra High"),
        ("Extra High", None, "Extra High"),
    ):
        parsed = parse_model_picker_label(label)
        assert parsed is not None
        assert (parsed.model_version, parsed.effort) == (model, effort)
    for raw, expected in (
        ("gpt-6-2", "6.2"), ("gpt-6.2", "6.2"),
        ("gpt-6", "6"), ("gpt-5-6-sol", "5.6"),
        ("unknown", None),
    ):
        assert _version_from_model_attr(raw) == expected
    assert parse_model_picker_label("Not Extra High") is None


@pytest.mark.parametrize(
    "visible_flags, expected_count",
    [([False, True], 1), ([True, True], 2), ([False, False], 0)],
)
def test_dom_picker_counts_only_visible_model_buttons(visible_flags, expected_count):
    from playwright_auto.chatgpt_model_gate import _READ_PICKER_DOM_JS

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to execute the browser DOM reader")
    program = """
const vm = require('node:vm');
const flags = FLAGS_JSON;
const buttons = flags.map((visible, index) => ({
  visible, innerText: index ? '6 Extra High' : 'Medium',
  textContent: index ? '6 Extra High' : 'Medium',
  getBoundingClientRect: () => ({
    width: visible ? 136 : 0, height: visible ? 36 : 0,
    left: 100, top: 100, right: visible ? 236 : 100, bottom: visible ? 136 : 100
  }),
  getAttribute: (name) => name === 'data-selected-reasoning-effort'
    ? (index ? 'max' : 'medium') : 'false',
  querySelector: () => ({
    getAttribute: () => index ? 'gpt-6-thinking' : 'gpt-6-thinking'
  }),
  scrollIntoView: () => {}
}));
const document = {querySelectorAll: (s) =>
  s === 'button[aria-label="Select ChatGPT model"]' ? buttons : []};
const window = {
  innerWidth: 1600, innerHeight: 900,
  getComputedStyle: (b) => ({
    visibility: b.visible ? 'visible' : 'hidden',
    display: b.visible ? 'block' : 'none'
  })
};
const result = vm.runInNewContext(EVAL_JSON, {document, window});
console.log(JSON.stringify(result));
""".replace("FLAGS_JSON", json.dumps(visible_flags)).replace(
        "EVAL_JSON", json.dumps("(" + _READ_PICKER_DOM_JS + ")()")
    )
    result = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, check=True, timeout=10
    )
    data = json.loads(result.stdout)
    assert data["count"] == expected_count
    assert data["visible"] is (expected_count == 1)
    if expected_count == 1:
        assert data["text"] == "6 Extra High"
        assert data["labelAttr"] == "gpt-6-thinking"


def test_paid_picker_reads_selected_model_attribute_before_false_block():
    from unittest.mock import AsyncMock
    from playwright_auto.chatgpt_model_gate import _read_paid_picker_dom
    page = FakePaidPage("Extra High")
    page.evaluate = AsyncMock(return_value={
        "count": 1, "visible": True, "text": "Extra High",
        "labelAttr": "gpt-6-2", "effortAttr": "xhigh",
    })
    result = asyncio.run(
        _read_paid_picker_dom(page, page.get_by_role("button", name="Select ChatGPT model"))
    )
    assert (result.model_version, result.effort) == ("6.2", "Extra High")
    page.evaluate.return_value = {
        "count": 1, "visible": True, "text": "GPT-6.2 Thinking",
        "labelAttr": "gpt-6-2", "effortAttr": "high",
    }
    result = asyncio.run(
        _read_paid_picker_dom(page, page.get_by_role("button", name="Select ChatGPT model"))
    )
    assert (result.model_version, result.effort) == ("6.2", "High")



@pytest.mark.parametrize("effort", ["High", "Extra High", "Pro"])
@pytest.mark.parametrize("version", ["", "5.6 "])
def test_compact_picker_verifies_without_changing_model_at_send(effort, version):
    result, page, _ = probe(
        FakePaidPage(version + effort),
        owned(text="prepared prompt"),
        allow_change=False,
        target_model="5.6",
        target_effort="high",
    )
    assert result == effort
    assert page.clicks == page.arrows == 0


def test_paid_picker_selects_56_and_xhigh_from_medium_latest_with_force_click():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-6.2", checked=False, disabled=False),
        ModelRadioOption(2, "GPT-6", checked=False, disabled=False),
        ModelRadioOption(3, "GPT-5.6 Sol\nLeaving on December 23", checked=False, disabled=False),
    ]
    page = FakePaidPage("Medium", available_models=models)
    result, page, client = probe(page)
    assert result == "Extra High"
    assert page.model == "5.6 Extra High"
    assert page.clicks == 1
    assert page.click_kwargs[0]["force"] is True
    assert page.toggle_clicks == 1
    assert page.model_select_clicks == 1
    assert page.arrows == 2
    assert client._fallback_model_active is False


def test_paid_picker_preserves_existing_higher_effort():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol\nLeaving on December 23", checked=False, disabled=False),
    ]
    page = FakePaidPage("5.6 Extra High", available_models=models)
    result, page, _ = probe(page, target_model="5.6", target_effort="high")
    assert result == "Extra High"
    assert page.model == "5.6 Extra High"
    assert page.arrows == 0


def test_paid_picker_falls_back_to_latest_when_56_absent_and_stays_valid_at_send():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-6.2", checked=False, disabled=False),
        ModelRadioOption(2, "GPT-6", checked=False, disabled=False),
    ]
    page = FakePaidPage("Medium", available_models=models)
    result, page, client = probe(page)
    assert result == "Extra High"
    assert page.model == "Extra High"
    assert client._fallback_model_active is True

    # Subsequent send() boundary check with prompt filled must accept fallback Latest without re-clicking.
    send_snapshot = owned(text="prepared prompt")
    client.assert_ownership = AsyncMockOwnership(send_snapshot)
    second = asyncio.run(
        client._ensure_selfrepair_model_effort_locked(send_snapshot, allow_change=False)
    )
    assert second == "Extra High"
    assert page.clicks == 1


class AsyncMockOwnership:
    def __init__(self, snapshot):
        self._snapshot = snapshot

    async def __call__(self):
        return self._snapshot


def test_unknown_compact_label_triggers_real_picker_instead_of_early_block():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol", checked=False, disabled=False),
    ]
    result, page, _ = probe(
        FakePaidPage("Unknown UI", available_models=models),
        target_model="5.6", target_effort="xhigh",
    )
    assert result == "Extra High"
    assert page.model == "5.6 Extra High"
    assert page.model_select_clicks == 1


def test_explicit_nonfallback_model_fails_closed_when_missing():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol", checked=False, disabled=False),
    ]
    page = FakePaidPage("Medium", available_models=models)
    with pytest.raises(UnsafePageStateError, match="model_verification_blocked"):
        probe(page, target_model="6.2", target_effort="xhigh")


@pytest.mark.parametrize("value,count", [
    ("Thinking effort Medium", 0),
    ("Thinking effort Medium", 2),
    ("Thinking effort Auto", 1),
    ("Unknown UI", 1),
    ("Not Extra High", 1),
    ("Thinking effort Not High", 1),
])
def test_model_unobservable_or_unknown_blocks_send(value, count):
    with pytest.raises(UnsafePageStateError, match="model_verification_blocked"):
        probe(FakePaidPage(value, count=count))


def test_compact_below_high_fails_closed_at_send():
    page = FakePaidPage("Medium")
    with pytest.raises(UnsafePageStateError, match="model_verification_blocked"):
        probe(page, allow_change=False)
    assert page.clicks == page.arrows == 0


@pytest.mark.parametrize("label, expected", [("5.6 Extra High", "Extra High"), ("Medium", None)])
def test_resume_effort_verification_reads_without_clicking(label, expected):
    page = FakePaidPage(label)
    client = ChatGPTPage(page)
    client.model_effort_gate_required = True

    async def ownership():
        return owned(text="operator draft")

    client.assert_ownership = ownership
    if expected is None:
        with pytest.raises(UnsafePageStateError, match="model_verification_blocked"):
            asyncio.run(client.verify_model_effort())
    else:
        assert asyncio.run(client.verify_model_effort()) == expected
    assert page.clicks == page.arrows == 0


def test_model_selection_failure_identifies_which_check_failed():
    with pytest.raises(UnsafePageStateError, match="Power menu unavailable"):
        probe(FakePaidPage("Medium", power_count=0))
    with pytest.raises(UnsafePageStateError, match="Effort slider unavailable"):
        probe(FakePaidPage("Medium", slider_count=0))
    with pytest.raises(UnsafePageStateError, match="selection not observable"):
        probe(FakePaidPage("Medium", after_arrow="Medium"), target_effort="high")


def test_model_change_refused_with_unowned_draft():
    with pytest.raises(UnsafePageStateError, match="model_verification_blocked"):
        probe(FakePaidPage("Medium"), owned(text="human draft"))


def test_free_think_toggle_already_on_passes_without_clicking_even_with_56_xhigh_config():
    page = FakeFreeThinkPage(pressed="true")
    result, page, _ = probe(page, target_model="5.6", target_effort="xhigh")
    assert result == "Think"
    assert page.think_clicks == 0


def test_free_think_toggle_off_enables_think_automatically():
    page = FakeFreeThinkPage(pressed="false")
    result, page, _ = probe(page, target_model="5.6", target_effort="xhigh")
    assert result == "Think"
    assert page.pressed == "true"
    assert page.think_clicks == 1


@pytest.mark.parametrize("pressed, clicks", [("false", 1), ("true", 0)])
def test_free_think_only_endpoint_never_requires_paid_model_picker(pressed, clicks):
    # G6 endpoint 9222 has only a Free Think toggle, but its saved endpoint
    # preference can still be GPT-6 / xhigh from the generic config.
    page = FakeFreeThinkPage(pressed=pressed)
    client = ChatGPTPage(page)
    client.model_effort_gate_required = True
    client.target_model = "6"
    client.target_effort = "xhigh"
    client.allow_free_model_default = False
    snapshot = owned()
    client.assert_ownership = AsyncMockOwnership(snapshot)
    result = asyncio.run(
        client._ensure_selfrepair_model_effort_locked(snapshot, allow_change=True)
    )
    assert result == "Think"
    assert page.think_clicks == clicks
    assert page.pressed == "true"



def test_free_think_toggle_disabled_or_draft_fails_closed():
    with pytest.raises(UnsafePageStateError, match="Free Think toggle is disabled"):
        probe(FakeFreeThinkPage(pressed="false", disabled=True))
    with pytest.raises(UnsafePageStateError, match="composer draft"):
        probe(FakeFreeThinkPage(pressed="false"), owned(text="human draft"))


def test_runtime_without_model_gate_is_untouched():
    result, page, _ = probe(
        FakePaidPage("Medium"),
        owned(team="g6-jobs-fresh-smoke-20261029"),
        gate_required=False,
    )
    assert result is None
    assert page.clicks == page.arrows == 0


def test_ungated_free_think_off_is_enabled_opportunistically():
    result, page, _ = probe(FakeFreeThinkPage(pressed="false"), gate_required=False)
    assert result == "Think"
    assert page.think_clicks == 1
    assert page.pressed == "true"


def test_ungated_free_think_already_on_is_not_clicked():
    result, page, _ = probe(FakeFreeThinkPage(pressed="true"), gate_required=False)
    assert result == "Think"
    assert page.think_clicks == 0


def test_ungated_without_think_or_picker_returns_none():
    result, page, _ = probe(FakeFreeThinkPage(count=0), gate_required=False)
    assert result is None
    assert page.think_clicks == 0
    result, _, _ = probe(FakeFreeThinkPage(count=2), gate_required=False)
    assert result is None


def test_free_think_js_handles_aria_checked_and_data_state():
    from playwright_auto.chatgpt_model_gate import _INSPECT_FREE_THINK_JS

    assert "aria-checked" in _INSPECT_FREE_THINK_JS
    assert "data-state" in _INSPECT_FREE_THINK_JS
    assert "button[aria-pressed]" not in _INSPECT_FREE_THINK_JS


def test_config_store_api_cli_and_worker_propagate_model_and_effort(tmp_path: Path, monkeypatch):
    from test_cdpa_core import write_config
    from test_cdpa_worker import ready_client

    cfg_path = write_config(tmp_path)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["browser"]["model_effort_gate_required"] = True
    raw["browser"]["default_model"] = "5.6"
    raw["browser"]["default_thinking_effort"] = "xhigh"
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")

    config = load_cdpa_config(cfg_path, repository_root=tmp_path)
    assert config.default_model == "5.6"
    assert config.default_thinking_effort == "xhigh"

    api = DashboardAPI(config)
    normalized = api.normalize_create({
        "task": "check model flags",
        "model_preference": "latest",
        "thinking_effort": "high",
    })
    assert normalized["model_preference"] == "latest"
    assert normalized["thinking_effort"] == "high"
    with pytest.raises(APIError):
        api.normalize_create({"task": "bad effort", "thinking_effort": "ultra"})

    captured = []
    monkeypatch.setattr(
        cdpa_cli,
        "_post",
        lambda _cfg, _path, payload, **_kw: captured.append(payload) or {"status": "INBOX", "task_id": "t1"},
    )
    assert cdpa_cli.main([
        "--control-repository", str(tmp_path),
        "--config", str(cfg_path),
        "--model", "5.6",
        "--effort", "high",
        "ship feature",
    ]) == 0
    assert captured[0]["model_preference"] == "5.6"
    assert captured[0]["thinking_effort"] == "high"

    store = TaskStore(config)
    state = store.create_task(
        "store model test",
        task_id="store-model-test",
        model_preference="5.6",
        thinking_effort="high",
    )
    assert state["model_preference"] == "5.6"
    assert state["thinking_effort"] == "high"

    worker = CDPAWorker(config, store=store)
    client = ready_client(state, "PLAN")
    worker._record_acquired(state, "PLAN", AcquiredRole(client, "page-1", "https://chatgpt.com/", True, True))
    assert client.target_model == "5.6"
    assert client.target_effort == "high"


def test_paid_picker_retries_transient_unavailable_power_menu_and_avoids_force_on_radio():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol\nLeaving on December 23", checked=False, disabled=False),
    ]
    page = FakePaidPage("Extra High", available_models=models)
    orig_power_count = FakePower.count
    attempts = {"n": 0}
    radio_click_kwargs = []

    async def flaky_power_count(self):
        if self.page.clicks <= 1:
            return 0
        return await orig_power_count(self)

    orig_radio_click = FakeRadioItem.click

    async def tracked_radio_click(self, **kwargs):
        radio_click_kwargs.append(dict(kwargs))
        await orig_radio_click(self, **kwargs)

    # Temporarily patch FakePower/FakeRadioItem for this unit test
    FakePower.count = flaky_power_count
    FakeRadioItem.click = tracked_radio_click
    try:
        result, _, client = probe(page)
    finally:
        FakePower.count = orig_power_count
        FakeRadioItem.click = orig_radio_click

    assert result == "Extra High"
    assert page.model == "5.6 Extra High"
    assert page.clicks >= 2
    assert radio_click_kwargs and "force" not in radio_click_kwargs[0]
    assert client._fallback_model_active is False


def test_paid_picker_reopens_menu_when_radio_selection_closes_popup():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol", checked=False, disabled=False),
    ]
    page = FakePaidPage("Medium", available_models=models)
    orig_radio_click = FakeRadioItem.click

    async def closing_radio_click(self, **kwargs):
        await orig_radio_click(self, **kwargs)
        self.page.menu_open = False
        self.page.power_count = 0

    FakeRadioItem.click = closing_radio_click
    try:
        # Next open restores menu & power_count
        orig_picker_click = FakePicker.click

        async def restore_power_click(self, **kwargs):
            await orig_picker_click(self, **kwargs)
            if self.page.menu_open:
                self.page.power_count = 1

        FakePicker.click = restore_power_click
        try:
            result, _, _ = probe(page)
        finally:
            FakePicker.click = orig_picker_click
    finally:
        FakeRadioItem.click = orig_radio_click

    assert result == "Extra High"
    assert page.model == "5.6 Extra High"
    assert page.clicks >= 2


def test_sliding_drawer_helpers_ignore_inactive_viewtrack_panels():
    from playwright_auto.chatgpt_model_gate import (
        _INSPECT_OPEN_MODEL_RADIOS_JS,
        _POWER_ACTIVE_JS,
        _wait_for_power_active,
    )

    assert '[aria-hidden="true"], [data-active="false"]' in _INSPECT_OPEN_MODEL_RADIOS_JS
    assert '[aria-hidden="true"], [data-active="false"]' in _POWER_ACTIVE_JS

    calls = {"eval": 0}

    class _Power:
        async def count(self):
            return 1

    class _Page:
        async def evaluate(self, script):
            assert script == _POWER_ACTIVE_JS
            calls["eval"] += 1
            return calls["eval"] >= 3

    assert asyncio.run(_wait_for_power_active(_Page(), _Power(), timeout_seconds=1.0)) is True
    assert calls["eval"] == 3


class _FakeDirectMouse:
    def __init__(self, page):
        self.page = page

    async def click(self, x, y):
        self.page.mouse_clicks.append((x, y))
        if (x, y) == (100.0, 200.0):
            if self.page.mouse_open_succeeds:
                self.page.menu_open = True
                self.page.model_view_open = False
                self.page.power_count = 1
        elif (x, y) == (110.0, 210.0):
            self.page.model_view_open = True
        elif (x, y) == (120.0, 220.0):
            self.page.selected_model_name = "GPT-5.6 Sol"
            self.page.model_view_open = False
            self.page._sync_label_from_state()


class _FakeDirectKeyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        self.page.key_presses.append(key)
        if key == "Escape":
            self.page.menu_open = False
            self.page.model_view_open = False
            self.page.escapes += 1
            return
        if key == "Enter":
            if self.page.focus_target == "picker" and self.page.keyboard_open_succeeds:
                self.page.menu_open = True
                self.page.model_view_open = False
                self.page.power_count = 1
            elif self.page.focus_target == "toggle":
                self.page.model_view_open = True
            elif self.page.focus_target == "radio":
                idx = self.page.focused_radio_index
                chosen = self.page.available_models[idx]
                self.page.selected_model_name = chosen.text.splitlines()[0]
                self.page.model_view_open = False
                self.page._sync_label_from_state()
            return
        if key in ("ArrowRight", "ArrowLeft"):
            self.page.arrows += 1
            delta = 1 if key == "ArrowRight" else -1
            self.page.slider_value = max(0, min(4, self.page.slider_value + delta))
            self.page._sync_label_from_state()


class _FakeDirectBrowserPage(FakePaidPage):
    def __init__(
        self,
        model,
        *,
        available_models=None,
        keyboard_open_succeeds=True,
        mouse_open_succeeds=True,
        locator_open_succeeds=True,
    ):
        super().__init__(model, available_models=available_models)
        self.keyboard_open_succeeds = keyboard_open_succeeds
        self.mouse_open_succeeds = mouse_open_succeeds
        self.locator_open_succeeds = locator_open_succeeds
        self.keyboard = _FakeDirectKeyboard(self)
        self.mouse = _FakeDirectMouse(self)
        self.mouse_clicks = []
        self.key_presses = []
        self.bring_to_front_calls = 0
        self.focus_target = None
        self.focused_radio_index = 0
        if not locator_open_succeeds:
            self.power_count = 0

    async def bring_to_front(self):
        self.bring_to_front_calls += 1

    async def evaluate(self, script, arg=None):
        if "Select ChatGPT model" in script and "inViewport" not in script and "spec" not in script:
            return {
                "count": self.count,
                "visible": self.count == 1,
                "text": "Thinking effort" if self.menu_open else self.model,
                "expanded": "true" if self.menu_open else "false",
                "x": 100.0,
                "y": 200.0,
            }
        if "sliderEl" in script:
            if not self.menu_open:
                return {"open": False, "toggle": None, "power": None, "radios": []}
            if self.model_view_open:
                radios = [
                    {
                        "index": opt.index,
                        "text": opt.text,
                        "checked": opt.checked,
                        "disabled": opt.disabled,
                        "x": 120.0,
                        "y": 220.0,
                        "inside": True,
                    }
                    for opt in (self.available_models or ())
                ]
                return {"open": True, "toggle": None, "power": None, "radios": radios}
            power = (
                {"x": 115.0, "y": 215.0, "val": self.slider_value, "inside": True}
                if self.power_count == 1
                else None
            )
            toggle = {"x": 110.0, "y": 210.0, "inside": True} if self.available_models else None
            return {"open": True, "toggle": toggle, "power": power, "radios": []}
        if "document.activeElement" in script:
            self.focus_target = arg["kind"]
            if arg["kind"] == "radio":
                self.focused_radio_index = int(arg["index"])
            return True
        if "_INSPECT_OPEN_MODEL_RADIOS" in script or "openMenus" in script:
            if not (self.menu_open and self.model_view_open):
                return []
            return [
                {
                    "index": opt.index,
                    "text": opt.text,
                    "checked": opt.checked,
                    "disabled": opt.disabled,
                }
                for opt in (self.available_models or ())
            ]
        if "[role=\"menuitem\"][aria-label=\"Power\"]" in script:
            return self.menu_open and not self.model_view_open and self.power_count == 1
        return []

    def locator(self, selector):
        if selector == '[role="menu"][data-radix-menu-content][data-state="open"]':
            page = self

            class _DirectOpenMenu(FakeOpenMenuLocator):
                @property
                def last(self):
                    return self

                def locator(self, sub_sel):
                    assert sub_sel == '[role="menuitemradio"]'
                    return FakeRadiosLocator(page)

            return _DirectOpenMenu(page)
        return super().locator(selector)


def test_direct_browser_escalates_keyboard_then_mouse_then_locator_across_attempts():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol", checked=False, disabled=False),
    ]
    # Attempt 0 (keyboard) works without bring_to_front or Playwright locator click.
    kb_page = _FakeDirectBrowserPage("Medium", available_models=models)
    result, kb_page, _ = probe(kb_page)
    assert result == "Extra High"
    assert kb_page.model == "5.6 Extra High"
    assert kb_page.mouse_clicks == []
    assert kb_page.clicks == 0
    assert kb_page.bring_to_front_calls == 0

    # Keyboard open stalls -> Attempt 1 wakes tab via bring_to_front and finishes via mouse clicks.
    mouse_page = _FakeDirectBrowserPage(
        "Medium",
        available_models=models,
        keyboard_open_succeeds=False,
        mouse_open_succeeds=True,
    )
    result, mouse_page, _ = probe(mouse_page)
    assert result == "Extra High"
    assert mouse_page.model == "5.6 Extra High"
    assert mouse_page.bring_to_front_calls >= 1
    assert (100.0, 200.0) in mouse_page.mouse_clicks
    assert mouse_page.clicks == 0

    # Both keyboard and mouse fail -> Attempt 2 falls back to Playwright locator click cleanly.
    loc_page = _FakeDirectBrowserPage(
        "Medium",
        available_models=models,
        keyboard_open_succeeds=False,
        mouse_open_succeeds=False,
    )
    orig_click = FakePicker.click

    async def restore_power_on_locator(self, **kwargs):
        await orig_click(self, **kwargs)
        loc_page.power_count = 1

    FakePicker.click = restore_power_on_locator
    try:
        result, loc_page, _ = probe(loc_page)
    finally:
        FakePicker.click = orig_click
    assert result == "Extra High"
    assert loc_page.model == "5.6 Extra High"
    assert loc_page.clicks >= 1
    assert loc_page.bring_to_front_calls >= 2


def test_direct_browser_non_retryable_missing_model_stops_on_first_attempt():
    models = [
        ModelRadioOption(0, "Latest", checked=True, disabled=False),
        ModelRadioOption(1, "GPT-5.6 Sol", checked=False, disabled=False),
    ]
    page = _FakeDirectBrowserPage("Medium", available_models=models)
    with pytest.raises(UnsafePageStateError, match="requested model '6.2' unavailable"):
        probe(page, target_model="6.2", target_effort="xhigh")
    assert page.bring_to_front_calls == 0


def test_model_catalog_supports_reusable_data_driven_entry():
    from playwright_auto.chatgpt_model_gate import ModelSpec, normalize_model_preference, _choose_model_radio

    catalog = {
        "nova": ModelSpec(
            key="nova",
            aliases=("nova", "gpt-nova"),
            exact_title_patterns=(r"^gpt-nova(?:\s|$)",),
            loose_title_patterns=(r"\bgpt-nova\b",),
            parsed_versions=("9.1",),
            fallback_key=None,
            allowed_efforts=frozenset({"high"}),
        )
    }
    assert normalize_model_preference("GPT-Nova", catalog=catalog) == "nova"
    chosen, fallback = _choose_model_radio(
        [ModelRadioOption(index=0, text="GPT-Nova High", checked=False, disabled=False)],
        "nova",
        catalog=catalog,
    )
    assert chosen.index == 0
    assert fallback is False


def test_model_catalog_rejects_ambiguous_alias():
    from playwright_auto.chatgpt_model_gate import ModelSpec, normalize_model_preference

    catalog = {
        "one": ModelSpec(key="one", aliases=("shared",), exact_title_patterns=(r"^one$",)),
        "two": ModelSpec(key="two", aliases=("shared",), exact_title_patterns=(r"^two$",)),
    }
    with pytest.raises(ValueError, match="ambiguous"):
        normalize_model_preference("shared", catalog=catalog)


def test_model_catalog_preserves_legacy_aliases_and_fallback():
    from playwright_auto.chatgpt_model_gate import normalize_model_preference, _choose_model_radio

    assert normalize_model_preference("gpt-5.6 sol") == "5.6"
    assert normalize_model_preference("GPT-6.2") == "6.2"
    assert normalize_model_preference("gpt6") == "6"
    chosen, fallback = _choose_model_radio(
        [ModelRadioOption(index=0, text="Latest", checked=False, disabled=False)],
        "5.6",
    )
    assert chosen.text == "Latest"
    assert fallback is True


def test_model_catalog_controls_allowed_effort():
    from playwright_auto.chatgpt_model_gate import ModelSpec, _validate_model_effort

    catalog = {
        "nova": ModelSpec(
            key="nova",
            aliases=("nova",),
            exact_title_patterns=(r"^nova$",),
            allowed_efforts=frozenset({"high"}),
        )
    }
    _validate_model_effort("nova", "high", catalog=catalog)
    with pytest.raises(Exception, match="effort"):
        _validate_model_effort("nova", "pro", catalog=catalog)


def test_reset_after_completed_turns_config_is_bounded_to_six_through_eight(tmp_path: Path):
    from test_cdpa_core import write_config
    from playwright_auto.cdpa_config import CDPAConfigError

    cfg_path = write_config(tmp_path)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["browser"]["reset_after_completed_turns"] = 8
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")
    assert load_cdpa_config(cfg_path, repository_root=tmp_path).reset_after_completed_turns == 8

    raw["browser"]["reset_after_completed_turns"] = 5
    cfg_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(CDPAConfigError, match="between 6 and 8"):
        load_cdpa_config(cfg_path, repository_root=tmp_path)


@pytest.mark.parametrize(
    ("preference", "fallback", "available", "selected"),
    [
        ("6", None, [("Latest", True), ("GPT-6", False)], "GPT-6"),
        ("6", "5.6", [("Latest", True), ("GPT-5.6 Sol", False)], "GPT-5.6 Sol"),
        ("6", "provider_default", [("Latest", True), ("GPT-5.6 Sol", False)], "Latest"),
        (None, None, [("Latest", True), ("GPT-5.6 Sol", False)], "unavailable"),
    ],
)
def test_endpoint_model_policy_uses_owned_picker(
    tmp_path, preference, fallback, available, selected
):
    from test_cdpa_core import write_config

    config_path = write_config(tmp_path)
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw["browser"]["default_model"] = "5.6" if preference else "6"
    raw["browser"]["model_effort_gate_required"] = True
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    config = load_cdpa_config(config_path, repository_root=tmp_path)
    store = TaskStore(config)
    endpoint = store.endpoints.add("http://127.0.0.1:9223")
    payload = DashboardAPI(config).normalize_browser_endpoint_update(
        endpoint["endpoint_id"],
        {"model_preference": preference, "model_fallback": fallback},
    )
    worker = CDPAWorker(config, store=store)
    worker._apply_browser_endpoint_update(payload)
    state = store.create_task(
        "endpoint policy",
        browser_endpoint_id=endpoint["endpoint_id"],
        roles=("PLAN",),
        workflow_mode="solo",
    )
    page = FakePaidPage(
        "Medium",
        available_models=[
            ModelRadioOption(index, label, checked=checked, disabled=False)
            for index, (label, checked) in enumerate(available)
        ],
    )
    client = ChatGPTPage(page)
    worker._record_acquired(
        state, "PLAN", AcquiredRole(client, "page-1", "https://chatgpt.com/", True, True)
    )
    snapshot = owned()
    client.assert_ownership = AsyncMockOwnership(snapshot)
    if selected == "unavailable":
        with pytest.raises(UnsafePageStateError, match="unavailable"):
            asyncio.run(client._ensure_selfrepair_model_effort_locked(snapshot))
        assert page.model_select_clicks == 0
        return
    assert asyncio.run(client._ensure_selfrepair_model_effort_locked(snapshot)) == "Extra High"
    assert page.selected_model_name == selected
    clicks = page.model_select_clicks
    prepared = owned(text="prepared prompt")
    assert asyncio.run(
        client._ensure_selfrepair_model_effort_locked(prepared, allow_change=False)
    ) == "Extra High"
    assert page.model_select_clicks == clicks
    assert config.model_catalog["6"].fallback_key is None


def test_endpoint_provider_default_preserves_free_think_and_never_changes_read_only_turn():
    page = FakeFreeThinkPage(pressed="false")
    client = ChatGPTPage(page)
    client.model_effort_gate_required = True
    client.target_model = "6"
    client.allow_free_model_default = True
    snapshot = owned()
    client.assert_ownership = AsyncMockOwnership(snapshot)
    with pytest.raises(UnsafePageStateError):
        asyncio.run(client._ensure_selfrepair_model_effort_locked(snapshot, allow_change=False))
    assert page.think_clicks == 0
    snapshot.stop_visible = True
    with pytest.raises(UnsafePageStateError):
        asyncio.run(client._ensure_selfrepair_model_effort_locked(snapshot))
    assert page.think_clicks == 0
    snapshot.stop_visible = False
    assert asyncio.run(client._ensure_selfrepair_model_effort_locked(snapshot)) == "Think"
    assert page.think_clicks == 1
