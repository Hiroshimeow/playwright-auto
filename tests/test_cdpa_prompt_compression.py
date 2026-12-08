from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import playwright_auto.cdpa_worker as worker_module
from playwright_auto.cdpa_actions import AcquiredRole, BranchBootstrapError
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker, _active_hop
from playwright_auto.durable import RequestLedger

from test_cdpa_core import write_config
from test_cdpa_worker import (
    FakeActions,
    RecordingCDPASendActions,
    RecordingCDPASendClient,
    bootstrap_record,
    ready_client,
)


class BootstrapActions(FakeActions):
    def __init__(self) -> None:
        super().__init__()
        self.branch_calls: list[str] = []

    async def locate_owned(self, _state, _role):
        return None

    async def backend_conversation(self, conversation_id):
        anchor = bootstrap_record()
        assert conversation_id == anchor["conversation_id"]
        return {
            "current_node": anchor["terminal_assistant_message_id"],
            "mapping": {
                anchor["terminal_assistant_message_id"]: {
                    "id": anchor["terminal_assistant_message_id"],
                    "parent": None,
                    "message": {
                        "id": anchor["terminal_assistant_message_id"],
                        "author": {"role": "assistant"},
                        "recipient": "all",
                        "content": {"content_type": "text", "parts": ["bootstrap"]},
                    },
                }
            },
        }

    async def branch_from_anchor(
        self,
        _state,
        role,
        *,
        source_conversation_id,
        assistant_message_id,
    ):
        self.branch_calls.append(role)
        return AcquiredRole(
            client=ready_client(_state, role),
            page_id=f"branch-{role.lower()}",
            url=f"https://chatgpt.com/c/{role.lower()}-branch",
            created=True,
            new_chat=True,
        )


def _setup(tmp_path: Path, *, bootstrap=None, roles=None):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    store = TaskStore(config)
    state = store.create_task(
        "Prompt compression task",
        requested_team="alpha",
        task_id="task-prompt-compression",
        roles=roles,
        bootstrap=bootstrap,
    )
    worker = CDPAWorker(config, store=store)
    # Direct _pre_send tests must include scheduler endpoint admission.
    assert worker._prepare_execution_endpoint(state, str(state["browser_endpoint_id"]))
    return store, state, worker


def test_fresh_builtin_first_turn_uses_compact_goal_route_report_contract(tmp_path: Path):
    _store, state, worker = _setup(tmp_path)
    hop = _active_hop(state)

    asyncio.run(worker._pre_send(state, hop, FakeActions()))

    assert "TEST_BASE_CONTEXT" not in hop["prompt"]
    assert "Constructor for PLAN" in hop["prompt"]
    assert "Goal: Prompt compression task" in hop["prompt"]
    assert "Discover, load, and use the relevant skills for this responsibility." in hop["prompt"]
    assert "The verified report file is the ONLY route authority" in hop["prompt"]
    assert "REPOSITORY_SKILLS" not in hop["prompt"]


@pytest.mark.skip(reason="workflow bootstrap inheritance is temporarily disabled; workflow tasks use Fresh context")
def test_inherited_builtin_omits_base_and_exact_send_payload_stays_identical(tmp_path: Path):
    _store, state, worker = _setup(tmp_path, bootstrap=bootstrap_record())
    hop = _active_hop(state)
    actions = BootstrapActions()

    asyncio.run(worker._pre_send(state, hop, actions))

    assert actions.branch_calls == ["PLAN"]
    assert state["roles"]["PLAN"]["context_source"] == "bootstrap_donor"
    assert state["roles"]["PLAN"]["conversation_generation"] == 1
    assert "TEST_BASE_CONTEXT" not in hop["prompt"]
    assert "Constructor for PLAN" in hop["prompt"]
    assert "The verified report file is the ONLY route authority" in hop["prompt"]

    state["roles"]["PLAN"]["page_id"] = "page-PLAN"
    state["roles"]["PLAN"]["page_url"] = "https://chatgpt.com/c/cdpa-send"
    client = RecordingCDPASendClient(task_id=state["task_id"], team=state["team"])
    asyncio.run(worker._sending(state, hop, RecordingCDPASendActions(client)))

    record = RequestLedger(hop["ledger_path"]).get(hop["request_id"])
    assert client.send_calls == [hop["prompt"]]
    assert hop["receipt"]["prompt"] == hop["prompt"]
    assert record is not None
    assert record.rendered_prompt == hop["prompt"]
    assert record.rendered_prompt.endswith(
        "If not routing DONE, identify a concrete unmet acceptance criterion or fixable defect from the current evidence."
    )


