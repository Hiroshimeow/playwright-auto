from __future__ import annotations

import asyncio
import ctypes
from dataclasses import replace
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import playwright_auto.cdpa_actions as actions_module
import playwright_auto.workspace as workspace_module
from playwright_auto.cdpa_actions import (
    AcquiredRole,
    CDPATabActions,
    RoleOwnershipError,
    TeamCloseError,
)
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.chatgpt import (
    ChatGPTState,
    ComposerConflictError,
    ManualInputPendingError,
    RateLimitBlockedError,
)

from test_cdpa_core import write_config


class FakeLocator:
    @property
    def first(self):
        return self

    async def wait_for(self, **_kwargs):
        return None


class FakeBranchResponse:
    url = "https://chatgpt.com/backend-api/conversation/new_branch"
    status = 200

    def __init__(self, conversation_id):
        self.conversation_id = conversation_id

    async def json(self):
        return {"conversation": {"conversation_id": self.conversation_id}}


class FakePage:
    def __init__(self, *, page_id, role, team, task_id=None):
        self.url = "https://chatgpt.com/c/test"
        self.closed = False
        self.front = False
        self.goto_calls = []
        self.listeners = {}
        self.snapshot_value = SimpleNamespace(
            page_id=page_id,
            page_role=role,
            page_team=team,
            page_task_id=task_id,
            composer_text="",
            composer_present=True,
            composer_editable=True,
            stop_visible=False,
            blocking_dialogs=(),
            attachment_markers=(),
            state=ChatGPTState.NEW_CHAT,
            requires_login=False,
            url=self.url,
        )

    def is_closed(self):
        return self.closed

    async def evaluate(self, _script):
        snap = self.snapshot_value
        return {
            "url": self.url,
            "title": "",
            "role": snap.page_role,
            "page_id": snap.page_id,
            "binding_id": getattr(snap, "page_binding_id", None),
            "task_id": snap.page_task_id,
            "team": snap.page_team,
        }

    async def goto(self, url, **_kwargs):
        self.goto_calls.append(url)
        error = getattr(self, "goto_error", None)
        if error is not None:
            raise error
        self.url = url
        self.snapshot_value.url = url
        if url.startswith("https://chatgpt.com/branch/"):
            response = FakeBranchResponse(self.branch_backend_conversation_id)
            for listener in tuple(self.listeners.get("response", ())):
                listener(response)
            target = getattr(self, "canonical_url_after_wait", None)
            if target is not None:
                self.url = target
                self.snapshot_value.url = target

    def on(self, event, listener):
        self.listeners.setdefault(event, []).append(listener)

    def remove_listener(self, event, listener):
        listeners = self.listeners.get(event, [])
        if listener in listeners:
            listeners.remove(listener)

    def locator(self, _selector):
        return FakeLocator()

    async def bring_to_front(self):
        self.front = True

    async def wait_for_url(self, predicate, **_kwargs):
        target = getattr(self, "canonical_url_after_wait", None)
        if target is not None:
            self.url = target
            self.snapshot_value.url = target
        if not predicate(self.url):
            raise TimeoutError("URL did not canonicalize")

    async def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, page, *, timeout_ms=0):
        self.page = page
        self.timeout_ms = timeout_ms
        self.binding = None
        self.preflight_calls = []
        self.prepare_calls = []
        self.bind_calls = []
        self.clean_ready_calls = []
        self.clear_calls = []
        self.set_role_calls = []
        self.events = []
        self.send_calls = []

    async def snapshot(self):
        error = getattr(self.page, "snapshot_error", None)
        if error is not None:
            raise error
        return self.page.snapshot_value

    async def assert_ownership(self):
        error = getattr(self.page, "snapshot_error", None)
        if error is not None:
            raise error
        return self.page.snapshot_value

    async def restore_identity(self, *, page_id, role, task_id, team, binding_id=None):
        self.binding = SimpleNamespace(
            page_id=page_id,
            role=role,
            binding_id=binding_id,
        )
        self.page.snapshot_value.page_id = page_id
        self.page.snapshot_value.page_role = role
        self.page.snapshot_value.page_task_id = task_id
        self.page.snapshot_value.page_team = team
        return self.page.snapshot_value

    async def set_role(self, role, *, allow_rebind=False, force_new_page_id=False):
        self.set_role_calls.append((role, allow_rebind, force_new_page_id))
        page_id = (
            f"fresh-page-{getattr(self.page, 'generated_index', 0)}"
            if force_new_page_id
            else (self.page.snapshot_value.page_id or "assigned-page")
        )
        self.binding = SimpleNamespace(page_id=page_id, role=role)
        self.page.snapshot_value.page_id = page_id
        self.page.snapshot_value.page_role = role
        return {"page_id": page_id, "page_role": role}

    async def task_preflight(self, task_id):
        self.preflight_calls.append(task_id)
        error = getattr(self.page, "preflight_error", None)
        if error is not None:
            raise error
        return {
            "task_id": task_id,
            "previous_task_id": self.page.snapshot_value.page_task_id,
            "requires_new_chat": self.page.snapshot_value.page_task_id != task_id,
        }

    async def wait_until_clean_ready(self, *, timeout_ms=None, **_kwargs):
        self.clean_ready_calls.append(timeout_ms)
        self.events.append("ready")
        error = getattr(self.page, "clean_ready_error", None)
        if error is not None:
            raise error
        snapshot = self.page.snapshot_value
        if snapshot.composer_text.strip() or snapshot.attachment_markers:
            raise ManualInputPendingError(
                "composer still contains manual text or attachments; automated mutation blocked"
            )
        return snapshot

    async def clear(self, *, force=False, discard_attachments=False, timeout_ms=None):
        self.clear_calls.append((force, discard_attachments, timeout_ms))
        if self.page.snapshot_value.stop_visible:
            raise RuntimeError("page is already responding")
        self.page.snapshot_value.composer_text = ""
        if discard_attachments:
            self.page.snapshot_value.attachment_markers = ()

    async def bind_task_identity(self, task_id, team, *, binding_id=None):
        self.bind_calls.append((task_id, team))
        self.events.append("bind")
        error = getattr(self.page, "bind_error", None)
        if error is not None:
            raise error
        self.page.snapshot_value.page_task_id = task_id
        self.page.snapshot_value.page_team = team
        if self.binding is not None:
            self.binding = SimpleNamespace(
                page_id=self.binding.page_id,
                role=self.binding.role,
                binding_id=binding_id,
            )
        return {"task_id": task_id, "team": team, "binding_id": binding_id}

    async def prepare_task(self, task_id, *, force_new_chat=False):
        self.prepare_calls.append((task_id, force_new_chat))
        reused = self.page.snapshot_value.page_task_id == task_id and not force_new_chat
        if not reused:
            self.page.url = "https://chatgpt.com/"
            self.page.snapshot_value.url = self.page.url
        return {"reused": reused}

    async def new_chat(self, *, expected_draft_text=None, **_kwargs):
        if expected_draft_text != self.page.snapshot_value.composer_text:
            raise RuntimeError("draft provenance mismatch")
        self.page.snapshot_value.composer_text = ""
        return "fake"

    async def send(self, *_args, **_kwargs):
        self.send_calls.append((_args, _kwargs))
        raise AssertionError("branch primitive must not Send")


