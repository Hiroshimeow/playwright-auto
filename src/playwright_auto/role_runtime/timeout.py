"""Bounded DOM-only fallback and interrupted-stream observation."""
from datetime import timedelta
import hashlib

from ..cdpa_response import parse_time
from .model import Action, Context, Decision


def observe(ctx: Context) -> None:
    if ctx.permission_present:
        state = "ALLOW"
    elif getattr(ctx.snapshot, "retry_visible", False):
        state = "RETRY"
    elif ctx.candidate is not None:
        state = "RESPONSE"
    else:
        state = "IDLE"
    ctx.wait["controller_state"] = state
    started = parse_time(ctx.wait.get("started_at")) or ctx.now
    ctx.wait.setdefault("controller_progress_at", started.isoformat())
    # Presence of Stop does NOT reset progress. It can remain visible for hours
    # while a backend request legitimately computes without rendering tokens.
    if ctx.signals.live_request_active:
        ctx.wait["network_open_seen_for_hop"] = True
    # A network status label can be stale. Only a newly observed stream event
    # extends the 10-minute budget when Stop/DOM activity is absent.
    count = (ctx.signals.diagnostics or {}).get("observations")
    if (
        ctx.signals.listener_attached and ctx.signals.streaming_supported
        and isinstance(count, int) and not isinstance(count, bool)
    ):
        previous_count = ctx.wait.get("network_observation_count")
        ctx.wait["network_observation_count"] = count
        if (
            isinstance(previous_count, int) and count > previous_count
            and str(ctx.signals.network_status or "").upper() == "IS_STREAMING"
        ):
            ctx.wait["network_stream_progress_at"] = ctx.now.isoformat()
            ctx.wait["controller_progress_at"] = ctx.now.isoformat()
    activity_length = int(getattr(ctx.snapshot, "response_activity_length", 0) or 0)
    if ctx.transport_active or activity_length > 0:
        # Observe changed assistant DOM text, not the stale RESPONDING label.
        # A snapshot may be full (response_activity_text) or a compact probe
        # (response_activity_tail); both represent the same bounded evidence.
        tail = str(
            getattr(ctx.snapshot, "response_activity_tail", None)
            or getattr(ctx.snapshot, "response_activity_text", "") or ""
        )[-160:]
        activity = f"{activity_length}:{tail}:{ctx.candidate_key or ''}"
        signature = hashlib.sha256(activity.encode("utf-8")).hexdigest()
        previous = ctx.wait.get("active_stall_signature")
        if previous != signature:
            ctx.wait["active_stall_signature"] = signature
            ctx.wait["active_stall_since"] = ctx.now.isoformat()
            if previous is not None and activity_length > 0:
                ctx.wait["controller_progress_at"] = ctx.now.isoformat()
    else:
        ctx.wait.pop("active_stall_signature", None)
        ctx.wait.pop("active_stall_since", None)


def handle(ctx: Context) -> Decision | None:
    if ctx.phase != "waiting":
        return None
    started = parse_time(ctx.wait.get("controller_progress_at")) or ctx.now
    if ctx.now < started + timedelta(seconds=ctx.policy.timeout_seconds):
        return None
    # Backend computation may legitimately produce no DOM tokens or CDP
    # payload bytes for longer than the timeout. A still-open live request,
    # Stop, or active response projection must *never* authorize recovery.
    if ctx.transport_active or ctx.signals.live_request_active:
        return Decision(Action.WAIT, "response_still_active")
    if ctx.draft_present or ctx.signals.composer_ambiguous or not ctx.composer_ready:
        return Decision(Action.WAIT, "inactive_repair_composer_guard")
    # This hop must have actually observed a live request while it was open,
    # then observed that it closed. A stale IS_STREAMING label or a page
    # observer installed after completion cannot prove backend quiescence.
    if not (
        ctx.signals.listener_attached
        and ctx.wait.get("network_open_seen_for_hop")
        and ctx.signals.live_request_count == 0
    ):
        return Decision(Action.WAIT, "response_network_unverified")
    # Only the already-accepted turn may receive a distinct repair prompt.
    return Decision(Action.REPAIR, "inactive_terminal_repair")


def observe_connection_interruption(ctx: Context) -> None:
    """Record UI stall evidence on the existing hop; do not infer server completion."""
    if (ctx.phase != "waiting" or not getattr(ctx.snapshot, "connection_interrupted_visible", False)
            or getattr(ctx.snapshot, "retry_visible", False)):
        ctx.wait.pop("connection_interruption", None)
        return
    snap = ctx.snapshot
    # Hash bounded assistant evidence, not raw user/tool text. A different
    # accepted turn or page resets the same observation window.
    activity = "|".join((
        str(getattr(snap, "page_id", "") or ""),
        str(getattr(snap, "last_user_turn_id", "") or ""),
        str(ctx.candidate_key or ""),
        str(getattr(snap, "response_activity_length", 0) or 0),
        str(getattr(snap, "response_activity_tail", "") or getattr(snap, "response_activity_text", "") or "")[-160:],
        str(getattr(snap, "assistant_text_length", 0) or 0),
        str(getattr(snap, "assistant_text_tail", "") or "")[-160:],
    ))
    signature = hashlib.sha256(activity.encode("utf-8")).hexdigest()
    identity = hashlib.sha256("|".join((
        str(getattr(snap, "page_id", "") or ""),
        str(getattr(snap, "url", "") or ""),
        str(getattr(snap, "last_user_turn_id", "") or ""),
    )).encode("utf-8")).hexdigest()
    record = ctx.wait.get("connection_interruption")
    if not isinstance(record, dict) or record.get("identity") != identity:
        record = {"identity": identity, "since": ctx.now.isoformat(), "progress_at": ctx.now.isoformat()}
    if record.get("progress_hash") != signature:
        record["progress_hash"] = signature
        record["progress_at"] = ctx.now.isoformat()
    ctx.wait["connection_interruption"] = record


def connection_interruption_decision(ctx: Context) -> Decision | None:
    """Flag uncertain UI after 10 stagnant minutes; never Stop or resend."""
    record = ctx.wait.get("connection_interruption")
    if ctx.phase != "waiting" or not isinstance(record, dict):
        return None
    last_progress = parse_time(record.get("progress_at")) or ctx.now
    if (ctx.now - last_progress).total_seconds() >= ctx.policy.connection_interruption_window_seconds:
        network_activity = parse_time(ctx.wait.get("network_stream_progress_at"))
        if ctx.transport_active or (
            network_activity is not None
            and (ctx.now - network_activity).total_seconds()
            < ctx.policy.connection_interruption_window_seconds
        ):
            return Decision(Action.WAIT, "connection_interrupted_active")
        if ctx.draft_present or ctx.signals.composer_ambiguous or not ctx.composer_ready:
            return Decision(Action.WAIT, "inactive_repair_composer_guard")
        if not (
            ctx.signals.listener_attached
            and ctx.wait.get("network_open_seen_for_hop")
            and ctx.signals.live_request_count == 0
        ):
            return Decision(Action.WAIT, "connection_interrupted_network_unverified")
        return Decision(Action.REPAIR, "inactive_terminal_repair")
    return Decision(Action.WAIT, "connection_interrupted_observing")
