# Fix: bound assistant turn may contain multiple DOM nodes

Date: 2026-12-07 JST

## Root cause

P2-B `cdpa-idem-3a05ea2b16ebddf8e348b733` was blocked with `duplicate_bound_assistant_identity` after one accepted Send. The resolver treated more than one substantive assistant DOM node sharing the same persisted logical turn ID (or duplicated rendering of the same message ID) as evidence of conflicting ownership. ChatGPT can render multiple assistant nodes within one logical response turn, including stream/final segments and remounts. This was a false-positive identity gate, not evidence of a second user Send.

## Change

- Keep the accepted user receipt and persisted assistant turn as the authority.
- If the exact bound message ID is present, require its non-empty turn ID to agree with the persisted turn. A genuine mismatch still fails closed as `incompatible_bound_assistant_identity`.
- When several substantive assistant nodes share the same bound logical turn, select the latest substantive node. Do not block solely on multiplicity.
- If the bound message ID has been virtualized out, fall back to the latest substantive node in the exact bound turn.
- If only a message ID is available, select the latest substantive node among duplicate render nodes for that exact ID.
- Preserve the separate foreign-user-before-first-assistant and duplicate receipt-user checks. No Send/ledger/ownership gates were removed.

## Regression evidence

- New `tests/test_cdpa_assistant_stream_identity.py`: 11 tests covering duplicate DOM nodes, multiple substantive nodes in one bound turn, latest-node selection, genuine message/turn mismatch, user steering and initial binding.
- Updated `tests/test_role_runtime.py`: duplicate bound nodes now wait for normal five-second DOM stability and then accept the latest node; genuine incompatible identity remains blocked.
- FJP: `tests/test_cdpa_assistant_stream_identity.py tests/test_role_runtime.py` → **65 passed, 0 failed, exit 0**.
- G6: same two files → **70 passed, 0 failed, exit 0**.
- No browser Send was replayed. P2-B ledger remains the original accepted request with attempts=1.

## Recovery state and next action

P2-B must still be resumed after the FJP worker loads this fix. The exact existing conversation is `https://chatgpt.com/c/6b16a445-73ec-83ee-8241-de3bc2ea43e9`. A temporary tab has the follow-up text `tiếp tục` staged but not sent yet; verify exact tab and composer before clicking Send once. Then wait for the assistant to finish, close only that temporary tab, and call the official task Resume API for `cdpa-p2-fjp-b-w04-w06`. Do not replay the original accepted prompt. Recheck ledger attempts remain 1 and receipt unchanged.

No G6 9225 reload, no push, no task C bypass. FJP worker reload only after confirming no RUNNING tasks and Chrome 9222 process identity unchanged.
