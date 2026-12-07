"""Model/effort initialization belongs to tab acquisition, never the Send boundary."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.chatgpt import ChatGPTPage, UnsafePageStateError
from playwright_auto.chatgpt_errors import ModelVerificationError
from test_cdpa_core import write_config


def worker_and_state(tmp_path: Path):
    conf = write_config(tmp_path)
    raw = json.loads(conf.read_text(encoding="utf-8"))
    raw["browser"]["model_effort_gate_required"] = True
    raw["browser"]["default_model"] = "6"
    raw["browser"]["default_thinking_effort"] = "xhigh"
    conf.write_text(json.dumps(raw), encoding="utf-8")
    config = load_cdpa_config(conf, repository_root=tmp_path)
    store = TaskStore(config)
    endpoint = store.endpoints.add("http://127.0.0.1:9223")
    state = store.create_task(
        "model open test", task_id="model-open-test",
        roles=("PLAN",), workflow_mode="solo",
        browser_endpoint_id=endpoint["endpoint_id"],
    )
    return CDPAWorker(config, store=store), state


def acquired(page_id: str, *, ready=True, new_chat=False, created=True):
    client = SimpleNamespace(
        ensure_model_effort=AsyncMock(
            return_value="Extra High",
            side_effect=None if ready else ModelVerificationError("model unavailable"),
        ),
    )
    return AcquiredRole(
        client=client, page_id=page_id, url="https://chatgpt.com/",
        created=created, new_chat=new_chat,
    )


def test_initialized_once_and_reused_across_reacquired_client(tmp_path):
    worker, state = worker_and_state(tmp_path)
    first = acquired("tab-1")
    worker._record_acquired(state, "PLAN", first)
    assert "model_setup" not in state["roles"]["PLAN"]

    asyncio.run(worker._initialize_model_on_open(state, "PLAN", first))
    assert first.client.ensure_model_effort.await_count == 1
    assert state["roles"]["PLAN"]["model_setup"]["page_id"] == "tab-1"

    asyncio.run(worker._initialize_model_on_open(state, "PLAN", first))
    first.client.ensure_model_effort.assert_awaited_once()

    # The certificate survives manifest serialization and a new page wrapper.
    state = json.loads(json.dumps(state))
    wrapped = acquired("tab-1", created=False)
    worker._record_acquired(state, "PLAN", wrapped)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", wrapped))
    wrapped.client.ensure_model_effort.assert_not_awaited()

    # A physically new tab must not inherit the certificate merely because
    # the browser reused a stored page ID.
    fresh = acquired("tab-1", created=True)
    worker._record_acquired(state, "PLAN", fresh)
    assert "model_setup" not in state["roles"]["PLAN"]
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", fresh))
    fresh.client.ensure_model_effort.assert_awaited_once()


def test_online_route_skips_model_probe_even_without_prior_certificate(tmp_path):
    worker, state = worker_and_state(tmp_path)
    state["roles"]["PLAN"]["page_id"] = "already-online"
    role_page = acquired("already-online", created=False, ready=False)
    worker._record_acquired(state, "PLAN", role_page)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", role_page))
    role_page.client.ensure_model_effort.assert_not_awaited()
    assert state["roles"]["PLAN"]["model_setup_provenance"] == "online_route_no_check"


def test_reopened_page_id_initializes_even_if_adapter_says_not_created(tmp_path):
    worker, state = worker_and_state(tmp_path)
    state["roles"]["PLAN"]["page_id"] = "closed-page"
    reopened = acquired("reopened-page", created=False)
    worker._record_acquired(state, "PLAN", reopened)
    assert state["roles"]["PLAN"]["model_setup_pending"] is True
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", reopened))
    reopened.client.ensure_model_effort.assert_awaited_once()
    assert state["roles"]["PLAN"]["model_setup_provenance"] == "selected_on_open"


def test_new_tab_reinitializes_but_new_chat_on_online_tab_does_not(tmp_path):
    worker, state = worker_and_state(tmp_path)
    first = acquired("tab-1")
    worker._record_acquired(state, "PLAN", first)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", first))

    replacement = acquired("tab-2")
    worker._record_acquired(state, "PLAN", replacement)
    assert "model_setup" not in state["roles"]["PLAN"]
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", replacement))
    replacement.client.ensure_model_effort.assert_awaited_once()

    new_chat = acquired("tab-2", created=False, new_chat=True, ready=False)
    worker._record_acquired(state, "PLAN", new_chat)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", new_chat))
    new_chat.client.ensure_model_effort.assert_not_awaited()

    state["thinking_effort"] = "high"
    changed_policy = acquired("tab-2", created=False, ready=False)
    worker._record_acquired(state, "PLAN", changed_policy)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", changed_policy))
    changed_policy.client.ensure_model_effort.assert_not_awaited()
    assert state["roles"]["PLAN"]["model_setup"]["effort"] == "high"
    assert state["roles"]["PLAN"]["model_setup_provenance"] == "online_route_no_check"

    reopened = acquired("tab-2", created=True)
    worker._record_acquired(state, "PLAN", reopened)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", reopened))
    reopened.client.ensure_model_effort.assert_awaited_once()
    assert state["roles"]["PLAN"]["model_setup_provenance"] == "selected_on_open"


def test_reopened_tab_with_prepared_draft_never_opens_model_menu(tmp_path):
    worker, state = worker_and_state(tmp_path)
    # The previous worker left a draft in this owned tab. Resume may reopen
    # its browser wrapper, but changing a model now risks losing that draft.
    page = acquired("tab-with-draft", created=True, ready=False)
    page.client.assert_ownership = AsyncMock(return_value=SimpleNamespace(
        composer_text="exact prepared task prompt",
        attachment_markers=(),
        stop_visible=False,
    ))
    worker._record_acquired(state, "PLAN", page)
    asyncio.run(worker._initialize_model_on_open(state, "PLAN", page))
    page.client.assert_ownership.assert_awaited_once()
    page.client.ensure_model_effort.assert_not_awaited()
    assert state["roles"]["PLAN"]["model_setup_provenance"] == "online_content_no_check"
    assert "model_setup_pending" not in state["roles"]["PLAN"]


def test_failure_before_prompt_never_marks_model_as_ready(tmp_path):
    worker, state = worker_and_state(tmp_path)
    bad = acquired("tab-1", ready=False)
    worker._record_acquired(state, "PLAN", bad)
    with pytest.raises(ModelVerificationError):
        asyncio.run(worker._initialize_model_on_open(state, "PLAN", bad))
    assert "model_setup" not in state["roles"]["PLAN"]


def test_text_and_send_never_touch_model_picker_or_gate():
    import inspect
    for method in (ChatGPTPage.set_text, ChatGPTPage.send):
        source = inspect.getsource(method)
        assert "_ensure_selfrepair_model_effort_locked" not in source
        assert "_require_model_setup" not in source
        assert "ensure_model_effort" not in source


def test_pre_send_configures_model_before_writing_any_prompt(tmp_path):
    from dataclasses import replace
    from test_cdpa_worker import setup_task, ready_client, FakeActions
    from playwright_auto.cdpa_worker import _active_hop

    _, _, state, worker = setup_task(
        tmp_path, task_id="open-before-prompt", workflow_mode="solo", roles=("DEV",),
    )
    worker.config = replace(worker.config, model_effort_gate_required=True)
    role = state["active_role"]
    client = ready_client(state, role)
    client.ensure_model_effort = AsyncMock(return_value="Extra High")
    client._mark_model_setup_ready = Mock()
    original = AcquiredRole(client, "page-open-first", "https://chatgpt.com/", True, True)
    worker._acquire_workflow_role = AsyncMock(return_value=original)
    actions = FakeActions()
    actions.acquire = AsyncMock(return_value=original)
    actions.fresh_chat = AsyncMock(return_value=original)
    actions.locate_owned = AsyncMock(return_value=original)
    worker._dispatch_browser_provider = AsyncMock(
        return_value=SimpleNamespace(reason="ready"),
    )
    hop = _active_hop(state)
    async def before_prompt():
        assert not hop.get("prompt")
        return "Extra High"
    client.ensure_model_effort.side_effect = before_prompt

    asyncio.run(worker._pre_send(state, hop, actions))

    assert client.ensure_model_effort.await_count == 1, (state["status"], state["active_action"], state.get("block_code"), hop.get("state"), hop.get("prompt"), worker._acquire_workflow_role.await_count, worker._dispatch_browser_provider.await_count)
    assert state["roles"][role]["model_setup"]["page_id"] == "page-open-first"
    assert hop["prompt"] and hop["state"] == "sending"


def test_pre_send_fails_before_prompt_if_model_unavailable(tmp_path):
    from dataclasses import replace
    from test_cdpa_worker import setup_task, ready_client, FakeActions
    from playwright_auto.cdpa_worker import _active_hop

    _, _, state, worker = setup_task(
        tmp_path, task_id="open-model-unavailable", workflow_mode="solo", roles=("DEV",),
    )
    worker.config = replace(worker.config, model_effort_gate_required=True)
    role = state["active_role"]
    client = ready_client(state, role)
    client.ensure_model_effort = AsyncMock(
        side_effect=ModelVerificationError("Extra High unavailable"),
    )
    target = AcquiredRole(client, "page-open-fail", "https://chatgpt.com/", True, True)
    worker._acquire_workflow_role = AsyncMock(return_value=target)
    actions = FakeActions()
    actions.acquire = AsyncMock(return_value=target)
    actions.fresh_chat = AsyncMock(return_value=target)
    actions.locate_owned = AsyncMock(return_value=target)
    worker._dispatch_browser_provider = AsyncMock(
        return_value=SimpleNamespace(reason="ready"),
    )
    hop = _active_hop(state)

    asyncio.run(worker._pre_send(state, hop, actions))

    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "model_verification_blocked"
    assert not hop.get("prompt")
    assert "model_setup" not in state["roles"][role]
