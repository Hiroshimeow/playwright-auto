"""Deadline observations must cover the accepted turn before declaring it empty.

These tests exercise the real RoleController, TaskStore, RequestLedger and route
validation. Only the page observation transport is replaced. The old user is
deliberately included in the immutable pre-Send baseline: it is not new operator
steering. No test launches a browser or changes a live runtime.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from playwright_auto import observability
from playwright_auto.cdpa_actions import AcquiredRole
from playwright_auto.cdpa_worker import _active_hop
from playwright_auto.chatgpt import (
    AuthenticationRequiredError,
    ChatGPTSnapshot,
    ChatGPTState,
    MessageBaseline,
    MessageSnapshot,
    PageBinding,
    PageOwnershipError,
    SendReceipt,
    prompt_digest,
)
from playwright_auto.durable import RequestLedger, RequestStatus
from playwright_auto.role_runtime import Action, Policy, RoleController
from test_cdpa_worker import FakeActions, setup_task


OLD_USER = "old-user-hop81"
OLD_ASSISTANT = "old-assistant-hop81"
CURRENT_USER = "accepted-user-hop89"
CURRENT_ASSISTANT = "assistant-hop89"
CONVERSATION = "accepted-turn-observation"
URL = "https://chatgpt.com/c/" + CONVERSATION


class CountingController(RoleController):
    """Count actual decisions; do not replace their behavior."""

    def __init__(self):
        super().__init__(Policy(timeout_seconds=600.0, response_stable_seconds=5.0))
        self.observed = []

    def decide(self, snapshot, wait, **kwargs):
        self.observed.append(snapshot)
        return super().decide(snapshot, wait, **kwargs)


class ObservationClient:
    """Owned read boundary only; all browser mutation methods are tripwires."""

    def __init__(self, case, cheap, full):
        self.case = case
        self.cheap = cheap
        self.full = full
        self.calls = []
        self.mutations = []

    async def wait_snapshot(self, receipt, *, force_full=False, probe_wait_ms=0):
        assert receipt.to_dict() == self.case.receipt.to_dict()
        self.calls.append((force_full, probe_wait_ms))
        selected = self.full if force_full else self.cheap
        if isinstance(selected, BaseException):
            raise selected
        # The production adapter rejects ownership changes before returning its
        # full snapshot. Model that boundary, never "fix" a wrong-owner frame.
        pins = (
            (selected.page_id, receipt.binding.page_id),
            (selected.page_role, receipt.binding.role),
            (selected.page_task_id, self.case.state["task_id"]),
            (selected.page_team, self.case.state["team"]),
            (selected.session_id, CONVERSATION),
        )
        if any(actual != expected for actual, expected in pins):
            raise PageOwnershipError("owned observation changed identity")
        return selected

    def page_observation(self):
        # Stale network activity is deliberately not an authority for this gate.
        return {}

    async def _mutation(self, *args, **kwargs):
        self.mutations.append((args, kwargs))
        raise AssertionError("terminal observation must not mutate the browser")

    send = _mutation
    retry_generation = _mutation
    edit_and_resend = _mutation
    reload = _mutation
    stop = _mutation
    close = _mutation
    assign_role = _mutation
    new_chat = _mutation


class NoActions:
    async def forbidden(self, *args, **kwargs):
        raise AssertionError("terminal observation must not acquire or mutate a page")

    acquire = forbidden
    restart = forbidden
    fresh_chat = forbidden
    new_chat = forbidden
    close_team = forbidden
    stop_if_active = forbidden


@dataclass
class Case:
    root: Path
    store: Any
    state: dict
    worker: Any
    path: Path
    hop: dict
    receipt: SendReceipt
    controller: CountingController

    def snapshot(self, messages=(), **changes):
        return replace(
            ChatGPTSnapshot(
                url=URL, session_id=CONVERSATION,
                page_id=self.receipt.binding.page_id,
                page_role=self.receipt.binding.role,
                page_task_id=self.state["task_id"], page_team=self.state["team"],
                state=ChatGPTState.WAITING_PROMPT, requires_login=False,
                composer_present=True, composer_editable=True, composer_text="",
                send_visible=False, send_enabled=False, stop_visible=False,
                blocking_dialogs=(), attachment_markers=(), error_texts=(),
                messages=tuple(messages),
            ),
            **changes,
        )

    def user(self):
        return MessageSnapshot("user", CURRENT_USER, "turn-user-89", self.receipt.prompt, ())

    def assistant(self, text="", *, actions=()):
        return MessageSnapshot("assistant", CURRENT_ASSISTANT, "turn-assistant-89", text, actions)

    def old(self, **changes):
        return self.snapshot((
            MessageSnapshot("user", OLD_USER, "turn-user-81", "earlier accepted work", ()),
            MessageSnapshot("assistant", OLD_ASSISTANT, "turn-assistant-81", "", ()),
        ), **changes)

    def current(self, text="", *, actions=(), **changes):
        return self.snapshot((self.user(), self.assistant(text, actions=actions)), **changes)

    def client(self, cheap, full):
        return ObservationClient(self, cheap, full)

    def run(self, client, **kwargs):
        acquired = AcquiredRole(client, self.receipt.binding.page_id, URL, False, False)
        return asyncio.run(self.controller.run(
            self.worker, self.state, self.hop, acquired, NoActions(), wait_ms=0, **kwargs
        ))

    def report_response(self, *, route="TEST"):
        handoff = self.hop["expected_report_path"]
        path = self.root / handoff
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "# Exact accepted-turn review\n\n"
            "## Evidence\n\n"
            "The isolated accepted request was reviewed against its exact report contract. "
            "This fixture has no browser side effects or unresolved external work.\n",
            encoding="utf-8",
        )
        return json.dumps({"route": route, "handoff": handoff})

    def assert_read_only(self, client):
        assert client.mutations == []
        assert self.hop["receipt"] == self.receipt.to_dict()


@pytest.fixture(autouse=True)
def isolated_events(tmp_path, monkeypatch):
    monkeypatch.setattr(observability, "_ACTION_EVENT_LOG", tmp_path / "actions.jsonl")
    monkeypatch.setattr(observability, "_LIVE_EVENT_LOG", tmp_path / "live.jsonl")
    monkeypatch.setattr(observability, "_LIVE_EVENT_ENABLED", False)


@pytest.fixture
def case(tmp_path):
    _, store, state, worker = setup_task(
        tmp_path, task_id="terminal-observation", conversation_mode="persistent"
    )
    hop = _active_hop(state)
    # Existing test transport only. All task preparation and durable acceptance
    # below use production owners, just like _prepare_sent_waiting_task.
    asyncio.run(worker._pre_send(state, hop, FakeActions()))
    assert hop["report_result"]["key"]
    assert hop["expected_report_path"]
    role = hop["physical_role"]
    baseline = MessageBaseline(
        frozenset({OLD_USER, OLD_ASSISTANT}),
        frozenset({"turn-user-81", "turn-assistant-81"}),
        frozenset({"turn-assistant-81"}),
        frozenset({OLD_USER}),
    )
    receipt = SendReceipt(
        prompt=hop["prompt"], prompt_sha256=prompt_digest(hop["prompt"]),
        binding=PageBinding("page-" + role, role), baseline=baseline,
        attempts=1, accepted_via="user_message_identity", session_id_before=None,
        user_message_id=CURRENT_USER, user_turn_id="turn-user-89",
        conversation_id=CONVERSATION,
    )
    ledger = RequestLedger(hop["ledger_path"])
    record = ledger.begin(
        role=role, prompt=hop["prompt"], request_id=hop["request_id"],
        render_request_marker=False,
    )
    ledger.update(record.request_id, status=RequestStatus.SENDING, attempts=1,
                  binding=receipt.binding, baseline=baseline)
    ledger.update(record.request_id, status=RequestStatus.SENT, accepted_at=1.0,
                  receipt=receipt.to_dict())
    now = datetime.now(timezone.utc)
    hop["receipt"] = receipt.to_dict()
    hop["state"] = "waiting"
    hop["conversation_url"] = URL
    hop.setdefault("timestamps", {})["sent_at"] = (now - timedelta(seconds=610)).isoformat()
    worker._start_wait_budget_from_sent(hop)
    past = (now - timedelta(seconds=610)).isoformat()
    hop["wait"].update(started_at=past, controller_progress_at=past)
    state.update(status="RUNNING", active_action="wait_response")
    state["roles"][hop["target_role"]].update(page_id=receipt.binding.page_id, page_url=URL)
    path = Path(state["manifest_path"])
    state = store.save(path, state)
    hop = _active_hop(state)
    assert worker._accepted_blank_route_request(state, hop), "real acceptance provenance is required"
    assert OLD_USER in receipt.baseline.user_message_ids
    assert CURRENT_USER not in receipt.baseline.user_message_ids
    before = Path(hop["ledger_path"]).read_bytes()
    receipt_before = copy.deepcopy(hop["receipt"])
    request_id = hop["request_id"]
    manifest_before = path.read_bytes()
    obj = Case(tmp_path, store, state, worker, path, hop, receipt, CountingController())
    yield obj
    # Tests may update in-memory observations/response, but never rewrite the
    # accepted request, replay Send, or save runtime state as a side effect.
    assert Path(hop["ledger_path"]).read_bytes() == before
    assert path.read_bytes() == manifest_before
    assert hop["receipt"] == receipt_before
    assert hop["request_id"] == request_id
    assert ledger.peek(request_id).attempts == 1
    if state.get("_expect_report_route"):
        assert len(state["hops"]) == 2
        parent, successor = state["hops"]
        assert parent["route"] == "TEST"
        assert successor["target_role"] == "TEST"
        assert successor["source_role"] == "PLAN"
        assert successor.get("receipt") is None
        assert successor["request_id"] != request_id
    elif state.get("_expect_repair"):
        assert len(state["hops"]) == 2
        parent, repair = state["hops"]
        assert repair["kind"] == "route_repair"
        assert repair["parent_hop_id"] == parent["hop_id"]
        assert repair.get("receipt") is None
        assert repair["request_id"] != request_id
    else:
        assert len(state["hops"]) == 1


def test_stale_old_turn_is_refreshed_before_empty_timeout(case):
    full = case.current(
        "Inspecting the exact test evidence and saving the review.",
        state=ChatGPTState.RESPONDING, stop_visible=True,
    )
    client = case.client(case.old(), full)
    result = case.run(client)
    assert result.action is Action.WAIT
    assert case.state["status"] == "RUNNING"
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == [full]
    assert case.hop["wait"]["bound_assistant_message_id"] == CURRENT_ASSISTANT
    assert case.hop["wait"]["result_samples"] == 1
    assert "response" not in case.hop or not case.hop["response"]
    case.assert_read_only(client)


@pytest.mark.parametrize("messages", ["older", "none"])
def test_fresh_frame_without_accepted_boundary_is_unverified(case, messages):
    full = case.old() if messages == "older" else case.snapshot()
    client = case.client(case.old(), full)
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.WAIT, "response_network_unverified"
    )
    assert case.state.get("block_code") is None
    assert case.hop["wait"]["controller_reason"] == result.reason
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == [full]
    assert not case.hop.get("response")
    case.assert_read_only(client)


def test_blank_accepted_frame_without_network_termination_does_not_inject_repair(case):
    full = case.current()
    client = case.client(case.old(), full)
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.WAIT, "response_network_unverified"
    )
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == [full]
    assert not case.hop.get("route")
    assert "result_samples" not in case.hop["wait"]
    case.assert_read_only(client)


def test_verified_closed_request_allows_distinct_report_repair_without_replay(case):
    full = case.current()
    client = case.client(case.old(), full)
    client.page_observation = lambda: {
        "listener_attached": True, "live_request_seen": True,
        "active_live_request_count": 0,
    }
    case.hop["wait"]["network_open_seen_for_hop"] = True
    case.state["_expect_repair"] = True
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.REPAIR, "idle_accepted_report_repair"
    )
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == [full]
    assert case.hop["wait"]["bound_assistant_message_id"] == CURRENT_ASSISTANT
    assert "result_samples" not in case.hop["wait"]
    case.assert_read_only(client)


def _provisional_receipt_snapshot(case, *, append_later_user=False):
    receipt = replace(case.receipt, user_message_id="DOM:user:0", user_turn_id=None)
    user = MessageSnapshot(
        "user", "3b06ee0d-017c-4ff2-ae87-addcc80b9569",
        "group:user:3b06ee0d-017c-4ff2-ae87-addcc80b9569", receipt.prompt, (),
    )
    assistant = MessageSnapshot(
        "assistant", "2785d065-47fb-4a22-afad-57ca62bca8c1",
        "group:assistant:3b06ee0d-017c-4ff2-ae87-addcc80b9569", "", ("copy", "retry-menu"),
    )
    messages = [user, assistant]
    if append_later_user:
        messages.append(MessageSnapshot("user", "later-user", "group:user:later-user", "manual follow-up", ()))
    state = copy.deepcopy(case.state)
    hop = _active_hop(state)
    hop["receipt"] = receipt.to_dict()
    return receipt, state, hop, case.snapshot(tuple(messages))


def test_idle_report_repair_requires_real_request_termination_without_copy(case, monkeypatch):
    receipt, state, hop, initial = _provisional_receipt_snapshot(case)
    blank = replace(initial.messages[-1], actions=())
    snapshot = replace(initial, messages=(initial.messages[0], blank))
    monkeypatch.setattr(case.worker, "_accepted_blank_route_request", lambda *_: True)
    client = case.client(snapshot, snapshot)
    acquired = AcquiredRole(client, receipt.binding.page_id, URL, False, False)

    # No Stop does not imply backend completion.
    assert case.worker._check_idle_report_repair(
        state, hop, acquired, snapshot, block_on_failure=False,
    ) is False
    assert state.get("block_code") is None
    assert not hop.get("route")

    hop["wait"]["network_open_seen_for_hop"] = True
    client.page_observation = lambda: {
        "listener_attached": True,
        "active_live_request_count": 1,
        "live_request_seen": True,
    }
    assert case.worker._check_idle_report_repair(
        state, hop, acquired, snapshot, block_on_failure=False,
    ) is False

    client.page_observation = lambda: {
        "listener_attached": True,
        "active_live_request_count": 0,
        "live_request_seen": True,
    }
    assert case.worker._check_idle_report_repair(
        state, hop, acquired, snapshot, block_on_failure=False,
    ) is True
    case.assert_read_only(client)


def test_idle_report_repair_accepts_provisional_user_id_after_chatgpt_saves_message(case, monkeypatch):
    receipt, state, hop, snapshot = _provisional_receipt_snapshot(case)
    monkeypatch.setattr(case.worker, "_accepted_blank_route_request", lambda state, hop: True)
    client = case.client(snapshot, snapshot)
    acquired = AcquiredRole(client, receipt.binding.page_id, URL, False, False)
    assert case.worker._check_idle_report_repair(
        state, hop, acquired, snapshot, block_on_failure=False,
    ) is True
    assert case.hop["receipt"] == case.receipt.to_dict()
    case.assert_read_only(client)


def test_idle_report_repair_rejects_newer_user_after_accepted_turn(case, monkeypatch):
    receipt, state, hop, snapshot = _provisional_receipt_snapshot(case, append_later_user=True)
    monkeypatch.setattr(case.worker, "_accepted_blank_route_request", lambda state, hop: True)
    client = case.client(snapshot, snapshot)
    acquired = AcquiredRole(client, receipt.binding.page_id, URL, False, False)
    assert case.worker._check_idle_report_repair(
        state, hop, acquired, snapshot, block_on_failure=False,
    ) is False
    assert case.hop["receipt"] == case.receipt.to_dict()
    case.assert_read_only(client)


def test_report_footer_not_dom_decides_final_route(case):
    text = case.report_response()
    full = case.current(text, actions=("copy",))
    client = case.client(case.old(), full)
    first = case.run(client)
    assert (first.action, first.reason) == (
        Action.WAIT, "response_network_unverified"
    )
    assert len(case.controller.observed) == 1
    assert not case.hop.get("response")
    assert case.hop.get("route") is None

    # The answer on the tab is unchanged. Only the exact report footer
    # changes, and only that verified file is permitted to advance the route.
    report = case.root / case.hop["expected_report_path"]
    footer = json.dumps({"route": "TEST", "summary": "Đã xác minh báo cáo."}, ensure_ascii=False)
    with report.open("a", encoding="utf-8") as stream:
        stream.write(
            f"\nCDPA-RESULT {case.hop['report_result']['key']}: {footer}\n"
        )
    client.cheap = full
    # The normal report checker is deliberately rate-limited.
    case.hop["report_result"]["checked_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=2)
    ).isoformat()
    case.state["_expect_report_route"] = True
    second = case.run(client)
    assert (second.action, second.reason) == (Action.ACCEPT, "verified_report_result")
    assert case.hop["route"] == "TEST"
    assert case.hop["route_summary"] == "Đã xác minh báo cáo."
    assert case.hop["report_path"] == case.hop["expected_report_path"]
    assert not case.hop.get("response")
    assert len(case.controller.observed) == 2
    case.assert_read_only(client)


def test_post_bind_virtualized_user_keeps_proven_assistant_authority(case):
    full = case.snapshot((case.assistant(),))
    case.hop["wait"].update(
        bound_assistant_message_id=CURRENT_ASSISTANT,
        bound_assistant_turn_id="turn-assistant-89",
    )
    client = case.client(case.old(), full)
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.WAIT, "response_network_unverified"
    )
    assert client.calls == [(False, 0), (True, 0)]
    assert case.hop["wait"]["bound_assistant_message_id"] == CURRENT_ASSISTANT
    case.assert_read_only(client)


def test_post_baseline_operator_steering_remains_valid(case):
    text = case.report_response()
    full = case.snapshot((
        MessageSnapshot("user", "operator-after-89", "operator-turn", "Continue the same review.", ()),
        MessageSnapshot("assistant", "assistant-steered", "assistant-steered-turn", text, ("copy",)),
    ))
    # This is genuinely after the accepted baseline, unlike the h81 negative.
    assert full.messages[0].message_id not in case.receipt.baseline.user_message_ids
    client = case.client(case.old(), full)
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.WAIT, "response_network_unverified"
    )
    # Post-baseline steering is still tracked for identity and safety,
    # but cannot become route authority without a verified report.
    assert case.hop["wait"]["bound_assistant_message_id"] == "assistant-steered"
    assert not case.hop.get("route")
    assert not case.hop.get("response")
    assert client.calls == [(False, 0), (True, 0)]
    case.assert_read_only(client)


@pytest.mark.parametrize("field,value", [
    ("page_id", "foreign-page"),
    ("page_role", "foreign-role"),
    ("page_task_id", "foreign-task"),
    ("page_team", "foreign-team"),
    ("session_id", "foreign-conversation"),
])
def test_wrong_owner_full_read_never_falls_back_to_cheap(case, field, value):
    client = case.client(case.old(), replace(case.current(), **{field: value}))
    with pytest.raises(PageOwnershipError, match="changed identity"):
        case.run(client)
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == []
    assert not case.hop.get("response")
    case.assert_read_only(client)


@pytest.mark.parametrize("changes,reason", [
    ({"requires_login": True}, "authentication_required"),
    ({"error_texts": ("cloudflare_challenge",)}, "provider_challenge"),
])
def test_fresh_authentication_or_challenge_cannot_be_called_empty(case, changes, reason):
    full = case.current(**changes)
    client = case.client(case.old(), full)
    result = case.run(client)
    assert result.action is Action.BLOCK and result.reason == reason
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == [full]
    case.assert_read_only(client)


@pytest.mark.parametrize("failure,reason", [
    (AuthenticationRequiredError("sign-in required"), "authentication_required"),
    (TimeoutError("bounded full observation"), "page_lifecycle_recovery"),
])
def test_full_read_failure_is_fail_closed_without_second_decision(case, failure, reason):
    client = case.client(case.old(), failure)
    result = case.run(client)
    assert result.reason == reason
    assert result.action in {Action.WAIT, Action.BLOCK}
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == []
    assert not case.hop.get("response")
    case.assert_read_only(client)


def test_full_read_cancellation_propagates_without_fallback(case):
    client = case.client(case.old(), asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        case.run(client)
    assert client.calls == [(False, 0), (True, 0)]
    assert case.controller.observed == []
    case.assert_read_only(client)


@pytest.mark.parametrize("scope", [
    "predeadline", "active_stop", "active_projection", "pre_send", "history",
    "route_repair", "report_repair", "temporary", "inline",
])
def test_no_extra_full_read_outside_normal_persistent_file_wait(case, scope):
    kwargs = {}
    cheap = case.current()
    if scope == "predeadline":
        case.hop["wait"]["controller_progress_at"] = datetime.now(timezone.utc).isoformat()
    elif scope == "active_stop":
        cheap = case.current(state=ChatGPTState.RESPONDING, stop_visible=True)
    elif scope == "active_projection":
        cheap = case.current(response_projection_active=True)
    elif scope in {"pre_send", "history"}:
        kwargs["phase"] = scope
    elif scope in {"route_repair", "report_repair"}:
        case.hop["kind"] = scope
    elif scope == "temporary":
        case.state["conversation_mode"] = "temporary"
    elif scope == "solo":
        case.state["workflow_mode"] = "solo"
    elif scope == "inline":
        case.state["report_mode"] = "inline"
        case.hop.pop("report_result")
    client = case.client(cheap, AssertionError("out-of-scope full read"))
    result = case.run(client, **kwargs)
    assert result.action not in {Action.ACCEPT, Action.RETRY, Action.REFRESH, Action.REPAIR}
    assert client.calls == [(False, 0)]
    assert case.controller.observed == [cheap]
    case.assert_read_only(client)


def test_solo_file_inactive_turn_uses_owned_full_read_before_repair(case):
    case.state["workflow_mode"] = "solo"
    case.state["_expect_repair"] = True
    full = case.current()
    client = case.client(case.old(), full)
    client.page_observation = lambda: {
        "listener_attached": True, "live_request_seen": True,
        "active_live_request_count": 0,
    }
    case.hop["wait"]["network_open_seen_for_hop"] = True
    result = case.run(client)
    assert (result.action, result.reason) == (
        Action.REPAIR, "inactive_terminal_repair"
    )
    assert client.calls == [(False, 0), (True, 0)]
    assert case.hop["receipt"] == case.receipt.to_dict()
    case.assert_read_only(client)


def test_existing_resume_full_read_is_not_duplicated_or_replayed(case):
    # Resume's existing strict idle-repair guard remains authoritative.
    full = case.current(state=ChatGPTState.RESPONDING, stop_visible=True)
    client = case.client(case.old(), full)
    result = case.run(client, recover_missing_terminal=True)
    assert result.action is Action.BLOCK
    assert result.reason == "accepted_report_generation_active"
    assert client.calls == [(True, 0)]
    assert case.controller.observed == [full]
    assert not case.hop.get("response")
    case.assert_read_only(client)


def test_active_older_turn_never_becomes_accepted_output(case):
    cheap = case.old(state=ChatGPTState.RESPONDING, stop_visible=True)
    client = case.client(cheap, AssertionError("active frame does not need this deadline probe"))
    result = case.run(client)
    # Preserve existing active-turn policy; this change only prevents false
    # terminal admission and does not invent an active-other-turn recovery.
    assert result.action is Action.WAIT
    assert client.calls == [(False, 0)]
    assert not case.hop.get("response")
    assert "result_seen_key" not in case.hop["wait"]
    assert "bound_assistant_message_id" not in case.hop["wait"]
    case.assert_read_only(client)
