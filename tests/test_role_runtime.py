"""Deterministic contract matrix for the single operational controller."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from playwright_auto.chatgpt import MessageSnapshot
from playwright_auto.role_runtime import Action, Decision, Policy, RoleController
from playwright_auto.role_runtime.allow import activity
from test_operational_contract import snapshot, receipt

NOW = datetime(2026, 9, 8, 8, tzinfo=timezone.utc)


def step(current, wait, seconds=0, **kwargs):
    return RoleController().decide(current, wait, receipt=receipt(), now=NOW + timedelta(seconds=seconds), **kwargs)


def current_result(text="result", **kwargs):
    return snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot(
            "assistant", "answer", "answer-turn", text, ("copy-turn-action-button",)
        ),
    ), **kwargs)


@pytest.mark.parametrize("actionable", [False, True])
def test_allow_requires_an_actionable_dom_surface(actionable):
    current = snapshot(mcp_permission_node_count=1,
                       mcp_permission_allow_count=int(actionable),
                       mcp_permission_surface_key="test-surface")
    wait = {}
    result = step(current, wait)
    if not actionable:
        assert (result.action, result.reason) == (Action.BLOCK, "permission_surface_unactionable")
        return
    assert (result.action, result.reason) == (Action.WAIT, "mcp_allow_observing")
    assert step(current, wait, 2).reason == "mcp_allow_observing"
    ready = step(current, wait, 3)
    assert (ready.action, ready.reason) == (Action.ALLOW, "mcp_allow_ready")


def test_temporary_save_offer_does_not_block_consuming_completed_response():
    current = current_result(blocking_dialogs=("Want to keep this chat? You can now save it to your history.",),
                             url="https://chatgpt.com/?temporary-chat=true")
    wait = {}
    assert step(current, wait).action is Action.WAIT
    assert step(current, wait, 5).action is Action.ACCEPT
    # This exception authorizes reading a result, never sending through a dialog or saving a chat.
    assert step(current, {}, phase="pre_send").reason == "blocking_dialog_wait"
    other = current_result(blocking_dialogs=("Want to keep this chat? You can now save it to your history.", "Delete chat?"),
                           url="https://chatgpt.com/?temporary-chat=true")
    other_wait = {}
    assert step(other, other_wait).reason == "result_stability"
    assert step(other, other_wait, 5).action is Action.ACCEPT


@pytest.mark.parametrize("body", [
    '{"route":"DONE","summary":"Đã xong"}',
    '{"route":"PAUSE"}',
    "Tôi đã làm xong. Chi tiết nằm trong báo cáo.",
])
def test_file_report_mode_never_routes_from_assistant_dom(body):
    current = current_result(body)
    wait = {}
    first = step(current, wait, 0, expects_report_result=True)
    later = step(current, wait, 6, expects_report_result=True)
    assert first.action is Action.WAIT
    assert later.action is Action.WAIT
    assert wait.get("controller_reason") not in {"valid_bound_result", "malformed_result"}
    assert "response_binding_error" not in wait


def test_valid_result_wins_over_permission_evidence_after_five_second_stability():
    current = current_result(mcp_permission_node_count=1, mcp_permission_allow_count=1,
                             mcp_permission_surface_key="test-surface")
    wait = {}
    assert step(current, wait).reason == "mcp_allow_observing"
    assert step(current, wait, 3).action is Action.ALLOW
    result = step(current, wait, 5)
    assert result.action is Action.ACCEPT
    assert result.reason == "valid_bound_result"
    assert result.response.text == "result"


def test_allow_disappearance_during_3s_grace_returns_to_normal_wait():
    current = snapshot(
        mcp_permission_node_count=1,
        mcp_permission_allow_count=1,
        mcp_permission_surface_key="mv3-auto-clicked-surface",
    )
    wait = {}
    assert step(current, wait).reason == "mcp_allow_observing"
    assert step(current, wait, 2).reason == "mcp_allow_observing"
    assert "mcp_allow_clicked_target" not in wait
    assert "mcp_allow_pending_at" not in wait
    # External MV3 script clicks Allow before CDPA's 3s grace expires.
    result = step(snapshot(), wait, 2.5)
    assert (result.action, result.reason) == (Action.WAIT, "wait_response")
    assert "mcp_allow_seen_at" not in wait
    assert "mcp_allow_seen_target" not in wait


def test_failed_allow_when_live_dom_button_just_vanished_clears_without_pending():
    current = snapshot(
        mcp_permission_node_count=1,
        mcp_permission_allow_count=1,
        mcp_permission_surface_key="race-surface",
    )
    wait = {"mcp_allow_seen_at": NOW.isoformat(), "mcp_allow_seen_target": "race-surface"}

    class Client:
        cleared = False

        async def auto_allow_mcp_permission(self, *, passive_action=None, **_identity):
            return None

        async def read_wait_probe(self):
            return snapshot(mcp_permission_node_count=0, mcp_permission_allow_count=0)

        def clear_permission_action(self):
            self.cleared = True

    client = Client()
    result = asyncio.run(RoleController().browser_action(
        client, current, wait, None, Decision(Action.ALLOW, "mcp_allow_ready")
    ))
    assert (result.action, result.reason) == (Action.WAIT, "mcp_allow_stale_cleared")
    assert client.cleared is True
    assert "mcp_allow_pending_at" not in wait
    assert "mcp_allow_seen_at" not in wait


def test_allow_disappearance_returns_to_normal_wait_without_refresh():
    current = snapshot()
    wait = {"mcp_allow_clicked_at": NOW.isoformat(), "mcp_allow_clicked_target": "target"}
    result = step(current, wait, 5)
    assert result.action is Action.WAIT
    assert result.reason == "wait_response"
    assert "mcp_allow_clicked_target" not in wait


def test_stop_after_allow_does_not_trigger_early_refresh():
    current = snapshot(stop_visible=True)
    wait = {"mcp_allow_clicked_at": NOW.isoformat(), "mcp_allow_clicked_target": "target"}
    result = step(current, wait, 6)
    assert result.action is Action.WAIT
    assert result.reason == "wait_response"


def test_pending_mcp_allow_does_not_trigger_generic_timeout_block():
    current = snapshot(mcp_permission_node_count=1, mcp_permission_allow_count=1,
                       mcp_permission_surface_key="test-surface")
    wait = {
        "controller_state": "ALLOW",
        "controller_progress_at": NOW.isoformat(),
        "mcp_allow_clicked_target": "test-surface",
    }
    assert step(current, wait, 599).action is Action.WAIT
    assert step(current, wait, 600).action is Action.WAIT


def test_failed_allow_with_no_dom_permission_clears_stale_network_evidence():
    current = snapshot(mcp_permission_node_count=0, mcp_permission_allow_count=0)
    wait = {"mcp_allow_seen_at": NOW.isoformat(), "mcp_allow_seen_target": "target"}

    class Client:
        cleared = False

        async def auto_allow_mcp_permission(self, *, passive_action=None, **_identity):
            return None

        def clear_permission_action(self):
            self.cleared = True

    client = Client()
    result = asyncio.run(RoleController().browser_action(
        client,
        current,
        wait,
        {"type": "allow", "target_message_id": "target", "remember_answer": True},
        Decision(Action.ALLOW, "mcp_allow_ready"),
    ))
    assert result.action is Action.WAIT
    assert result.reason == "mcp_allow_stale_cleared"
    assert client.cleared is True
    assert "mcp_allow_seen_at" not in wait
    assert "mcp_allow_retry_at" not in wait


def test_failed_allow_with_real_dom_permission_waits_until_normal_timeout():
    current = snapshot(mcp_permission_node_count=1, mcp_permission_allow_count=1,
                       mcp_permission_surface_key="target")
    wait = {}
    permission = {"type": "allow", "target_message_id": "untrusted-listen-id", "remember_answer": True}

    class Client:
        async def auto_allow_mcp_permission(self, *, passive_action=None, **_identity):
            return None

    result = asyncio.run(RoleController().browser_action(
        Client(), current, wait, permission, Decision(Action.ALLOW, "mcp_allow_ready")
    ))
    assert result.action is Action.WAIT
    assert result.reason == "mcp_allow_handler_pending"
    assert "mcp_allow_clicked_target" not in wait
    assert "mcp_allow_clicked_at" not in wait
    pending = datetime.fromisoformat(wait["mcp_allow_pending_at"])
    assert wait["mcp_allow_pending_target"] == "target"
    clicked = pending
    wait["controller_progress_at"] = clicked.isoformat()

    decision = RoleController().decide(
        current,
        wait,
        receipt=receipt(),
        permission=permission,
        now=clicked + timedelta(seconds=599),
    )
    assert decision.action is Action.WAIT
    decision = RoleController().decide(
        current,
        wait,
        receipt=receipt(),
        permission=permission,
        now=clicked + timedelta(seconds=600),
    )
    assert (decision.action, decision.reason) == (Action.BLOCK, "mcp_allow_unresolved")


def test_operator_continuation_without_rendered_receipt_user_is_valid_steering():
    current = snapshot(messages=(
        MessageSnapshot("user", "operator-user", "operator-turn", "continue", ()),
        MessageSnapshot(
            "assistant", "operator-answer", "operator-answer-turn", "result",
            ("copy-turn-action-button",),
        ),
    ))
    wait = {}
    assert step(current, wait).action is Action.WAIT
    assert wait["bound_assistant_message_id"] == "operator-answer"
    result = step(current, wait, 5)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "operator-answer"


def test_valid_result_waits_while_stop_is_visible_then_finishes():
    current = current_result(stop_visible=True)
    wait = {}
    step(current, wait)
    assert step(current, wait, 5).action is Action.WAIT
    assert step(current_result(), wait, 5).action is Action.ACCEPT


def invalid(_candidate):
    raise ValueError("route JSON missing")


def test_stable_malformed_result_repairs_with_exact_validation_error_without_reload():
    current = current_result("not JSON")
    wait = {}
    assert step(current, wait, validate=invalid).action is Action.WAIT
    decision = step(current, wait, 5, validate=invalid)
    assert decision.action is Action.REPAIR
    assert decision.reason == "malformed_result"
    assert decision.response is not None
    assert decision.response.text == "not JSON"
    assert decision.validation_error == "route JSON missing"
    assert "timeout_refreshed" not in wait


def test_stale_listen_stream_status_cannot_hide_stable_dom_malformed_result():
    current = current_result("not JSON")
    wait = {}
    assert step(current, wait, validate=invalid, network_status="IS_STREAMING").action is Action.WAIT
    decision = step(current, wait, 5, validate=invalid, network_status="IS_STREAMING")
    assert decision.action is Action.REPAIR
    assert decision.validation_error == "route JSON missing"


def test_explicit_cloudflare_challenge_blocks_without_retry_or_reload():
    decision = step(snapshot(error_texts=("cloudflare_challenge Retry",)), {})

    assert (decision.action, decision.reason) == (Action.BLOCK, "provider_challenge")


def test_empty_bound_assistant_placeholder_without_network_evidence_waits_safely():
    """A blank assistant shell is not proof that backend work stopped."""
    current = current_result("")
    wait = {}
    initial = step(current, wait)
    assert initial.action is Action.WAIT
    decision = step(current, wait, 605)
    assert (decision.action, decision.reason) == (Action.WAIT, "response_network_unverified")
    assert "timeout_refreshed" not in wait


def test_completed_blank_temporary_turn_enters_recovery_after_stability():
    current = snapshot(url="https://chatgpt.com/c/owned?temporary-chat=true", messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "", ("copy", "retry-menu")),
    ))
    wait = {}
    assert step(current, wait).reason == "empty_terminal_observing"
    assert step(current, wait, 4).action is Action.WAIT
    decision = step(current, wait, 5)
    assert (decision.action, decision.reason) == (Action.BLOCK, "empty_terminal_response")


def test_no_terminal_result_ui_error_is_not_format_repair():
    current = snapshot(error_texts=("Something went wrong",))
    wait = {}
    assert step(current, wait).action is Action.WAIT
    assert step(current, wait, 5).action is Action.WAIT
    decision = step(current, wait, 605)
    assert (decision.action, decision.reason) == (Action.WAIT, "response_network_unverified")
    assert "timeout_refreshed" not in wait


def test_incomplete_stream_is_not_repaired_until_stop_clears():
    current = current_result("{", stop_visible=True)
    wait = {}
    step(current, wait, validate=invalid)
    assert step(current, wait, 5, validate=invalid).action is Action.WAIT
    assert step(current_result("{"), wait, 5, validate=invalid).action is Action.REPAIR


def test_retry_ui_invokes_provider_retry_after_five_stable_seconds_and_does_not_block_presend():
    current = snapshot(retry_visible=True)
    wait = {}
    assert step(current, wait).reason == "wait_response"
    assert step(current, wait, 4.9).action is Action.WAIT
    decision = step(current, wait, 5)
    assert decision.action is Action.RETRY
    assert decision.reason == "retry_visible_stable"
    assert step(current, {}, phase="pre_send").reason == "ready"
    dirty = snapshot(composer_text="stale target draft", attachment_markers=("stale.txt",))
    assert step(dirty, {}, phase="pre_send").reason == "ready"


def test_retry_stability_resets_when_retry_disappears():
    wait = {}
    step(snapshot(retry_visible=True), wait)
    step(snapshot(), wait, 3)
    assert "retry_seen_at" not in wait
    assert step(snapshot(retry_visible=True), wait, 4).action is Action.WAIT
    assert step(snapshot(retry_visible=True), wait, 9).action is Action.RETRY


def test_post_send_composer_does_not_block_retry_or_result_observation():
    draft_wait = {}
    step(snapshot(retry_visible=True, composer_text="my draft"), draft_wait)
    decision = step(snapshot(retry_visible=True, composer_text="my draft"), draft_wait, 5)
    assert decision.action is Action.RETRY
    assert decision.reason == "retry_visible_stable"
    current = current_result(composer_text="my draft")
    wait = {}
    step(current, wait)
    assert step(current, wait, 5).action is Action.ACCEPT


def test_session_expiry_is_not_retry_recovery():
    result = step(snapshot(retry_visible=True, requires_login=True), {})
    assert result.action is Action.BLOCK
    assert result.reason == "authentication_required"


def test_unknown_dialog_waits_but_permission_dialog_uses_allow_handler():
    assert step(snapshot(blocking_dialogs=("Unexpected dialog",)), {}).reason == "blocking_dialog_wait"
    current = snapshot(blocking_dialogs=("MCP permission",), mcp_permission_node_count=1,
                       mcp_permission_allow_count=1, mcp_permission_surface_key="test-surface")
    wait = {}
    assert step(current, wait).reason == "mcp_allow_observing"
    assert step(current, wait, 3).reason == "mcp_allow_ready"


@pytest.mark.parametrize("stop", [False, True])
def test_timeout_checks_fresh_dom_and_never_auto_reload(stop):
    current = snapshot(stop_visible=stop)
    wait = {}
    step(current, wait)
    assert step(current, wait, 599).action is Action.WAIT
    decision = step(current, wait, 600)
    assert (decision.action, decision.reason) == (
        (Action.WAIT, "response_still_active") if stop
        else (Action.WAIT, "response_network_unverified")
    )


def test_post_send_composer_is_never_cleared_during_terminal_timeout():
    current = snapshot(composer_text="keep this", attachment_markers=("file.txt",))
    wait = {}
    step(current, wait)
    decision = step(current, wait, 605)
    assert (decision.action, decision.reason) == (Action.WAIT, "inactive_repair_composer_guard")
    assert wait["manual_draft_present"] is True
    assert "timeout_refreshed" not in wait


def test_stop_visibility_does_not_rearm_inactivity_clock():
    wait = {}
    assert step(snapshot(), wait).action is Action.WAIT
    anchor = wait["controller_progress_at"]
    assert step(snapshot(), wait, 590).action is Action.WAIT
    assert step(snapshot(stop_visible=True), wait, 600).reason == "response_still_active"
    assert wait["controller_progress_at"] == anchor
    assert step(snapshot(), wait, 610).reason == "response_network_unverified"
    assert step(snapshot(), wait, 1200).reason == "response_network_unverified"


def test_timeout_stale_listener_status_cannot_prolong_waiting():
    wait = {
        "controller_progress_at": (NOW - timedelta(seconds=605)).isoformat(),
        "timeout_refreshed": True,
        "timeout_status_checked": True,
        "timeout_status": "IS_STREAMING",
    }
    result = step(snapshot(), wait)
    assert (result.action, result.reason) == (Action.WAIT, "response_network_unverified")


def test_fresh_network_frames_rearm_wait_but_stale_stream_label_does_not():
    from playwright_auto.role_runtime.signals import RoleSignals

    def network(count):
        return RoleSignals.from_sources(snapshot(), {
            "status": "IS_STREAMING", "listener_attached": True,
            "streaming_supported": True, "diagnostics": {"observations": count},
        })

    wait = {}
    controller = RoleController()
    assert controller.decide(snapshot(), wait, receipt=receipt(), now=NOW, signals=network(1)).action is Action.WAIT
    assert controller.decide(snapshot(), wait, receipt=receipt(), now=NOW + timedelta(seconds=599), signals=network(1)).action is Action.WAIT
    assert controller.decide(snapshot(), wait, receipt=receipt(), now=NOW + timedelta(seconds=600), signals=network(2)).action is Action.WAIT
    expired = controller.decide(snapshot(), wait, receipt=receipt(), now=NOW + timedelta(seconds=1201), signals=network(2))
    assert (expired.action, expired.reason) == (Action.WAIT, "response_network_unverified")


def test_backend_computes_over_twenty_minutes_without_tokens_and_must_not_refresh():
    from playwright_auto.role_runtime.signals import RoleSignals
    from playwright_auto.chatgpt import ChatGPTState

    current = snapshot(
        state=ChatGPTState.RESPONDING,
        stop_visible=True,
        response_activity_text="",
        response_activity_length=0,
    )
    signals = RoleSignals.from_sources(current, {
        "status": "IS_STREAMING",
        "listener_attached": True,
        "streaming_supported": True,
        "active_live_request_count": 1,
        "live_request_seen": True,
        "diagnostics": {"observations": 0},
    })
    wait = {}
    controller = RoleController()
    assert controller.decide(current, wait, receipt=receipt(), signals=signals, now=NOW).action is Action.WAIT
    anchor = wait["controller_progress_at"]
    for minutes in (11, 21, 90):
        result = controller.decide(current, wait, receipt=receipt(), signals=signals,
                                   now=NOW + timedelta(minutes=minutes))
        assert (result.action, result.reason) == (Action.WAIT, "response_still_active")
        assert wait["controller_progress_at"] == anchor
        assert wait.get("refresh_count", 0) == 0


def test_backend_network_open_without_stop_still_prevents_timeout_repair():
    from playwright_auto.role_runtime.signals import RoleSignals

    current = snapshot(stop_visible=False)
    signals = RoleSignals.from_sources(current, {
        "status": "IS_STREAMING",
        "listener_attached": True,
        "active_live_request_count": 1,
        "live_request_seen": True,
        "diagnostics": {"observations": 0},
    })
    wait = {}
    controller = RoleController()
    controller.decide(current, wait, receipt=receipt(), signals=signals, now=NOW)
    result = controller.decide(current, wait, receipt=receipt(), signals=signals,
                               now=NOW + timedelta(minutes=30))
    assert (result.action, result.reason) == (Action.WAIT, "response_still_active")


def test_verified_network_lifecycle_without_stop_enters_repair_after_ten_minutes():
    from playwright_auto.role_runtime.signals import RoleSignals

    current = snapshot(stop_visible=False)
    base = {
        "status": "IS_STREAMING",
        "listener_attached": True,
        "live_request_seen": True,
        "diagnostics": {"observations": 0},
    }
    open_request = RoleSignals.from_sources(current, {
        **base, "active_live_request_count": 1,
    })
    closed_request = RoleSignals.from_sources(current, {
        **base, "status": None, "active_live_request_count": 0,
    })
    wait = {}
    controller = RoleController()
    assert controller.decide(current, wait, receipt=receipt(), signals=open_request,
                             now=NOW).action is Action.WAIT
    result = controller.decide(current, wait, receipt=receipt(), signals=closed_request,
                               now=NOW + timedelta(seconds=605))
    assert (result.action, result.reason) == (Action.REPAIR, "inactive_terminal_repair")


def test_no_dom_stop_and_unknown_network_does_not_authorize_repair():
    current = snapshot(stop_visible=False)
    wait = {}
    controller = RoleController()
    controller.decide(current, wait, receipt=receipt(), now=NOW)
    result = controller.decide(current, wait, receipt=receipt(), now=NOW + timedelta(minutes=11))
    assert (result.action, result.reason) == (Action.WAIT, "response_network_unverified")


def test_stale_responding_label_without_stop_or_stream_cannot_reset_ten_minute_clock():
    from playwright_auto.chatgpt import ChatGPTState

    # Live G6 failure: DOM says RESPONDING but Stop is absent, and network
    # observations have not advanced since the accepted Send.
    current = snapshot(state=ChatGPTState.RESPONDING, stop_visible=False)
    wait = {}
    assert step(current, wait, 0).action is Action.WAIT
    expired = step(current, wait, 605)
    assert (expired.action, expired.reason) == (Action.WAIT, "response_network_unverified")
    assert wait["controller_progress_at"] == NOW.isoformat()


def test_new_assistant_dom_progress_without_stop_rearms_inactivity_clock():
    from playwright_auto.chatgpt import ChatGPTState

    wait = {}
    initial = snapshot(
        state=ChatGPTState.RESPONDING, stop_visible=False,
        response_activity_length=1, response_activity_text="a",
    )
    changed = snapshot(
        state=ChatGPTState.RESPONDING, stop_visible=False,
        response_activity_length=1, response_activity_text="b",
    )
    assert step(initial, wait, 0).action is Action.WAIT
    assert step(changed, wait, 599).action is Action.WAIT
    assert step(changed, wait, 600).action is Action.WAIT
    assert (step(changed, wait, 1200).action, step(changed, wait, 1200).reason) == (
        Action.WAIT, "response_network_unverified"
    )


def test_clock_starts_when_last_real_stop_signal_disappears():
    from playwright_auto.chatgpt import ChatGPTState

    wait = {}
    active = snapshot(state=ChatGPTState.RESPONDING, stop_visible=True)
    idle = snapshot(state=ChatGPTState.RESPONDING, stop_visible=False)
    assert step(active, wait, 0).action is Action.WAIT
    assert step(active, wait, 590).action is Action.WAIT
    assert step(idle, wait, 605).action is Action.WAIT
    assert (step(idle, wait, 1191).action, step(idle, wait, 1191).reason) == (
        Action.WAIT, "response_network_unverified"
    )


def test_timeout_fresh_stop_wins_over_old_listener_failure():
    wait = {
        "controller_progress_at": (NOW - timedelta(seconds=605)).isoformat(),
        "timeout_status": "FAILURE",
    }
    anchor = wait["controller_progress_at"]
    assert step(snapshot(stop_visible=True), wait).reason == "response_still_active"
    assert wait["controller_progress_at"] == anchor


def test_later_human_turn_reanchors_already_bound_assistant():
    current = current_result()
    wait = {}
    assert step(current, wait).action is Action.WAIT
    assert wait["bound_assistant_message_id"] == "answer"
    interleaved = snapshot(messages=(
        *current.messages,
        MessageSnapshot("user", "another", "another", "change", ()),
        MessageSnapshot(
            "assistant", "human-answer", "human-answer-turn", "other result",
            ("copy-turn-action-button",),
        ),
    ))
    first = step(interleaved, wait, 5)
    assert first.action is Action.WAIT
    assert wait["bound_assistant_message_id"] == "human-answer"
    assert wait["bound_assistant_turn_id"] == "human-answer-turn"
    assert wait["user_steering_rebind_count"] == 1
    result = step(interleaved, wait, 10)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "human-answer"


def test_user_injection_before_bound_assistant_is_valid_steering():
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("user", "manual-user", "manual-turn", "manual", ()),
        MessageSnapshot(
            "assistant", "manual-answer", "manual-answer-turn", "later",
            ("copy-turn-action-button",),
        ),
    ))
    wait = {}
    first = step(current, wait)
    assert first.action is Action.WAIT
    assert "response_binding_error" not in wait
    assert wait["bound_assistant_message_id"] == "manual-answer"
    result = step(current, wait, 5)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "manual-answer"


def test_multiple_user_injections_follow_latest_user_without_blocking():
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("user", "manual-user-1", "manual-turn-1", "first steer", ()),
        MessageSnapshot("user", "manual-user-2", "manual-turn-2", "second steer", ()),
        MessageSnapshot(
            "assistant", "manual-answer", "manual-answer-turn", "final after steering",
            ("copy-turn-action-button",),
        ),
    ))
    wait = {}
    assert step(current, wait).action is Action.WAIT
    assert "response_binding_error" not in wait
    assert wait["bound_assistant_message_id"] == "manual-answer"
    assert step(current, wait, 5).action is Action.ACCEPT


def test_bound_assistant_remount_same_identity_keeps_binding():
    wait = {}
    first = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "part", ()),
    ))
    assert step(first, wait).action is Action.WAIT
    assert wait["bound_assistant_message_id"] == "answer"
    remounted = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot(
            "assistant", "answer-remounted", "answer-turn", "done",
            ("copy-turn-action-button",),
        ),
    ))
    assert step(remounted, wait, 1).action is Action.WAIT
    result = step(remounted, wait, 6)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer-remounted"
    assert wait["bound_assistant_turn_id"] == "answer-turn"


def test_bound_assistant_survives_receipt_user_virtualization():
    wait = {}
    first = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "part", ()),
    ))
    assert step(first, wait).action is Action.WAIT

    virtualized = snapshot(messages=(
        MessageSnapshot(
            "assistant", "answer-remounted", "answer-turn", "done",
            ("copy-turn-action-button",),
        ),
    ))
    assert step(virtualized, wait, 1).action is Action.WAIT
    result = step(virtualized, wait, 6)

    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer-remounted"
    assert wait["bound_assistant_turn_id"] == "answer-turn"


def test_bound_assistant_rejects_incompatible_reuse_of_persisted_message_node():
    wait = {}
    first = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "part", ()),
    ))
    assert step(first, wait).action is Action.WAIT

    incompatible = snapshot(messages=(
        MessageSnapshot(
            "assistant", "answer", "different-turn", "wrong",
            ("copy-turn-action-button",),
        ),
    ))
    result = step(incompatible, wait, 1)

    assert result.action is Action.BLOCK
    assert result.reason == "incompatible_bound_assistant_identity"


def test_duplicate_bound_assistant_message_nodes_wait_for_stability_then_accept_latest():
    wait = {}
    first = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "part", ()),
    ))
    assert step(first, wait).action is Action.WAIT

    duplicated = snapshot(messages=(
        MessageSnapshot("assistant", "answer", "answer-turn", "one", ()),
        MessageSnapshot(
            "assistant", "answer", "answer-turn", "two",
            ("copy-turn-action-button",),
        ),
    ))
    result = step(duplicated, wait, 1)

    assert (result.action, result.reason) == (Action.WAIT, "result_stability")
    stable = step(duplicated, wait, 6)
    assert stable.action is Action.ACCEPT
    assert stable.response.text == "two"


def test_duplicate_bound_logical_turn_waits_for_stability_then_accepts_latest():
    wait = {}
    first = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "part", ()),
    ))
    assert step(first, wait).action is Action.WAIT

    duplicated = snapshot(messages=(
        MessageSnapshot("assistant", "answer-remount-1", "answer-turn", "one", ()),
        MessageSnapshot(
            "assistant", "answer-remount-2", "answer-turn", "two",
            ("copy-turn-action-button",),
        ),
    ))
    result = step(duplicated, wait, 1)

    assert (result.action, result.reason) == (Action.WAIT, "result_stability")
    stable = step(duplicated, wait, 6)
    assert stable.action is Action.ACCEPT
    assert stable.response.text == "two"


def test_duplicate_receipt_user_identity_blocks():
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "one", "original task", ()),
        MessageSnapshot("user", "original-user", "two", "original task", ()),
    ))
    result = step(current, {})
    assert result.action is Action.BLOCK
    assert result.reason == "duplicate_receipt_user_identity"


def test_completed_action_is_required_for_bound_terminal_result():
    wait = {}
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "done", ()),
    ))
    assert step(current, wait).action is Action.WAIT
    assert step(current, wait, 5).action is Action.WAIT
    completed = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot(
            "assistant", "answer", "answer-turn", "done",
            ("copy-turn-action-button",),
        ),
    ))
    assert step(completed, wait, 5).action is Action.ACCEPT


def test_history_after_allow_never_refreshes_old_conversation():
    current = snapshot()
    wait = {"mcp_allow_clicked_at": (datetime.now(timezone.utc) - timedelta(seconds=6)).isoformat()}

    class Client:
        async def read_wait_probe(self):
            return current

        def page_observation(self):
            return {}

        async def refresh(self):
            raise AssertionError("history automation must never refresh")

    result = asyncio.run(RoleController().maintain_history(Client(), wait))
    assert result.action is Action.WAIT
    assert result.reason == "history_observation"


def test_timeout_refresh_preserves_clock_until_post_reload_state_changes():
    class Client:
        async def refresh(self):
            return None

    wait = {"controller_progress_at": NOW.isoformat()}
    decision = Decision(Action.REFRESH, "response_timeout_recheck")
    asyncio.run(RoleController().browser_action(Client(), snapshot(), wait, None, decision))

    assert wait["controller_progress_at"] == NOW.isoformat()
    assert wait["timeout_refreshed"] is True


def test_valid_result_is_read_after_reload_settle_then_stabilized():
    current = current_result()
    wait = {"refresh_ready_at": (NOW + timedelta(seconds=20)).isoformat()}
    assert step(current, wait).reason == "reload_settle"
    assert step(current, wait, 20).reason == "result_stability"
    assert step(current, wait, 25).action is Action.ACCEPT


def test_reload_settle_window_is_twenty_seconds():
    wait = {"refresh_ready_at": (NOW + timedelta(seconds=20)).isoformat()}
    assert step(snapshot(retry_visible=True), wait, 19).reason == "reload_settle"
    assert step(snapshot(retry_visible=True), wait, 20).reason == "wait_response"


def test_empty_assistant_placeholder_does_not_hide_completed_result():
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot(
            "assistant", "answer", "answer-turn", '{"route":"REVIEW"}',
            ("copy-turn-action-button",),
        ),
        MessageSnapshot("assistant", "placeholder", "answer-turn", "", ()),
    ))
    wait = {}
    assert step(current, wait).action is Action.WAIT
    result = step(current, wait, 5)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer"


def test_correlated_listen_result_never_accepts_without_dom_completion():
    current = snapshot(messages=(
        MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
        MessageSnapshot("assistant", "answer", "answer-turn", "partial", ()),
    ))
    listen = MessageSnapshot("assistant", "answer", "answer-turn", '{"route":"REVIEW"}', ("Copy",))
    wait = {}
    assert step(current, wait, network_response=listen).action is Action.WAIT
    assert step(current, wait, 5, network_response=listen).action is Action.WAIT
    assert "listen_result_samples" not in wait


def test_choice_prompt_waits_instead_of_blocking_task():
    result = step(snapshot(choice_prompt_labels=("Continue",)), {})
    assert result.action is Action.WAIT
    assert result.reason == "choice_prompt_wait"


def test_correlated_listen_result_cannot_bypass_dialog_and_choice_gates():
    current = snapshot(
        messages=(
            MessageSnapshot("user", "original-user", "original-turn", "original task", ()),
            MessageSnapshot("assistant", "answer", "answer-turn", "partial", ()),
        ),
        blocking_dialogs=("Unexpected dialog",),
        choice_prompt_labels=("Continue",),
    )
    listen = MessageSnapshot("assistant", "answer", "answer-turn", '{"route":"REVIEW"}', ("Copy",))
    wait = {}
    assert step(current, wait, network_response=listen).reason == "result_stability"
    assert step(current, wait, 5, network_response=listen).reason == "blocking_dialog_wait"
    assert "listen_result_samples" not in wait


def test_stale_network_streaming_does_not_block_pre_send():
    result = RoleController().decide(
        snapshot(stop_visible=False),
        {},
        receipt=receipt(),
        phase="pre_send",
        network_status="IS_STREAMING",
        now=NOW,
    )
    assert result.action is Action.WAIT
    assert result.reason == "ready"


def test_uncorrelated_listen_response_cannot_replace_bound_dom_response():
    dom = current_result('{"route":"DEV"}')
    listen = MessageSnapshot(
        "assistant", "listen-answer", "listen-turn", '{"route":"REVIEW"}',
        ("copy-turn-action-button",),
    )
    wait = {}
    assert step(dom, wait, network_response=listen).reason == "result_stability"
    result = step(dom, wait, 5, network_response=listen)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer"


def test_bound_dom_response_finishes_without_listen_response():
    dom = current_result('{"route":"DEV"}')
    wait = {}
    assert step(dom, wait).reason == "result_stability"
    result = step(dom, wait, 5)
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer"


def test_stale_unrelated_listen_streaming_cannot_block_terminal_bound_dom():
    dom = current_result('{"route":"DEV"}')
    wait = {}
    assert step(dom, wait, network_status="IS_STREAMING").reason == "result_stability"
    result = step(dom, wait, 5, network_status="IS_STREAMING")
    assert result.action is Action.ACCEPT
    assert result.response.message_id == "answer"


def test_stale_response_activity_turn_id_is_audit_evidence_not_presend_gate():
    current = snapshot(response_activity_turn_id="stale-turn")
    result = RoleController().decide(
        current,
        {},
        receipt=receipt(),
        phase="pre_send",
        network_status="COMPLETE",
        now=NOW,
    )
    assert result.action is Action.WAIT
    assert result.reason == "ready"
