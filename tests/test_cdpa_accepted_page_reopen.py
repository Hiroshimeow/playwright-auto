from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_worker import _active_hop
from playwright_auto.chatgpt_models import MessageSnapshot
from playwright_auto.durable import RequestLedger
from test_cdpa_worker import _prepare_sent_waiting_task, ready_client

CONVERSATION = "https://chatgpt.com/c/11111111-2222-4333-8444-555555555555"


class ReopenActions:
    def __init__(self, state, role, *, mutate=None, with_message=True, hop=None):
        self.reopen_calls = []
        self.send_calls = 0
        record = state["roles"][role]
        client = ready_client(state, role)
        snapshot = client.assert_ownership.return_value
        messages = ()
        if with_message:
            messages = (
                MessageSnapshot("user", "u1", "t1", hop["prompt"], ()),
            )
        snapshot = replace(
            snapshot, url=CONVERSATION, page_id=str(record["page_id"]), messages=messages,
        )
        if mutate:
            snapshot = replace(snapshot, **mutate)
        client.assert_ownership = AsyncMock(return_value=snapshot)
        client.page = SimpleNamespace(url=CONVERSATION)
        client.send = AsyncMock(side_effect=AssertionError("reopen must never Send"))
        self.client = client
        self.acquired = AcquiredRole(
            client=client, page_id=str(record["page_id"]), url=CONVERSATION,
            created=True, new_chat=False,
        )

    async def locate_owned(self, *_args, **_kwargs):
        return None

    async def reopen(self, *_args, **kwargs):
        self.reopen_calls.append(kwargs)
        return self.acquired


def _setup(tmp_path, task_id, *, conversation_url=CONVERSATION, temporary=False):
    store, state, worker, _path, hop, _receipt, _ = _prepare_sent_waiting_task(
        tmp_path, task_id=task_id, conversation_mode="temporary" if temporary else None,
    )
    worker.config = replace(worker.config, workspace_timeout_seconds=0.0)
    hop["conversation_url"] = conversation_url
    state["roles"]["PLAN"]["page_url"] = conversation_url
    return state, worker, hop


def _run(worker, state, actions):
    return asyncio.run(
        worker._owned_or_block(state, "PLAN", actions, require_accepted_page=True)
    )


def test_persistent_accepted_page_missing_reopens_exact_saved_conversation(tmp_path):
    state, worker, hop = _setup(tmp_path, "reopen-ok")
    attempts = RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts
    actions = ReopenActions(state, "PLAN", hop=hop)
    result = _run(worker, state, actions)
    assert result is actions.acquired
    assert actions.reopen_calls == [{"require_clean_ready": False, "foreground": False}]
    assert state["status"] != "BLOCKED"
    assert actions.client.send.await_count == 0
    assert RequestLedger(hop["ledger_path"]).get(hop["request_id"]).attempts == attempts


@pytest.mark.parametrize(
    "mutate,with_message",
    [
        ({"page_id": "page-other"}, True),
        ({"page_team": "other-team"}, True),
        ({"page_task_id": "other-task"}, True),
        ({"page_role": "other-role"}, True),
        (None, False),
    ],
)
def test_reopened_page_with_other_identity_or_missing_user_message_blocks(
    tmp_path, mutate, with_message
):
    state, worker, hop = _setup(tmp_path, "reopen-mismatch")
    actions = ReopenActions(state, "PLAN", mutate=mutate, with_message=with_message, hop=hop)
    assert _run(worker, state, actions) is None
    assert state["status"] == "BLOCKED"
    assert state["block_code"] == "inflight_page_identity_changed"
    assert actions.client.send.await_count == 0


def test_reopened_page_on_other_conversation_blocks(tmp_path):
    state, worker, hop = _setup(tmp_path, "reopen-other-url")
    actions = ReopenActions(state, "PLAN", hop=hop)
    actions.acquired = replace(
        actions.acquired, url="https://chatgpt.com/c/99999999-2222-4333-8444-555555555555"
    )
    assert _run(worker, state, actions) is None
    assert state["block_code"] == "inflight_page_identity_changed"


@pytest.mark.parametrize("url", ["https://chatgpt.com/", "https://chatgpt.com/c/local-chatgpt-abc"])
def test_provisional_or_unsaved_url_never_reopens(tmp_path, url):
    state, worker, hop = _setup(tmp_path, "reopen-provisional", conversation_url=url)
    actions = ReopenActions(state, "PLAN", hop=hop)
    result = _run(worker, state, actions)
    assert result is None
    assert actions.reopen_calls == []
    assert state["status"] == "BLOCKED"


def test_temporary_workflow_still_blocks_without_reopen(tmp_path):
    state, worker, hop = _setup(tmp_path, "reopen-temporary", temporary=True)
    actions = ReopenActions(state, "PLAN", hop=hop)
    assert _run(worker, state, actions) is None
    assert actions.reopen_calls == []
    assert state["block_code"] == "temporary_repair_document_unavailable"