@pytest.mark.skip(reason="workflow bootstrap inheritance is temporarily disabled; workflow tasks use Fresh context")
def test_selected_bootstrap_transient_branch_failure_retries_without_fresh_base_context(tmp_path: Path):
    _store, state, worker = _setup(tmp_path, bootstrap=bootstrap_record())

    class FailedBootstrapActions(BootstrapActions):
        async def branch_from_anchor(self, *_args, **_kwargs):
            raise BranchBootstrapError("native unavailable")

        async def acquire(self, *_args, **_kwargs):
            raise AssertionError("selected bootstrap must not open Fresh context")

    hop = _active_hop(state)
    asyncio.run(worker._pre_send(state, hop, FailedBootstrapActions()))

    assert state["status"] == "INBOX"
    assert state["active_action"] == "bootstrap_retry"
    assert state.get("waiting_code") is None
    assert state["roles"]["PLAN"].get("context_source") is None
    assert hop["state"] == "pre_send"
    assert hop.get("prompt") is None


@pytest.mark.skip(reason="workflow bootstrap inheritance is temporarily disabled; workflow tasks use Fresh context")
def test_generation_two_after_inherited_new_chat_restores_base_context(tmp_path: Path):
    _store, state, worker = _setup(tmp_path, bootstrap=bootstrap_record())
    first = _active_hop(state)
    actions = BootstrapActions()
    asyncio.run(worker._pre_send(state, first, actions))
    assert state["roles"]["PLAN"]["conversation_generation"] == 1
    assert state["roles"]["PLAN"]["context_source"] == "bootstrap_donor"

    worker._record_acquired(
        state,
        "PLAN",
        AcquiredRole(
            client=object(),
            page_id="fresh-plan-generation-2",
            url="https://chatgpt.com/c/fresh-plan-generation-2",
            created=True,
            new_chat=True,
        ),
    )
    assert state["roles"]["PLAN"]["conversation_generation"] == 2

    second = worker._append_hop(
        state,
        source_role="REVIEW",
        target_role="PLAN",
        handoff="generation two",
    )
    asyncio.run(worker._pre_send(state, second, FakeActions()))

    assert state["roles"]["PLAN"]["context_source"] == "bootstrap_donor"
    assert "TEST_BASE_CONTEXT" in second["prompt"]
    assert "Constructor for PLAN" in second["prompt"]


@pytest.mark.skip(reason="workflow bootstrap inheritance is temporarily disabled; workflow tasks use Fresh context")
def test_custom_workflow_prompt_is_preserved_even_when_bootstrap_inherited(tmp_path: Path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    store = TaskStore(config)
    custom = store.create_workflow_agent(
        display_name="Researcher",
        system_prompt="CUSTOM_BOOTSTRAP_PROMPT_EXACT",
        external_command_id="cmd-custom-bootstrap-prompt",
    )
    route = custom["route_key"]
    state = store.create_task(
        "Custom bootstrap prompt",
        requested_team="custom-bootstrap",
        task_id="task-custom-bootstrap-prompt",
        roles=("PLAN", route, "REVIEW"),
        bootstrap=bootstrap_record(),
    )
    hop = _active_hop(state)
    hop["target_role"] = route
    hop["physical_role"] = state["roles"][route]["physical_role"]
    state["active_role"] = route
    worker = CDPAWorker(config, store=store)

    asyncio.run(worker._pre_send(state, hop, BootstrapActions()))

    assert state["roles"][route]["context_source"] == "bootstrap_donor"
    assert state["roles"][route]["conversation_generation"] == 1
    assert "CUSTOM_BOOTSTRAP_PROMPT_EXACT" in hop["prompt"]
    assert "TEST_BASE_CONTEXT" not in hop["prompt"]
    assert "The verified report file is the ONLY route authority" in hop["prompt"]


def test_production_prompt_split_keeps_common_context_out_of_role_files():
    root = Path(__file__).resolve().parents[1]
    base = (root / "prompts" / "cdpa" / "BASE_CONTEXT.md").read_text(encoding="utf-8")
    guide = (root / "prompts" / "cdpa" / "RESPONSE_GUIDE.md").read_text(encoding="utf-8")

    assert "current task" in base
    assert "required capability" in base
    assert "historical tool" in base.lower()
    assert "accepted or ambiguous" in base

    for role in ("PLAN", "DEV", "TEST", "REVIEW", "AUDIT"):
        text = (root / "prompts" / "cdpa" / f"{role}.md").read_text(encoding="utf-8")
        assert "hcu-work" not in text
        assert "hcuw fingerprint" not in text
        assert "bounded backoff" not in text
        assert "LEARNING.md" not in text

    # Shared response guide must not publish a competing, fixed route enum.
    # Each turn's RouteContract supplies its own closed set and closing role.
    assert '<closed enum from the current RouteContract>' in guide
    assert "closing_role" in guide
    assert '"route":"PLAN|DEV|TEST|REVIEW|AUDIT|PAUSE|DONE"' not in guide
