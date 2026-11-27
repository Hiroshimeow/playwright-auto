"""Offline regressions for an existing target that changes conversation."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import playwright_auto.cdpa_actions as actions_module
import playwright_auto.cdpa_worker as worker_module
from playwright_auto.cdpa_actions import CDPATabActions, RoleOwnershipError
from playwright_auto.cdpa_worker import _active_hop
from playwright_auto.role_runtime.page_observer import observer_for
from test_cdpa_actions import FakeClient, FakeContext, FakePage, manifest
from test_cdpa_worker import _prepare_sent_waiting_task, setup_task

SAVED = "https://chatgpt.com/c/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "https://chatgpt.com/c/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PROJECT_SAVED = "https://chatgpt.com/g/g-p-project/c/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _instrument_actions(monkeypatch, config, state, role="PLAN", *, current=OTHER, draft="", attachments=(), responding=False, on_assert=None):
    calls = []
    record = state["roles"][role]
    page = FakePage(page_id=record["page_id"], role=record["physical_role"], team=state["team"], task_id=state["task_id"])
    page.url = page.snapshot_value.url = current
    page.snapshot_value.composer_text = draft
    page.snapshot_value.attachment_markers = attachments
    page.snapshot_value.stop_visible = responding
    page.snapshot_value.manual_input_pending = bool(draft or attachments)
    page.snapshot_value.page_binding_id = record.get("binding_id")
    context = FakeContext([page])
    seen = []

    class Client(FakeClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            seen.append(self)

        async def assert_ownership(self):
            if on_assert is not None:
                on_assert(self.page)
            return await super().assert_ownership()

        async def restore_identity(self, **kwargs):
            calls.append("restore_identity")
            return await super().restore_identity(**kwargs)

        async def wait_until_clean_ready(self, **kwargs):
            calls.append("clean_ready")
            return await super().wait_until_clean_ready(**kwargs)

        async def prepare_task(self, *args, **kwargs):
            calls.append("prepare_task")
            return await super().prepare_task(*args, **kwargs)

        async def bind_task_identity(self, *args, **kwargs):
            calls.append("bind_task")
            return await super().bind_task_identity(*args, **kwargs)

        async def known_rate_limit_visible(self):
            calls.append("rate_limit_probe")
            return True

        async def dismiss_known_rate_limit(self, **kwargs):
            calls.append("dismiss_rate_limit")

        async def send(self, *args, **kwargs):
            pytest.fail("Crossed canonical target must never Send")

    monkeypatch.setattr(actions_module, "ChatGPTPage", Client)
    async def no_delay(*args, **kwargs):
        return None
    monkeypatch.setattr(actions_module, "random_delay", no_delay)
    monkeypatch.setattr(actions_module, "action_delay", no_delay)
    actions = CDPATabActions(context, config)
    return actions, page, context, calls


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.parametrize("surface", ["clean", "draft", "attachment", "responding", "home"])
def test_reopen_existing_other_conversation_never_mutates(tmp_path, monkeypatch, clean, surface):
    config, _, _, _ = setup_task(tmp_path)
    state = manifest(page_id="saved-page", page_url=SAVED)
    url = "https://chatgpt.com/" if surface == "home" else OTHER
    draft = "unrelated unsent note" if surface == "draft" else ""
    attachments = ("local-file",) if surface == "attachment" else ()
    actions, page, context, calls = _instrument_actions(monkeypatch, config, state, current=url, draft=draft, attachments=attachments, responding=surface == "responding")
    before = copy.deepcopy(vars(page.snapshot_value))
    with pytest.raises(RoleOwnershipError):
        asyncio.run(actions.reopen(state, "PLAN", require_clean_ready=clean))
    assert page.url == url and page.goto_calls == []
    assert vars(page.snapshot_value) == before
    assert calls == []
    assert context.new_page_calls == 0 and context.lifecycle_calls == []
    assert not page.closed and not page.front


@pytest.mark.parametrize("operation", ["reopen", "acquire"])
def test_existing_canonical_change_during_ownership_read_is_held(tmp_path, monkeypatch, operation):
    config, _, _, _ = setup_task(tmp_path)
    state = manifest(page_id="saved-page", page_url=SAVED)
    def move(page):
        page.url = page.snapshot_value.url = OTHER
        page.snapshot_value.page_task_id = "other-task"
    actions, page, context, calls = _instrument_actions(monkeypatch, config, state, current=SAVED, on_assert=move)
    with pytest.raises(RoleOwnershipError):
        if operation == "reopen":
            asyncio.run(actions.reopen(state, "PLAN", require_clean_ready=False))
        else:
            asyncio.run(actions.acquire(state, "PLAN", clean_for_send=True))
    assert page.url == OTHER and page.snapshot_value.page_task_id == "other-task"
    assert page.goto_calls == [] and calls == []
    assert context.new_page_calls == 0 and context.lifecycle_calls == []
    assert not page.closed and not page.front


@pytest.mark.parametrize("clean", [True, False])
def test_acquire_existing_other_conversation_does_not_prepare_or_bind(tmp_path, monkeypatch, clean):
    config, _, _, _ = setup_task(tmp_path)
    state = manifest(page_id="saved-page", page_url=SAVED)
    actions, page, context, calls = _instrument_actions(monkeypatch, config, state)
    before = copy.deepcopy(vars(page.snapshot_value))
    with pytest.raises(RoleOwnershipError):
        asyncio.run(actions.acquire(state, "PLAN", clean_for_send=clean))
    assert calls == [] and vars(page.snapshot_value) == before
    assert page.url == OTHER and page.goto_calls == []
    assert context.new_page_calls == 0 and context.lifecycle_calls == []


@pytest.mark.parametrize("operation", ["reopen", "acquire"])
@pytest.mark.parametrize("url", [SAVED, PROJECT_SAVED])
def test_exact_saved_conversation_and_project_alias_remain_usable(tmp_path, monkeypatch, operation, url):
    config, _, _, _ = setup_task(tmp_path)
    state = manifest(page_id="saved-page", page_url=SAVED)
    actions, page, context, _ = _instrument_actions(monkeypatch, config, state, current=url)
    if operation == "reopen":
        acquired = asyncio.run(actions.reopen(state, "PLAN", require_clean_ready=False))
    else:
        acquired = asyncio.run(actions.acquire(state, "PLAN", clean_for_send=False))
    assert acquired.page_id == "saved-page" and acquired.url == url and not acquired.created
    assert context.new_page_calls == 0 and page.goto_calls == [] and not page.front


def _ambient(tmp_path, monkeypatch, *, metadata=True, current=SAVED, move_on_install=False):
    _, _, state, worker = setup_task(tmp_path)
    endpoint = state["browser_endpoint_id"]
    record = state["roles"]["PLAN"]
    record.update(page_id="saved-page", page_url=SAVED, browser_endpoint_id=endpoint, binding_id="saved-binding")
    state["status"] = "PAUSED"
    hop = _active_hop(state)
    hop.update(state="waiting", conversation_url=SAVED)
    worker.registry = SimpleNamespace(tasks_by_id={state["task_id"]: state})
    calls = []
    binding = {"taskId": state["task_id"], "team": state["team"], "pageId": "saved-page", "role": record["physical_role"], "bindingId": "saved-binding"}

    class Page:
        url = current
        def is_closed(self):
            return False
        async def evaluate(self, _script):
            return worker_module.WINDOW_NAME_PREFIX + json.dumps(binding) if metadata else ""

    page = Page()

    class Client:
        def __init__(self, page, *, timeout_ms):
            self.page = page
        async def install_page_observer(self):
            calls.append(("observer", self.page.url))
            if move_on_install:
                self.page.url = OTHER

    async def history(client, wait):
        calls.append(("history", client.page.url))

    monkeypatch.setattr(worker_module, "ChatGPTPage", Client)
    monkeypatch.setattr(worker.role_controller, "maintain_history", history)
    return worker, page, endpoint, calls


def test_ambient_cold_metadata_at_other_canonical_is_not_attributed(tmp_path, monkeypatch):
    worker, page, endpoint, calls = _ambient(tmp_path, monkeypatch, current=OTHER)
    asyncio.run(worker._maintain_ambient_page_automation(SimpleNamespace(pages=[page]), endpoint_id=endpoint))
    assert calls == []
    assert id(page) not in worker._ambient_controller_states


@pytest.mark.parametrize("metadata", [True, False])
def test_ambient_warm_cache_cannot_follow_same_target_into_other_conversation(tmp_path, monkeypatch, metadata):
    worker, page, endpoint, calls = _ambient(tmp_path, monkeypatch, metadata=metadata)
    context = SimpleNamespace(pages=[page])
    asyncio.run(worker._maintain_ambient_page_automation(context, endpoint_id=endpoint))
    assert ("history", SAVED) in calls
    before = list(calls)
    worker._ambient_controller_states[id(page)]["old_turn"] = "accepted-old-turn"
    worker._ambient_next_probe_at[id(page)] = float("inf")
    observer_for(page).dom_wake.set()
    page.url = OTHER
    asyncio.run(worker._maintain_ambient_page_automation(context, endpoint_id=endpoint))
    assert calls == before
    assert id(page) not in worker._ambient_controller_states
    assert not worker._ambient_binding_cache.get(id(page))


def test_ambient_rechecks_canonical_after_observer_await(tmp_path, monkeypatch):
    worker, page, endpoint, calls = _ambient(tmp_path, monkeypatch, move_on_install=True)
    asyncio.run(worker._maintain_ambient_page_automation(SimpleNamespace(pages=[page]), endpoint_id=endpoint))
    assert calls == [("observer", SAVED)]
    assert id(page) not in worker._ambient_controller_states


@pytest.mark.parametrize("metadata", [True, False])
def test_ambient_exact_persistent_history_remains_observable(tmp_path, monkeypatch, metadata):
    worker, page, endpoint, calls = _ambient(tmp_path, monkeypatch, metadata=metadata)
    asyncio.run(worker._maintain_ambient_page_automation(SimpleNamespace(pages=[page]), endpoint_id=endpoint))
    assert calls == [("observer", SAVED), ("history", SAVED)]


def _routed_child(tmp_path):
    store, state, worker, path, parent, receipt, _ = _prepare_sent_waiting_task(tmp_path, task_id="canonical-route")
    report = tmp_path / parent["expected_report_path"]
    report.write_text("# Exact report\n\nCDPA-RESULT " + parent["report_result"]["key"] + ": " + json.dumps({"route": "DEV", "handoff": parent["expected_report_path"]}) + "\n", encoding="utf-8")
    class NoBrowser:
        async def locate_owned(self, *args, **kwargs):
            pytest.fail("Verified parent report must route without browser")
    asyncio.run(worker._waiting(state, parent, NoBrowser(), path))
    child = _active_hop(state)
    assert child["target_role"] == "DEV" and child["state"] == "pre_send"
    assert parent["receipt"] == receipt.to_dict()
    role = state["roles"]["DEV"]
    role.update(page_id="saved-dev", page_url=SAVED)
    child["conversation_url"] = SAVED
    ledger_path = Path(parent["ledger_path"])
    assert ledger_path.exists()
    return state, worker, parent, child, ledger_path, ledger_path.read_bytes()


@pytest.mark.parametrize("entry", ["owned_or_block", "acquire_existing_role"])
def test_routed_new_hop_preserves_crossed_target_and_accepted_parent(tmp_path, monkeypatch, entry):
    state, worker, parent, child, ledger, before = _routed_child(tmp_path)
    receipt_before = copy.deepcopy(parent["receipt"])
    request_before = parent["request_id"]
    child_request = child["request_id"]
    actions, page, context, calls = _instrument_actions(monkeypatch, worker.config, state, role="DEV")
    if entry == "owned_or_block":
        assert asyncio.run(worker._owned_or_block(state, "DEV", actions)) is None
        assert state["status"] == "BLOCKED" and state["block_code"] == "CONVERSATION_IDENTITY_MISMATCH"
    else:
        with pytest.raises(RoleOwnershipError):
            asyncio.run(worker._acquire_existing_role(state, "DEV", actions))
    assert calls == [] and page.url == OTHER and page.goto_calls == []
    assert context.new_page_calls == 0 and context.lifecycle_calls == []
    assert not page.closed and not page.front
    assert parent["receipt"] == receipt_before and parent["request_id"] == request_before
    assert child["request_id"] == child_request and child.get("receipt") is None
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("entry", ["owned_or_block", "advance"])
def test_canonical_hold_survives_the_real_blocked_cleanup(tmp_path, monkeypatch, entry):
    state, worker, parent, child, ledger, before = _routed_child(tmp_path)
    receipt_before = copy.deepcopy(parent["receipt"])
    actions, page, context, calls = _instrument_actions(monkeypatch, worker.config, state, role="DEV")
    if entry == "owned_or_block":
        assert asyncio.run(worker._owned_or_block(state, "DEV", actions)) is None
        asyncio.run(worker._release_blocked_workflow_tabs(state, actions))
        saved = state
    else:
        path = Path(state["manifest_path"])
        state = worker.store.save(path, state)
        saved = asyncio.run(worker.advance(path, context, scheduling_tasks=[state], endpoint_id=state["browser_endpoint_id"]))
        assert saved is not None
    # This assertion catches the actual next-step close on the first candidate.
    assert not page.closed, "Blocked cleanup must retain the crossed-canonical target"
    assert page.url == OTHER and page.goto_calls == [] and not page.front
    assert calls == [] and context.new_page_calls == 0 and context.lifecycle_calls == []
    assert saved["status"] == "BLOCKED" and saved["block_code"] == "CONVERSATION_IDENTITY_MISMATCH"
    previous = next(h for h in saved["hops"] if h["hop_id"] == parent["hop_id"])
    assert previous["receipt"] == receipt_before
    assert _active_hop(saved)["request_id"] == child["request_id"]
    assert _active_hop(saved).get("receipt") is None
    assert ledger.read_bytes() == before
