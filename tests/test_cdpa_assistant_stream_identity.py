"""Regression: streaming DOM nodes are not separate Send or ownership identities."""

from playwright_auto.chatgpt_models import (
    MessageBaseline, MessageSnapshot, PageBinding, SendReceipt,
    bound_assistant_for_receipt, prompt_digest,
)


def receipt():
    prompt = "Complete these three work units"
    return SendReceipt(
        prompt=prompt,
        prompt_sha256=prompt_digest(prompt),
        binding=PageBinding(page_id="p1", role="PLAN"),
        baseline=MessageBaseline(
            message_ids=frozenset(),
            turn_ids=frozenset(),
            assistant_turn_ids=frozenset(),
            user_message_ids=frozenset(),
        ),
        attempts=1,
        accepted_via="exact_user_message",
        session_id_before=None,
        user_message_id="u1",
        user_turn_id="u-turn",
        conversation_id=None,
    )


USER = MessageSnapshot("user", "u1", "u-turn", "Complete these three work units", ())
PART = MessageSnapshot("assistant", "a-part", "turn-part", "Working...", ())
FINAL = MessageSnapshot("assistant", "a-final", "turn-final", "Result", ("copy-turn-action-button",))
STEER = MessageSnapshot("user", "u-steer", "turn-steer", "Continue with W09", ())
STEER_PART = MessageSnapshot("assistant", "a-steer-part", "turn-steer-part", "Checking", ())
STEER_FINAL = MessageSnapshot("assistant", "a-steer-final", "turn-steer-final", "Done", ("copy-turn-action-button",))


def test_multiple_initial_assistant_nodes_do_not_block_without_steering():
    answer, error = bound_assistant_for_receipt(
        (USER, PART, FINAL), receipt(),
    )
    assert (answer, error) == (FINAL, None)


def test_foreign_user_before_first_reply_remains_blocked_without_steering():
    answer, error = bound_assistant_for_receipt(
        (USER, STEER, STEER_FINAL), receipt(),
    )
    assert answer is None
    assert error == "foreign_user_before_bound_assistant"


def test_multiple_unbound_assistant_nodes_choose_latest_without_blocking():
    answer, error = bound_assistant_for_receipt(
        (USER, PART, FINAL), receipt(), allow_user_steering=True,
    )
    assert (answer, error) == (FINAL, None)


def test_persisted_bound_answer_is_not_displaced_by_other_assistant_nodes():
    answer, error = bound_assistant_for_receipt(
        (USER, PART, FINAL), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
        allow_user_steering=True,
    )
    assert (answer, error) == (PART, None)


def test_new_human_turn_can_steer_without_rejecting_multiple_response_nodes():
    answer, error = bound_assistant_for_receipt(
        (USER, PART, STEER, STEER_PART, STEER_FINAL), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
        allow_user_steering=True,
    )
    assert (answer, error) == (STEER_FINAL, None)


def test_new_human_steering_with_no_assistant_response_does_not_reuse_old_answer():
    answer, error = bound_assistant_for_receipt(
        (USER, PART, STEER), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
        allow_user_steering=True,
    )
    assert (answer, error) == (None, None)


def test_virtualized_original_user_still_recognizes_new_human_steering():
    answer, error = bound_assistant_for_receipt(
        (PART, STEER, STEER_PART, STEER_FINAL), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
        allow_user_steering=True,
    )
    assert (answer, error) == (STEER_FINAL, None)


def test_duplicate_dom_nodes_for_bound_message_choose_latest_without_blocking():
    duplicate = MessageSnapshot("assistant", PART.message_id, PART.turn_id, "final", ())
    answer, error = bound_assistant_for_receipt(
        (USER, PART, duplicate), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
        allow_user_steering=True,
    )
    assert (answer, error) == (duplicate, None)


def test_multiple_substantive_nodes_in_bound_turn_choose_latest():
    final = MessageSnapshot("assistant", "a-final-same-turn", PART.turn_id, "Final answer", ("copy-turn-action-button",))
    answer, error = bound_assistant_for_receipt(
        (USER, PART, final), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
    )
    assert (answer, error) == (final, None)


def test_bound_message_identity_with_conflicting_turn_remains_blocked():
    conflict = MessageSnapshot("assistant", PART.message_id, "other-turn", "foreign response", ())
    answer, error = bound_assistant_for_receipt(
        (USER, conflict), receipt(),
        assistant_message_id=PART.message_id,
        assistant_turn_id=PART.turn_id,
    )
    assert answer is None
    assert error == "incompatible_bound_assistant_identity"


def test_bound_message_without_turn_accepts_duplicate_render_nodes():
    first = MessageSnapshot("assistant", PART.message_id, "", "partial", ())
    final = MessageSnapshot("assistant", PART.message_id, "", "final", ())
    answer, error = bound_assistant_for_receipt(
        (USER, first, final), receipt(),
        assistant_message_id=PART.message_id,
    )
    assert (answer, error) == (final, None)
