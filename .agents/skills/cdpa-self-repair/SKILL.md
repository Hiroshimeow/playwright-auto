---
name: cdpa-self-repair
description: Guide G6 CDPA Solo workers through bounded code repair and verified handoff, and guide the G6 Pi coordinator through runtime recovery, browser challenge recovery, and advisory Opus review.
---

# CDPA Self Repair on G6

## Scope & Global Invariants (All Roles)
- **Host & Repo:** Confirm host `DESKTOP-B5E4IUE`, repo `E:\git-project\cdpa`, and active campaign branch defined in `workflows/self-evolution/GOAL_AND_RULES.md` (currently `rebuild/runtime-v2-r11`).
- **FJP Boundary:** G6 is the sole code, task, and browser execution host. Never execute code, tasks, or browsers on FJP. The only permitted FJP use is read-only M365 Opus advisory review (see Part 2).
- **Single Coordinator:** The long-lived, single-owner Pi process (`workflows/self-evolution/run_pi.py`) owns all scheduling, spawning, and runtime recovery under `workflows/self-evolution/GOAL_AND_RULES.md`. Legacy Windows tasks (`CDPA-Pi-SelfRepair-G6`, `CDPA-G6-HealthWatchdog`) are obsolete and must remain disabled/removed.
- **Exactly-Once Send:** Reuse the single CDPA command ledger, provider controller, state store, and scheduler. Never interpret `queued` as an accepted Send, never replay an accepted/in-flight Send, never F5 Temporary Chat, never steal focus, and never mutate non-owned tabs.
- **Release Gate:** Full release stays `NOT_ACCEPTED` until backed by real CDP proof.

---

# Part 1: Solo Worker Contract

> **Role boundary:** A Solo worker executes **one bounded slice only**. Do NOT spawn tasks, reload CDPA runtime, restart browsers, or modify Pi scheduling—escalate blockers to Pi with exact evidence.

## 1. Startup (once per new task)
1. Confirm host, repo, and active branch; run `hcuw fingerprint .` and reconcile drift via `hcu-rules` if needed.
2. **Mandatory reads:**
   - `workflows/self-evolution/GOAL_AND_RULES.md` (binding campaign contract)
   - `docs/CURRENT_VERIFIED_STATE.md`
   - Current task slice in `workflows/self-repair/slices.json`
   - Latest entries in `workflows/self-repair/PROGRESS.md`
3. **On-demand reads (read/search only what applies to the current slice):**
   - `AGENTS.md`, `.agents/skills/hcu-work/SKILL.md`, `.agents/rules/project.md` (when touching conventions/tooling)
   - `docs/REBUILD_CONTRACT.md`, `specs/003-team-only-dom-runtime/tasks.md`, `workflows/self-repair/GOAL_CHECKLIST.md`, `workflows/self-repair/MISSION.md` (when touching contract or milestone boundaries)
   - Search `workflows/self-repair/REPAIR_HISTORY.md` for matching symptom/root cause before editing any new defect; compare exact source, Git diff, earlier tests, and latest runtime receipts.
4. Check CDPA `/health`, `/api/tasks`, pinned browser endpoint, and exact conversation ownership.

## 2. Mandatory Model Gate (every newly spawned Solo)
- Target ChatGPT reasoning effort **HIGH** or **EXTRA HIGH** (prefer **EXTRA HIGH** when available). Applies independently to every new task and after any runtime reload.
- Before filling the composer or triggering any new Send: inspect the live selected model/effort in the owned browser session, switch to an allowed level if needed, and independently verify the displayed choice.
- Do not treat `--thinking high`, a model name in the prompt, or a default profile as proof. If the UI cannot prove an allowed effort, fail closed before Send and report `model_verification_blocked` with evidence. Never replay an existing accepted/in-flight Send just to change the model.
- **Independent evidence check:** Because `/api/tasks` may not expose selected effort, read `.runtime/action-events.jsonl`, filter `action=model_gate`, `phase=verified`, and the **exact `task_id`**. Confirm HIGH or EXTRA HIGH was verified *before* that task's `send:click` with unchanged task/team/session ownership. When independent UI proof is required, read the live owned tab's visible `Select ChatGPT model` button. Never infer model from other tabs or unit-test events with `null` task ID. Cross-check any slice-specific attestation file required by `slices.json` (e.g., `.runtime/self-repair/08-real-browser-model-attestation.json` for slice 08) against raw events rather than treating it as standalone proof.

## 3. Execution, Testing & Receipt
- **Bounded scope:** Implement one slice only. No broad rewrites, `git reset`, `stash`, `clean`, branch switches, or unrelated edits.
- **Real test execution:** Tests must actually run. An unverified change is `BLOCKED`, never `PASS`.
- **Multi-Send test runtime:** `_run_automated_send` intentionally spaces Send operations by 10 seconds (e.g., 4 Sends legitimately take 30+ seconds). Run long tests in a retained process and read the terminal exit code rather than using short shell timeouts. A tool timeout is `UNKNOWN`, not proof of deadlock. Never remove Send spacing or weaken exactly-once safety to speed up tests.
- **Blocking ambiguity:** On lost-ack Send, identity mismatch, auth failure, or `provider_challenge`, do not blindly retry. Record exact evidence and exit `BLOCKED` for Pi recovery.
- **JSON Receipt:** Write `workflows/self-repair/receipts/<slice-id>.json` with:
  `slice_id`, `task_id`, `status` (`PASS` | `BLOCKED`), `git_before`, `git_after`, `changed_files`, `tests`, `evidence`, `next_action`.