class FakeCDPSession:
    def __init__(self, context, page):
        self.context = context
        self.page = page

    async def send(self, method, params):
        self.context.lifecycle_calls.append(
            (
                self.page,
                method,
                dict(params),
                self.page.snapshot_value.page_task_id,
                self.page.snapshot_value.page_team,
            )
        )
        if self.context.cdp_error is not None:
            raise self.context.cdp_error
        return {}

    async def detach(self):
        self.context.detached_sessions += 1


class FakeContext:
    def __init__(
        self,
        pages=None,
        *,
        draft_on_new="",
        cdp_error=None,
        goto_error=None,
        clean_ready_error=None,
        bind_error=None,
        branch_canonical_url="https://chatgpt.com/c/cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        branch_backend_conversation_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    ):
        self.pages = list(pages or [])
        self.draft_on_new = draft_on_new
        self.cdp_error = cdp_error
        self.goto_error = goto_error
        self.clean_ready_error = clean_ready_error
        self.bind_error = bind_error
        self.branch_canonical_url = branch_canonical_url
        self.branch_backend_conversation_id = branch_backend_conversation_id
        self.lifecycle_calls = []
        self.detached_sessions = 0
        self.new_page_calls = 0

    async def new_page(self):
        self.new_page_calls += 1
        page = FakePage(page_id=None, role=None, team=None)
        page.generated_index = self.new_page_calls
        page.snapshot_value.composer_text = self.draft_on_new
        page.goto_error = self.goto_error
        page.clean_ready_error = self.clean_ready_error
        page.bind_error = self.bind_error
        page.canonical_url_after_wait = self.branch_canonical_url
        page.branch_backend_conversation_id = self.branch_backend_conversation_id
        self.pages.append(page)
        return page

    async def new_cdp_session(self, page):
        return FakeCDPSession(self, page)


class FakeWorkspace:
    async def bind(
        self,
        role,
        page,
        *,
        timeout_ms=0,
        force_new_page_id=False,
    ):
        page_id = (
            f"fresh-page-{page.generated_index}"
            if force_new_page_id
            else "fresh-page"
        )
        page.snapshot_value.page_id = page_id
        page.snapshot_value.page_role = role
        client = FakeClient(page, timeout_ms=timeout_ms)
        client.binding = SimpleNamespace(page_id=page_id, role=role)
        return client

    async def open_role(
        self,
        context,
        role,
        *,
        url="https://chatgpt.com/",
        timeout_ms=0,
        force_new_page_id=False,
    ):
        page = await context.new_page()
        await page.goto(url)
        return await self.bind(
            role,
            page,
            timeout_ms=timeout_ms,
            force_new_page_id=force_new_page_id,
        )


def manifest(
    *,
    team="new-team",
    task_id="task-1",
    physical_role="PLAN",
    page_id=None,
    page_url="https://chatgpt.com/c/test",
    conversation_url=None,
):
    hops = []
    active_hop_id = None
    if conversation_url:
        active_hop_id = 1
        hops = [
            {
                "hop_id": 1,
                "target_role": "PLAN",
                "conversation_url": conversation_url,
            }
        ]
    return {
        "task_id": task_id,
        "active_hop_id": active_hop_id,
        "hops": hops,
        "team": team,
        "reusable_teams": ["old-newest", "old-older"],
        "roles": {
            "PLAN": {
                "physical_role": physical_role,
                "page_id": page_id,
                "page_url": page_url,
            }
        },
    }


SOURCE_CONVERSATION_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ASSISTANT_MESSAGE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TARGET_CONVERSATION_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
TARGET_CONVERSATION_URL = f"https://chatgpt.com/c/{TARGET_CONVERSATION_ID}"
BRANCH_URL = (
    "https://chatgpt.com/branch/"
    f"{SOURCE_CONVERSATION_ID}/{ASSISTANT_MESSAGE_ID}"
)


def test_workspace_open_role_can_force_fresh_page_identity(monkeypatch):
    monkeypatch.setattr(workspace_module, "ChatGPTPage", FakeClient)
    context = FakeContext()
    workspace = workspace_module.ChatGPTWorkspace()

    client = asyncio.run(
        workspace.open_role(
            context,
            "PLAN",
            url=BRANCH_URL,
            timeout_ms=1234,
            force_new_page_id=True,
        )
    )

    assert context.new_page_calls == 1
    assert client.page.goto_calls == [BRANCH_URL]
    assert client.set_role_calls == [("PLAN", False, True)]
    assert client.binding.page_id == "fresh-page-1"


def test_fresh_chat_opens_exact_url_and_binds_task_identity(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext()
    actions = CDPATabActions(context, config)
    current = manifest(
        team="agent-temporary",
        task_id="agent-temporary-g1",
        physical_role="agent-temporary-agent",
        page_id=None,
        page_url=None,
    )

    acquired = asyncio.run(
        actions.fresh_chat(
            current,
            "PLAN",
            url="https://chatgpt.com/?temporary-chat=true",
        )
    )

    assert context.new_page_calls == 1
    assert acquired.created is True
    assert acquired.new_chat is True
    assert acquired.url == "https://chatgpt.com/?temporary-chat=true"
    assert acquired.client.page.goto_calls == ["https://chatgpt.com/?temporary-chat=true"]
    assert acquired.client.bind_calls == [("agent-temporary-g1", "agent-temporary")]


def test_branch_from_anchor_opens_native_route_and_binds_clean_fresh_target(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext()
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(
        actions.branch_from_anchor(
            manifest(physical_role="multi-bootstrap-branch-core-dev"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
        )
    )

    assert context.new_page_calls == 1
    assert acquired.client.page.goto_calls == [BRANCH_URL]
    assert acquired.page_id == "fresh-page-1"
    assert acquired.created is True
    assert acquired.new_chat is True
    assert acquired.client.events == ["ready", "bind"]
    assert acquired.client.clean_ready_calls == [
        round(config.workspace_timeout_seconds * 1000)
    ]
    assert acquired.client.bind_calls == [("task-1", "new-team")]
    assert acquired.client.page.snapshot_value.page_role == "multi-bootstrap-branch-core-dev"
    assert acquired.client.page.snapshot_value.page_task_id == "task-1"
    assert acquired.client.page.snapshot_value.page_team == "new-team"
    assert acquired.client.send_calls == []


def test_branch_from_anchor_clears_rehydrated_text_once_before_bind(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    cleared = []

    async def fake_clear(page, **_kwargs):
        cleared.append(page)
        page.snapshot_value.composer_text = ""
        page.snapshot_value.state = ChatGPTState.NEW_CHAT

    monkeypatch.setattr(actions_module, "clear_composer", fake_clear)

    acquired = asyncio.run(
        actions.branch_from_anchor(
            manifest(physical_role="new-team-dev"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
            clean_for_send=True,
        )
    )

    assert context.new_page_calls == 1
    assert cleared == [acquired.client.page]
    assert acquired.client.clean_ready_calls == [
        round(config.workspace_timeout_seconds * 1000)
    ]
    assert acquired.client.bind_calls == [("task-1", "new-team")]
    assert acquired.client.page.closed is False
    assert acquired.client.page.snapshot_value.composer_text == ""


def test_branch_from_anchor_clear_rehydration_closes_fresh_page_without_retry(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    clear_calls = []

    async def rehydrating_clear(page, **_kwargs):
        clear_calls.append(page)
        page.snapshot_value.composer_text = ""
        asyncio.get_running_loop().call_later(
            0.05,
            setattr,
            page.snapshot_value,
            "composer_text",
            "stale bootstrap draft",
        )

    monkeypatch.setattr(actions_module, "clear_composer", rehydrating_clear)

    with pytest.raises((ComposerConflictError, ManualInputPendingError), match="composer|draft"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
                clean_for_send=True,
            )
        )

    assert context.new_page_calls == 1
    assert len(clear_calls) == 1
    assert context.pages[-1].closed is True


def test_branch_from_anchor_clear_failure_closes_fresh_page_without_retry(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    clear_calls = []

    async def failing_clear(page, **_kwargs):
        clear_calls.append(page)
        raise RuntimeError("clear failed")

    monkeypatch.setattr(actions_module, "clear_composer", failing_clear)

    with pytest.raises(ComposerConflictError, match="clear failed"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
                clean_for_send=True,
            )
        )

    assert context.new_page_calls == 1
    assert len(clear_calls) == 1
    assert context.pages[-1].closed is True


def test_branch_from_anchor_post_clear_snapshot_failure_stays_manual_conflict(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    clear_calls = []

    async def clear_then_break_snapshot(page, **_kwargs):
        clear_calls.append(page)
        page.snapshot_value.composer_text = ""
        page.snapshot_error = RuntimeError("snapshot ambiguous")

    monkeypatch.setattr(actions_module, "clear_composer", clear_then_break_snapshot)

    with pytest.raises(ComposerConflictError, match="snapshot ambiguous"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
                clean_for_send=True,
            )
        )

    assert context.new_page_calls == 1
    assert len(clear_calls) == 1
    assert context.pages[-1].closed is True


def test_branch_from_anchor_discards_fresh_target_attachments_before_bind(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    original_new_page = context.new_page

    async def new_page_with_attachment():
        page = await original_new_page()
        page.snapshot_value.attachment_markers = ("manual.txt",)
        return page

    context.new_page = new_page_with_attachment

    acquired = asyncio.run(
        actions.branch_from_anchor(
            manifest(physical_role="new-team-dev"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
            clean_for_send=True,
        )
    )

    assert context.new_page_calls == 1
    assert acquired.client.clear_calls == [
        (True, True, round(config.workspace_timeout_seconds * 1000))
    ]
    assert acquired.client.page.snapshot_value.attachment_markers == ()
    assert acquired.client.bind_calls == [("task-1", "new-team")]
    assert acquired.client.page.closed is False


def test_branch_from_anchor_preserves_rate_limit_without_clearing_draft(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(draft_on_new="stale bootstrap draft")
    actions = CDPATabActions(context, config)
    clear_calls = []

    original_new_page = context.new_page

    async def new_rate_limited_page():
        page = await original_new_page()
        page.snapshot_value.blocking_dialogs = ("Too many requests",)
        return page

    context.new_page = new_rate_limited_page

    async def forbidden_clear(page, **_kwargs):
        clear_calls.append(page)

    monkeypatch.setattr(actions_module, "clear_composer", forbidden_clear)

    with pytest.raises(RateLimitBlockedError, match="rate limit"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
                clean_for_send=True,
            )
        )

    assert context.new_page_calls == 1
    assert clear_calls == []
    assert context.pages[-1].closed is True


@pytest.mark.parametrize("draft,attachments", [
    ("stale target draft", ()),
    ("", ("stale.txt",)),
    ("stale target draft", ("stale.txt",)),
    ("", ()),
])
def test_acquire_cleans_only_routed_target_before_task_binding(tmp_path, monkeypatch, draft, attachments):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    target = FakePage(
        page_id="recorded-page",
        role="new-team-plan",
        team="new-team",
        task_id="task-1",
    )
    target.snapshot_value.composer_text = draft
    target.snapshot_value.attachment_markers = attachments
    target.snapshot_value.manual_input_pending = bool(draft or attachments)
    unrelated = FakePage(
        page_id="other-page",
        role="new-team-review",
        team="new-team",
        task_id="task-1",
    )
    unrelated.snapshot_value.stop_visible = True
    unrelated.snapshot_value.composer_text = "operator steering while responding"
    client = FakeClient(target, timeout_ms=1234)
    client.binding = SimpleNamespace(page_id="recorded-page", role="new-team-plan")
    context = FakeContext([target, unrelated])
    actions = CDPATabActions(context, config)
    order = []

    async def matches(*_args, **_kwargs):
        return [(client, target.snapshot_value)]

    async def fake_clear_composer(page, **_kwargs):
        order.append("clear")
        page.snapshot_value.composer_text = ""
        page.snapshot_value.manual_input_pending = False

    original_clear = client.clear

    async def ordered_clear(**kwargs):
        order.append("clear")
        await original_clear(**kwargs)
        target.snapshot_value.manual_input_pending = False

    original_bind = client.bind_task_identity

    async def ordered_bind(task_id, team):
        assert target.snapshot_value.composer_text == ""
        assert target.snapshot_value.attachment_markers == ()
        order.append("bind")
        return await original_bind(task_id, team)

    client.clear = ordered_clear
    client.bind_task_identity = ordered_bind
    monkeypatch.setattr(actions, "_matching_clients", matches)
    monkeypatch.setattr(actions_module, "clear_composer", fake_clear_composer)

    state = manifest(
        physical_role="new-team-plan",
        page_id="recorded-page",
        page_url=target.url,
    )
    acquired = asyncio.run(actions.acquire(state, "PLAN", clean_for_send=True))
    assert acquired.client is client
    if draft or attachments:
        assert order[:2] == ["clear", "bind"]
    else:
        assert order[:1] == ["bind"]
    if attachments:
        assert client.clear_calls == [
            (True, True, round(config.workspace_timeout_seconds * 1000))
        ]
    else:
        assert client.clear_calls == []
    assert target.snapshot_value.composer_text == ""
    assert target.snapshot_value.attachment_markers == ()
    assert target.snapshot_value.page_task_id == "task-1"
    assert target.snapshot_value.page_team == "new-team"
    assert unrelated.snapshot_value.stop_visible is True
    assert unrelated.snapshot_value.composer_text == "operator steering while responding"


def test_adopt_conversation_opens_exact_url_binds_without_send(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    url = "https://chatgpt.com/c/solo-adopt-exact"
    context = FakeContext()
    actions = CDPATabActions(context, config)
    state = manifest(
        page_id=None,
        page_url=None,
        conversation_url=url,
    )

    adopted = asyncio.run(actions.adopt_conversation(state, "PLAN", url=url))

    assert context.new_page_calls == 1
    assert adopted.url == url
    assert adopted.new_chat is False
    assert adopted.conversation_id == "solo-adopt-exact"
    assert adopted.client.page.goto_calls == [url]
    assert adopted.client.bind_calls == [("task-1", "new-team")]
    assert adopted.client.send_calls == []


def test_adopt_conversation_redirect_fails_closed_and_closes_page(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)

    class RedirectWorkspace(FakeWorkspace):
        async def open_role(self, *args, **kwargs):
            client = await super().open_role(*args, **kwargs)
            client.page.url = "https://chatgpt.com/"
            client.page.snapshot_value.url = client.page.url
            return client

    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", RedirectWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    url = "https://chatgpt.com/c/solo-adopt-redirect"
    context = FakeContext()
    actions = CDPATabActions(context, config)

    with pytest.raises(RoleOwnershipError, match="redirected away"):
        asyncio.run(actions.adopt_conversation(manifest(), "PLAN", url=url))

    assert context.new_page_calls == 1
    assert context.pages[-1].closed is True


def test_restart_exact_reopens_same_conversation_with_fresh_page_identity(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    url = "https://chatgpt.com/c/exact-solo-conversation"
    old_page = FakePage(
        page_id="old-page",
        role="PLAN",
        team="new-team",
        task_id="task-1",
    )
    old_page.url = url
    old_page.snapshot_value.url = url
    context = FakeContext([old_page])
    actions = CDPATabActions(context, config)
    state = manifest(
        page_id="old-page",
        page_url=url,
        conversation_url=url,
    )

    restarted = asyncio.run(actions.restart_exact(state, "PLAN", url=url))

    assert old_page.closed is True
    assert restarted.page_id == "fresh-page-1"
    assert restarted.url == url
    assert restarted.new_chat is False
    assert restarted.client.page.snapshot_value.page_task_id == "task-1"
    assert restarted.client.page.snapshot_value.page_team == "new-team"


def test_reopen_existing_conversation_never_uses_branch_composer_cleanup(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    page = FakePage(
        page_id="recorded-page",
        role="new-team-plan",
        team="new-team",
        task_id="task-1",
    )
    page.snapshot_value.composer_text = "manual existing draft"
    client = FakeClient(page, timeout_ms=1234)
    client.binding = SimpleNamespace(page_id="recorded-page", role="new-team-plan")
    context = FakeContext([page])
    actions = CDPATabActions(context, config)
    clear_calls = []

    async def locate_owned(*_args, **_kwargs):
        return AcquiredRole(
            client=client,
            page_id="recorded-page",
            url=page.url,
            created=False,
            new_chat=False,
        )

    async def forbidden_clear(target, **_kwargs):
        clear_calls.append(target)

    monkeypatch.setattr(actions, "locate_owned", locate_owned)
    monkeypatch.setattr(actions_module, "clear_composer", forbidden_clear)

    with pytest.raises(ManualInputPendingError, match="manual text|attachments"):
        asyncio.run(
            actions.reopen(
                manifest(
                    physical_role="new-team-plan",
                    page_id="recorded-page",
                    page_url=page.url,
                ),
                "PLAN",
            )
        )

    assert clear_calls == []
    assert context.new_page_calls == 0
    assert page.closed is False
    assert page.snapshot_value.composer_text == "manual existing draft"


def test_branch_from_anchor_uses_backend_uuid_while_frontend_remains_provisional(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    provisional_url = "https://chatgpt.com/c/WEB:temporary-branch"
    context = FakeContext(
        branch_canonical_url=provisional_url,
        branch_backend_conversation_id=TARGET_CONVERSATION_ID,
    )
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(
        actions.branch_from_anchor(
            manifest(physical_role="new-team-dev"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
        )
    )

    assert acquired.url == provisional_url
    assert acquired.client.bind_calls == [("task-1", "new-team")]
    assert acquired.client.page.closed is False


def test_branch_from_anchor_missing_backend_identity_is_bounded(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(
        branch_canonical_url="https://chatgpt.com/c/WEB:temporary-branch",
        branch_backend_conversation_id=None,
    )
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError) as captured:
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    assert type(captured.value).__name__ == "BranchTargetUnresolvedError"
    assert context.new_page_calls == 1
    assert context.pages[-1].closed is True
    assert context.pages[-1].snapshot_value.page_task_id is None
    assert context.pages[-1].snapshot_value.page_team is None


def test_branch_from_anchor_rejects_eventual_source_alias_before_task_bind(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(
        branch_canonical_url="https://chatgpt.com/c/WEB:temporary-source-alias",
        branch_backend_conversation_id=SOURCE_CONVERSATION_ID,
    )
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError, match="source|donor|alias"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    branch = context.pages[-1]
    assert branch.closed is True
    assert branch.snapshot_value.page_task_id is None
    assert branch.snapshot_value.page_team is None


def test_branch_from_anchor_rejects_foreign_live_conversation_owner_before_task_bind(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    foreign = FakePage(
        page_id="foreign-page",
        role="other-review",
        team="other-team",
        task_id="other-task",
    )
    foreign.url = TARGET_CONVERSATION_URL
    foreign.snapshot_value.url = TARGET_CONVERSATION_URL

    async def inspect(page, **_kwargs):
        snapshot = page.snapshot_value
        return {
            "page_id": snapshot.page_id,
            "role": snapshot.page_role,
            "team": snapshot.page_team,
            "task_id": snapshot.page_task_id,
            "url": snapshot.url,
        }

    monkeypatch.setattr(actions_module, "inspect_page_metadata", inspect)
    context = FakeContext([foreign])
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError, match="writable|owner"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(physical_role="new-team-dev"),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    branch = context.pages[-1]
    assert branch.closed is True
    assert branch.snapshot_value.page_task_id is None
    assert branch.snapshot_value.page_team is None
    assert foreign.closed is False


def test_branch_from_same_anchor_is_independent_of_closed_source_and_repeats_fresh(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    source = FakePage(
        page_id="source-page",
        role="bootstrap",
        team="bootstrap-team",
        task_id="bootstrap-task",
    )
    source.closed = True
    source_before = vars(source.snapshot_value).copy()
    context = FakeContext([source])
    actions = CDPATabActions(context, config)

    first = asyncio.run(
        actions.branch_from_anchor(
            manifest(team="team-a", task_id="task-a", physical_role="team-a-dev"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
        )
    )
    second_conversation_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    context.branch_backend_conversation_id = second_conversation_id
    context.branch_canonical_url = f"https://chatgpt.com/c/{second_conversation_id}"
    second = asyncio.run(
        actions.branch_from_anchor(
            manifest(team="team-b", task_id="task-b", physical_role="team-b-review"),
            "PLAN",
            source_conversation_id=SOURCE_CONVERSATION_ID,
            assistant_message_id=ASSISTANT_MESSAGE_ID,
        )
    )

    assert source.closed is True
    assert vars(source.snapshot_value) == source_before
    assert context.new_page_calls == 2
    assert first.client.page is not second.client.page
    assert first.page_id != second.page_id
    assert first.client.page.goto_calls == second.client.page.goto_calls == [BRANCH_URL]
    assert first.client.page.snapshot_value.page_team == "team-a"
    assert second.client.page.snapshot_value.page_team == "team-b"


@pytest.mark.parametrize(
    ("source_conversation_id", "assistant_message_id"),
    [
        ("", ASSISTANT_MESSAGE_ID),
        ("WEB:temporary", ASSISTANT_MESSAGE_ID),
        (SOURCE_CONVERSATION_ID.upper(), ASSISTANT_MESSAGE_ID),
        (SOURCE_CONVERSATION_ID, "not-a-uuid"),
    ],
)
def test_branch_from_anchor_rejects_noncanonical_ids_before_new_page(
    tmp_path,
    monkeypatch,
    source_conversation_id,
    assistant_message_id,
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext()
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError, match="canonical UUID"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(),
                "PLAN",
                source_conversation_id=source_conversation_id,
                assistant_message_id=assistant_message_id,
            )
        )

    assert context.new_page_calls == 0


@pytest.mark.parametrize(
    "context_kwargs",
    [
        {"clean_ready_error": RuntimeError("not ready")},
        {"bind_error": RuntimeError("bind failed")},
    ],
)
def test_branch_from_anchor_wraps_post_navigation_failure_and_closes_only_new_branch(
    tmp_path, monkeypatch, context_kwargs
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    source = FakePage(
        page_id="source-page",
        role="bootstrap",
        team="bootstrap-team",
        task_id="bootstrap-task",
    )
    context = FakeContext([source], **context_kwargs)
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError, match="branch bootstrap"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    assert source.closed is False
    assert context.new_page_calls == 1
    assert context.pages[-1].closed is True


@pytest.mark.parametrize(
    "error",
    [
        ComposerConflictError("stale bootstrap composer"),
        ManualInputPendingError("manual bootstrap composer"),
        RateLimitBlockedError("bootstrap rate limit"),
    ],
)
def test_branch_from_anchor_preserves_bootstrap_safety_signal_and_closes_new_page(
    tmp_path, monkeypatch, error
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(clean_ready_error=error)
    actions = CDPATabActions(context, config)

    with pytest.raises(type(error), match=str(error)):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    assert context.new_page_calls == 1
    assert context.pages[-1].closed is True


def test_branch_from_anchor_wraps_navigation_failure_after_workspace_closes_page(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(workspace_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext(goto_error=RuntimeError("navigation failed"))
    actions = CDPATabActions(context, config)

    with pytest.raises(actions_module.BranchBootstrapError, match="navigation failed"):
        asyncio.run(
            actions.branch_from_anchor(
                manifest(),
                "PLAN",
                source_conversation_id=SOURCE_CONVERSATION_ID,
                assistant_message_id=ASSISTANT_MESSAGE_ID,
            )
        )

    assert context.new_page_calls == 1
    assert context.pages[-1].closed is True


def test_temporary_web_conversation_remains_non_reopenable():
    assert (
        actions_module._reopenable_conversation_identity(
            "https://chatgpt.com/c/WEB:12345678-1234-4234-8234-123456789abc"
        )
        is None
    )


def test_automatic_refresh_uses_reload_only_and_never_retry_control(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    events = []
    page = SimpleNamespace()

    class Client:
        def __init__(self):
            self.page = page

        async def assert_ownership(self):
            events.append("ownership")
            return SimpleNamespace()

        async def refresh(self, *, timeout_ms):
            assert timeout_ms > 0
            events.append("reload")

    async def fake_delay(target, action, multiplier):
        assert target is page
        assert action == "refresh"
        assert multiplier > 0
        events.append("delay")

    monkeypatch.setattr(actions_module, "action_delay", fake_delay)
    actions = CDPATabActions(FakeContext(), config)
    acquired = AcquiredRole(
        client=Client(),
        page_id="page-plan",
        url="https://chatgpt.com/c/test",
        created=False,
        new_chat=False,
    )

    asyncio.run(actions.refresh(acquired))

    assert events == ["ownership", "delay", "reload", "ownership"]


def test_recovery_refresh_can_reload_exact_bound_page_after_transient_precheck_failure(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    page = FakePage(page_id="page-plan", role="PLAN", team="new-team", task_id="task-1")
    events = []

    class Client:
        def __init__(self):
            self.page = page
            self.binding = SimpleNamespace(page_id="page-plan", role="PLAN")
            self.calls = 0

        async def assert_ownership(self):
            self.calls += 1
            events.append(f"ownership-{self.calls}")
            if self.calls == 1:
                raise RuntimeError("Page.evaluate: Target crashed")
            return page.snapshot_value

        async def refresh(self, *, timeout_ms):
            assert timeout_ms > 0
            events.append("reload")

    async def fake_delay(*_args, **_kwargs):
        events.append("delay")

    monkeypatch.setattr(actions_module, "action_delay", fake_delay)
    actions = CDPATabActions(FakeContext([page]), config)
    acquired = AcquiredRole(
        client=Client(),
        page_id="page-plan",
        url=page.url,
        created=False,
        new_chat=False,
    )

    recovered = asyncio.run(
        actions.refresh(
            acquired,
            manifest=manifest(page_id="page-plan"),
            logical_role="PLAN",
            recover=True,
        )
    )

    assert recovered is acquired
    assert events == ["ownership-1", "delay", "reload", "ownership-2"]


def test_recovery_refresh_known_bad_observation_skips_precheck_with_one_budget(
    tmp_path, monkeypatch
):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    config = replace(config, workspace_timeout_seconds=0.03)
    page = FakePage(page_id="page-plan", role="PLAN", team="new-team", task_id="task-1")
    ownership_calls = 0

    class Client:
        def __init__(self):
            self.page = page
            self.binding = SimpleNamespace(page_id="page-plan", role="PLAN")

        async def assert_ownership(self):
            nonlocal ownership_calls
            ownership_calls += 1
            return page.snapshot_value

        async def refresh(self, *, timeout_ms):
            assert timeout_ms > 0
            await asyncio.Event().wait()

    async def fake_delay(*_args, **_kwargs):
        return None

    monkeypatch.setattr(actions_module, "action_delay", fake_delay)
    actions = CDPATabActions(FakeContext([page]), config)
    acquired = AcquiredRole(
        client=Client(),
        page_id="page-plan",
        url=page.url,
        created=False,
        new_chat=False,
    )

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(
            actions.refresh(
                acquired,
                manifest=manifest(page_id="page-plan"),
                logical_role="PLAN",
                recover=True,
                skip_precheck=True,
            )
        )

    assert time.monotonic() - started < 0.12
    assert ownership_calls == 0


def test_recovery_refresh_refuses_durable_page_id_mismatch(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    page = FakePage(page_id="page-plan", role="PLAN", team="new-team", task_id="task-1")
    reloads = []

    class Client:
        def __init__(self):
            self.page = page
            self.binding = SimpleNamespace(page_id="page-plan", role="PLAN")

        async def assert_ownership(self):
            raise RuntimeError("Execution context was destroyed")

    async def fake_refresh(*_args, **_kwargs):
        reloads.append(True)

    monkeypatch.setattr(actions_module, "refresh_page", fake_refresh)
    actions = CDPATabActions(FakeContext([page]), config)
    acquired = AcquiredRole(
        client=Client(),
        page_id="page-plan",
        url=page.url,
        created=False,
        new_chat=False,
    )

    with pytest.raises(RoleOwnershipError):
        asyncio.run(
            actions.refresh(
                acquired,
                manifest=manifest(page_id="foreign-page"),
                logical_role="PLAN",
                recover=True,
            )
        )

    assert reloads == []


def test_recovery_refresh_closed_target_requires_exact_reacquire(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    page = FakePage(page_id="page-plan", role="PLAN", team="new-team", task_id="task-1")
    page.closed = True
    reloads = []

    class Client:
        def __init__(self):
            self.page = page
            self.binding = SimpleNamespace(page_id="page-plan", role="PLAN")

        async def assert_ownership(self):
            raise RuntimeError("Target closed")

    async def fake_refresh(*_args, **_kwargs):
        reloads.append(True)

    monkeypatch.setattr(actions_module, "refresh_page", fake_refresh)
    actions = CDPATabActions(FakeContext([page]), config)
    actions.locate_owned_metadata = AsyncMock(return_value=None)
    acquired = AcquiredRole(
        client=Client(),
        page_id="page-plan",
        url=page.url,
        created=False,
        new_chat=False,
    )

    with pytest.raises(RoleOwnershipError, match="could not be reacquired exactly"):
        asyncio.run(
            actions.refresh(
                acquired,
                manifest=manifest(page_id="page-plan"),
                logical_role="PLAN",
                recover=True,
            )
        )

    assert reloads == []


def test_matching_clients_skips_free_tabs_and_prefers_latest_terminal_team(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    pages = [
        FakePage(page_id="free", role=None, team=None),
        FakePage(page_id="older", role="PLAN", team="old-older"),
        FakePage(page_id="newest", role="PLAN", team="old-newest"),
    ]
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    actions = CDPATabActions(FakeContext(pages), config)

    matches = asyncio.run(actions._matching_clients(manifest(), "PLAN"))

    assert len(matches) == 1
    assert matches[0][1].page_id == "newest"
    assert matches[0][0].binding.page_id == "newest"


def test_locate_owned_metadata_never_falls_back_to_dom_snapshot(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    owned = FakePage(page_id="owned", role="PLAN", team="new-team", task_id="task-1")

    class NoSnapshotClient(FakeClient):
        async def snapshot(self):
            raise AssertionError("metadata-only locator must not take a DOM snapshot")

    async def fake_metadata(page):
        snap = page.snapshot_value
        return {
            "page_id": snap.page_id,
            "role": snap.page_role,
            "team": snap.page_team,
            "task_id": snap.page_task_id,
            "url": snap.url,
        }

    monkeypatch.setattr(actions_module, "ChatGPTPage", NoSnapshotClient)
    monkeypatch.setattr(actions_module, "inspect_page_metadata", fake_metadata)
    context = FakeContext([owned])
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(actions.locate_owned_metadata(manifest(page_id="owned"), "PLAN"))

    assert acquired is not None
    assert acquired.page_id == "owned"
    assert acquired.url == owned.url
    assert context.lifecycle_calls == []


def test_locate_owned_does_not_focus_or_emulate_page_activation(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    other = FakePage(page_id="other", role="PLAN", team="other-team", task_id="task-1")
    owned = FakePage(page_id="owned", role="PLAN", team="new-team", task_id="task-1")
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    context = FakeContext([other, owned])
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(actions.locate_owned(manifest(page_id="owned"), "PLAN"))

    assert acquired is not None
    assert acquired.page_id == "owned"
    assert owned.front is False
    assert other.front is False
    assert context.lifecycle_calls == []
    assert context.detached_sessions == 0


def test_normal_location_avoids_unsupported_lifecycle_calls(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    owned = FakePage(page_id="owned", role="PLAN", team="new-team", task_id="task-1")
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    context = FakeContext([owned], cdp_error=RuntimeError("unsupported command"))
    actions = CDPATabActions(context, config)

    first = asyncio.run(actions.locate_owned(manifest(page_id="owned"), "PLAN"))
    second = asyncio.run(actions.locate_owned(manifest(page_id="owned"), "PLAN"))

    assert first is not None and second is not None
    assert first.page_id == second.page_id == "owned"
    assert context.lifecycle_calls == []
    assert context.detached_sessions == 0
    assert owned.front is False


def test_acquire_new_role_marks_fresh_chat_for_provisional_identity(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    context = FakeContext()
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(
        actions.acquire(manifest(page_id=None, page_url=None), "PLAN")
    )

    assert acquired.created is True
    assert acquired.url == "https://chatgpt.com/"
    assert acquired.new_chat is True
    assert acquired.client.bind_calls == [("task-1", "new-team")]


def test_terminal_team_reuse_rebinds_without_new_chat(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    page = FakePage(
        page_id="terminal-page",
        role="PLAN",
        team="old-newest",
        task_id="task-old",
    )
    original_url = page.url
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    context = FakeContext([page])
    actions = CDPATabActions(context, config)

    acquired = asyncio.run(actions.acquire(manifest(), "PLAN"))

    assert acquired.page_id == "terminal-page"
    assert acquired.created is False
    assert acquired.new_chat is False
    assert acquired.url == original_url
    assert acquired.client.preflight_calls == ["task-1"]
    assert acquired.client.prepare_calls == []
    assert acquired.client.bind_calls == [("task-1", "new-team")]
    assert page.snapshot_value.page_task_id == "task-1"
    assert page.snapshot_value.page_team == "new-team"
    assert page.front is False
    assert context.lifecycle_calls == []
    assert context.detached_sessions == 0








def test_exact_role_team_task_does_not_override_stale_durable_page_identity(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    pages = [
        FakePage(page_id="terminal", role="PLAN", team="old-newest"),
        FakePage(page_id="current", role="PLAN", team="new-team", task_id="task-1"),
    ]
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    actions = CDPATabActions(FakeContext(pages), config)

    matches = asyncio.run(actions._matching_clients(manifest(page_id="stale-page"), "PLAN"))

    assert matches == []










def test_recorded_offline_role_requires_controlled_reopen(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "random_delay", lambda *_args, **_kwargs: asyncio.sleep(0))
    actions = CDPATabActions(FakeContext(), config)
    state = manifest(
        page_id="closed-page",
        page_url="https://chatgpt.com/",
        conversation_url="https://chatgpt.com/c/exact-conversation",
    )

    with pytest.raises(RoleOwnershipError, match="Open tab"):
        asyncio.run(actions.acquire(state, "PLAN"))

    reopened = asyncio.run(actions.reopen(state, "PLAN"))

    assert reopened.page_id == "closed-page"
    assert reopened.created is True
    assert reopened.client.binding.page_id == "closed-page"
    assert reopened.url == "https://chatgpt.com/c/exact-conversation"
    assert reopened.client.clean_ready_calls == [
        round(config.workspace_timeout_seconds * 1000)
    ]
    assert reopened.client.page.snapshot_value.page_task_id == "task-1"
    assert reopened.client.page.snapshot_value.page_team == "new-team"
    assert reopened.client.page.front is False
    # Prevent background freeze without stealing focus; never use focus emulation.
    assert [entry[1:3] for entry in actions.browser_context.lifecycle_calls] == [
        ("Page.setWebLifecycleState", {"state": "active"})
    ]
    assert actions.browser_context.detached_sessions == 1


@pytest.mark.parametrize("saved,redirect", [
    ("/c/exact-conversation", "/g/g-p-test-project/c/exact-conversation"),
    ("/g/g-p-test-project/c/exact-conversation", "/g/g-p-test-project/c/exact-conversation"),
    ("/c/exact-conversation", "/g/g-p-test-project/c/other-conversation"),
    ("/c/exact-conversation", "/g/g-p-test-project/c/exact-conversation?temporary-chat=true"),
])
def test_reopen_checks_conversation_identity_across_project_urls(tmp_path, monkeypatch, saved, redirect):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "random_delay", lambda *_args, **_kwargs: asyncio.sleep(0))
    original_goto = FakePage.goto

    async def redirect_to_project(page, url, **kwargs):
        await original_goto(page, url, **kwargs)
        page.url = page.snapshot_value.url = "https://chatgpt.com" + redirect

    monkeypatch.setattr(FakePage, "goto", redirect_to_project)
    context = FakeContext()
    actions = CDPATabActions(context, config)
    state = manifest(page_id="closed-page", page_url="https://chatgpt.com" + saved)

    if redirect.endswith("/exact-conversation"):
        reopened = asyncio.run(actions.reopen(state, "PLAN"))
        assert reopened.url == "https://chatgpt.com" + redirect
        assert reopened.page_id == "closed-page"
        assert not reopened.new_chat
    else:
        with pytest.raises(RoleOwnershipError, match="redirected away"):
            asyncio.run(actions.reopen(state, "PLAN"))
        assert context.pages[0].is_closed()


def test_explicit_restart_discards_only_exact_known_automated_draft(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    state = manifest(
        page_id="closed-page",
        conversation_url="https://chatgpt.com/c/WEB:temporary-id",
    )

    matching = FakeContext(draft_on_new="exact automated prompt")
    restarted = asyncio.run(
        CDPATabActions(matching, config).restart(
            state,
            "PLAN",
            known_automated_draft="exact automated prompt",
        )
    )
    assert restarted.client.page.snapshot_value.composer_text == ""
    assert restarted.client.page.closed is False

    mismatched = FakeContext(draft_on_new="manual user draft")
    with pytest.raises(RuntimeError, match="provenance mismatch"):
        asyncio.run(
            CDPATabActions(mismatched, config).restart(
                state,
                "PLAN",
                known_automated_draft="exact automated prompt",
            )
        )
    assert mismatched.pages[0].closed is True


def test_close_team_treats_windows_access_denied_after_observed_close_as_success(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("WinError 5 regression is Windows-specific")
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)

    class WinErrorAfterClosePage(FakePage):
        async def close(self):
            self.closed = True
            raise ctypes.WinError(5)

    owned = WinErrorAfterClosePage(
        page_id="runtime-page", role="PLAN", team="new-team", task_id="task-1"
    )
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(
        actions_module, "action_delay", lambda *_args, **_kwargs: asyncio.sleep(0)
    )
    actions = CDPATabActions(FakeContext([owned]), config)

    assert asyncio.run(actions.close_team(manifest(page_id="runtime-page"))) == 1
    assert owned.closed is True


def test_close_team_uses_role_team_task_and_ignores_stale_page_id(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    owned = FakePage(page_id="runtime-page", role="PLAN", team="new-team", task_id="task-1")
    free = FakePage(page_id="free", role=None, team=None, task_id=None)
    other = FakePage(page_id="other", role="PLAN", team="other-team", task_id="task-1")
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "action_delay", lambda *_args, **_kwargs: asyncio.sleep(0))
    actions = CDPATabActions(FakeContext([owned, free, other]), config)
    state = manifest(page_id="stale-page")

    assert asyncio.run(actions.close_team(state)) == 1
    assert owned.closed is True
    assert free.closed is False
    assert other.closed is False


















def test_reopen_accepted_waiting_skips_clean_composer_requirement(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    actions = CDPATabActions(FakeContext(), config)
    state = manifest(
        page_id="closed-page",
        page_url="https://chatgpt.com/c/exact-conversation",
        conversation_url="https://chatgpt.com/c/exact-conversation",
    )

    reopened = asyncio.run(
        actions.reopen(state, "PLAN", require_clean_ready=False)
    )

    assert reopened.url == "https://chatgpt.com/c/exact-conversation"
    assert reopened.client.clean_ready_calls == []


def test_automatic_reopen_activates_lifecycle_without_focus(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    actions = CDPATabActions(FakeContext(), config)
    state = manifest(
        page_id="closed-page",
        page_url="https://chatgpt.com/c/exact-conversation",
        conversation_url="https://chatgpt.com/c/exact-conversation",
    )

    reopened = asyncio.run(
        actions.reopen(
            state,
            "PLAN",
            require_clean_ready=False,
            foreground=False,
        )
    )

    assert reopened.client.page.front is False
    assert [call[1:3] for call in actions.browser_context.lifecycle_calls] == [
        ("Page.setWebLifecycleState", {"state": "active"})
    ]


def test_restart_temporary_mode_preserves_temporary_url_and_binding_id(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    monkeypatch.setattr(actions_module, "ChatGPTPage", FakeClient)
    monkeypatch.setattr(actions_module, "ChatGPTWorkspace", FakeWorkspace)
    monkeypatch.setattr(
        actions_module,
        "random_delay",
        lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    state = manifest(page_id="closed-page")
    state["conversation_mode"] = "temporary"
    state["roles"]["PLAN"]["binding_id"] = "temp-binding-1"

    restarted = asyncio.run(
        CDPATabActions(FakeContext(), config).restart(state, "PLAN")
    )

    assert restarted.url == "https://chatgpt.com/?temporary-chat=true"
    assert restarted.client.binding.binding_id == "temp-binding-1"


def test_acquire_applies_generation_scoped_reset_request_via_existing_force_new_path(tmp_path, monkeypatch):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    target = FakePage(page_id="recorded-page", role="new-team-plan", team="new-team", task_id="task-1")
    client = FakeClient(target, timeout_ms=1234)
    client.binding = SimpleNamespace(page_id="recorded-page", role="new-team-plan")
    actions = CDPATabActions(FakeContext([target]), config)

    async def matches(*_args, **_kwargs):
        return [(client, target.snapshot_value)]

    monkeypatch.setattr(actions, "_matching_clients", matches)
    state = manifest(
        physical_role="new-team-plan",
        page_id="recorded-page",
        page_url=target.url,
    )
    state["roles"]["PLAN"].update({
        "conversation_generation": 3,
        "reset_applied_generation": 3,
        "reset_requested": True,
        "reset_requested_generation": 3,
    })

    acquired = asyncio.run(actions.acquire(state, "PLAN"))

    assert client.prepare_calls == [("task-1", True)]
    assert acquired.new_chat is True