- After a verified fix, append a dated entry to `workflows/self-repair/REPAIR_HISTORY.md`.

## 4. Final Response (Solo)
Keep it concise (the next task always rereads this skill). Report:
1. Exact receipt path
2. Changed files
3. Test evidence (commands + exit codes)
4. Route `DONE` only when verified and accepted; otherwise route `BLOCKED` with blocker evidence.

---

# Part 2: Pi Coordinator & G6 Operator Runbooks

> **Role boundary:** Executed **only** by `workflows/self-evolution/run_pi.py` or a G6 operator—never by a Solo worker.

## 1. Runtime Reload & Recovery Precedence
- **Top priority:** Reload G6 CDPA runtime immediately when stale, on `SOURCE_DRIFT`, or when a task hangs (do not wait hours on a hung UI).
- Stop the affected Solo via the exact CDPA API if responsive, then reload the CDPA API/dashboard/worker without waiting for ChatGPT tabs.
- **Browser isolation:** Browser profiles on `9202` and `9212` are independent—do **not** restart them during a CDPA runtime reload.
- **Post-reload reconciliation:**
  1. Read `.runtime/self-repair/state.json`, `PROGRESS.md`, relevant receipts, and the command ledger. Preserve accepted Send provenance; never resend a prior turn because a worker restarted.
  2. Re-run health, worker, and endpoint checks.
  3. Resume the same task **only** if safe (no lost-ack/ambiguous Send, intact conversation ownership, clean runtime state). Otherwise mark the stopped task as a historical code-only result (if receipt-backed) and spawn **one fresh Solo** for the next slice, instructing it to read this skill.
  4. If a Solo edits runtime source and introduces `SOURCE_DRIFT`, reload CDPA runtime again on G6 before dispatching the next Solo.

## 2. G6 `provider_challenge` Browser Recovery
- **Account separation:** Only G6 may recover browsers. `9202` is the HCU profile (`E:\mauto_playwright\profiles\hcu_chatgpt`); `9212` is the distinct Susan profile. Never move an accepted Send between accounts.
- **Pre-restart safety:**
  1. Inspect the accepted-Send ledger first. Never blindly resend, reload Temporary Chat, or attempt to bypass provider protection.
  2. Save normal tab URLs and any unsent composer drafts under `.runtime/self-repair/`.
  3. Verify active ownership and Temporary Chat state; if ambiguous, stop for manual reconciliation.
  4. Pause new dispatch in `run_pi.py` (do **not** touch obsolete Windows Scheduled Tasks).
- **Restart sequence (`9202`):**
  1. Close only the owned `9202` Thorium instance gracefully via CDP `Browser.close` and confirm the process has exited before relaunching.
  2. Relaunch via the configured profile script (`C:\Users\admin\Desktop\9202_PLUSHCU.bat`).
  3. Confirm a new ChatGPT tab shows a visible composer (an initial HTTP 400 can be transient).
  4. Restore saved normal URLs as background tabs without F5 or Send; keep the draft backup intact.
  5. Validate `9212` separately against its own profile and endpoint.
- **Post-recovery dispatch:**
  - Resume dispatch in `run_pi.py` and log the restart attempt.
  - Leave the failed Solo as `BLOCKED`. Spawn a uniquely identified recovery Solo only after proving no competing writer exists.
  - Enforce bounded retries (**max 2 restart attempts** per incident unless overridden in `GOAL_AND_RULES.md`)—never loop infinitely.

## 3. Independent M365 Opus Review (Advisory Only)
- **When to use:** Fix small, independently reproduced defects directly on G6 with failing-first tests—do not block on review. Escalate to M365 Opus on FJP (read-only review) for structural changes (command ledger, scheduler, provider controller), multi-module defects, or issues that fail **>= 2** fix attempts.
- **Round 1 Evidence Packet (no secrets, passwords, cookies, or tokens):**
  Include task ID/team/phase, G6 commit/branch/dirty diff, exact source code and call chain, failing test(s) with actual output/exit code, observed vs. expected DOM and ledger events, relevant `REPAIR_HISTORY.md` entries, release constraints, competing hypotheses, and redacted paths/links.
- **Required Opus Output:** Separate `OBSERVED` from `HYPOTHESIS`; name one smallest existing code owner, one falsifiable test, regression risks, and remaining unknowns. If evidence is insufficient, Opus must return `NEED_EVIDENCE` with exact questions/files/lines/log intervals instead of guessing.
- **Verification & Debate:** Verify every Opus claim against the G6 repo and targeted tests. Send unanswered questions and concrete counterexamples in Round 2+ while preserving the full decision trail. Stop after Round 1 only if evidence is complete and both sides converge; otherwise continue until explicit agreement or an honest unresolved conclusion. Never auto-adopt a lone Opus reply, add extra auth/Allow gates, or introduce duplicate control layers.
- **Record & Apply:** Log dated round summaries, `NEED_EVIDENCE` items, agreed owner/fix/tests, rejected alternatives, and G6 verification in `REPAIR_HISTORY.md` (and FJP M365 prompt/response files). Apply and verify the minimal fix on G6 through the existing controller, reload runtime if worker source changed, and verify real task/accepted-Send ledgers.
