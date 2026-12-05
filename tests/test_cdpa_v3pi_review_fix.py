from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import playwright_auto.cdpa_learning as cdpa_learning
import playwright_auto.chatgpt as chatgpt_module
import playwright_auto.chatgpt_model_gate as model_gate_module
from playwright_auto.cdpa_actions import CDPATabActions, RoleOwnershipError
from playwright_auto.cdpa_config import load_cdpa_config
from playwright_auto.cdpa_evolution_lab import EvolutionError, LabStore, gate, propose
from playwright_auto.cdpa_store import TaskStore
from playwright_auto.cdpa_worker import CDPAWorker
from playwright_auto.chatgpt_errors import ModelVerificationError
from playwright_auto.chatgpt_model_gate import ModelRadioOption, ModelSpec, _choose_model_radio, normalize_model_preference
from playwright_auto.dom_heal import DomHealer, SelectorContract

from test_cdpa_actions import FakeClient, FakeContext, FakePage, manifest
from test_cdpa_core import write_config
from test_cdpa_evolution_lab import observation, oracle


def _completed_hop(index: int, *, generation: int = 3, request_id: str | None = None) -> dict:
    request_id = request_id or f"req-{index}"
    return {
        "hop_id": index,
        "request_id": request_id,
        "target_role": "DEV",
        "conversation_generation": generation,
        "state": "routed",
        "kind": "task",
        "receipt": {"request_id": request_id, "accepted_via": "user_message_identity"},
        "response": f"done-{index}",
    }


@pytest.mark.parametrize("threshold", [6, 7, 8])
def test_r5_lost_ack_at_reset_threshold_never_arms_until_original_turn_completes(threshold: int):
    worker = object.__new__(CDPAWorker)
    worker.config = SimpleNamespace(reset_after_completed_turns=threshold)
    completed = [_completed_hop(i) for i in range(1, threshold)]
    lost_ack = {
        "hop_id": threshold,
        "request_id": f"req-{threshold}",
        "target_role": "DEV",
        "conversation_generation": 3,
        "state": "waiting",
        "kind": "task",
        "receipt": {
            "request_id": f"req-{threshold}",
            "accepted_via": "user_message_identity",
            "user_message_id": "accepted-but-ack-lost",
        },
        "response": "",
    }
    state = {
        "roles": {
            "DEV": {
                "conversation_generation": 3,
                "reset_requested": False,
                "reset_applied_generation": 2,
            }
        },
        "hops": completed + [lost_ack],
    }

    worker._maybe_request_turn_reset(state, completed[-1], "DEV")
    assert state["roles"]["DEV"]["reset_requested"] is False

    lost_ack["state"] = "routed"
    lost_ack["response"] = "terminal response recovered in original conversation"
    worker._maybe_request_turn_reset(state, lost_ack, "DEV")
    assert state["roles"]["DEV"]["reset_requested"] is True
    assert state["roles"]["DEV"]["reset_requested_generation"] == 3


def test_r5_unresolved_accepted_turn_blocks_reset_even_if_prior_count_reached_threshold():
    worker = object.__new__(CDPAWorker)
    worker.config = SimpleNamespace(reset_after_completed_turns=6)
    completed = [_completed_hop(i) for i in range(1, 8)]
    unresolved = {
        "hop_id": 8,
        "request_id": "req-8",
        "target_role": "DEV",
        "conversation_generation": 3,
        "state": "waiting",
        "kind": "task",
        "receipt": {
            "request_id": "req-8",
            "accepted_via": "exact_user_message",
            "user_message_id": "ambiguous-ack",
        },
        "response": "",
    }
    state = {
        "roles": {
            "DEV": {
                "conversation_generation": 3,
                "reset_requested": False,
                "reset_applied_generation": 2,
            }
        },
        "hops": completed + [unresolved],
    }

    worker._maybe_request_turn_reset(state, completed[-1], "DEV")

    assert state["roles"]["DEV"]["reset_requested"] is False


def test_r5_duplicate_terminal_evidence_counts_one_logical_request():
    worker = object.__new__(CDPAWorker)
    worker.config = SimpleNamespace(reset_after_completed_turns=7)
    hops = [_completed_hop(i) for i in range(1, 7)]
    duplicate = dict(_completed_hop(99, request_id="req-6"))
    duplicate["response"] = "duplicate terminal observation"
    hops.append(duplicate)
    state = {
        "roles": {
            "DEV": {
                "conversation_generation": 3,
                "reset_requested": False,
                "reset_applied_generation": 2,
            }
        },
        "hops": hops,
    }

    assert worker._completed_role_turns_in_generation(state, "DEV", 3) == 6
    worker._maybe_request_turn_reset(state, duplicate, "DEV")
    assert state["roles"]["DEV"]["reset_requested"] is False


@pytest.mark.parametrize(
    ("mode", "url", "should_pass"),
    [
        ("temporary", "https://chatgpt.com/?temporary-chat=true", True),
        ("temporary", "https://chatgpt.com/c/abc?temporary-chat=true", True),
        ("temporary", "https://chatgpt.com/", False),
        ("temporary", "https://chatgpt.com/?temporary-chat=false", False),
        ("persistent", "https://chatgpt.com/", True),
        ("persistent", "https://chatgpt.com/?temporary-chat=true", False),
    ],
)
def test_r6_reset_chat_mode_verification_fails_closed(mode: str, url: str, should_pass: bool):
    if should_pass:
        CDPATabActions._assert_reset_chat_mode(mode, url)
    else:
        with pytest.raises(RoleOwnershipError, match="chat mode"):
            CDPATabActions._assert_reset_chat_mode(mode, url)


def test_r6_acquire_rejects_stale_reset_generation_before_any_prepare(tmp_path: Path, monkeypatch):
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
        "conversation_generation": 4,
        "reset_applied_generation": 3,
        "reset_requested": True,
        "reset_requested_generation": 3,
    })

    with pytest.raises(RoleOwnershipError, match="generation mismatch"):
        asyncio.run(actions.acquire(state, "PLAN"))

    assert client.prepare_calls == []


def test_model_catalog_fails_closed_on_malformed_unknown_fallback_and_invalid_effort():
    with pytest.raises(ValueError, match="catalog must not be empty"):
        normalize_model_preference("nova", catalog={})
    with pytest.raises(ValueError, match="ModelSpec"):
        normalize_model_preference("nova", catalog={"nova": object()})

    unknown_fallback = {
        "nova": ModelSpec(
            key="nova",
            aliases=("nova",),
            exact_title_patterns=(r"^nova$",),
            fallback_key="missing",
        )
    }
    with pytest.raises(ValueError, match="fallback"):
        normalize_model_preference("nova", catalog=unknown_fallback)

    invalid_effort = {
        "nova": ModelSpec(
            key="nova",
            aliases=("nova",),
            exact_title_patterns=(r"^nova$",),
            allowed_efforts=frozenset({"warp"}),
        )
    }
    with pytest.raises(ValueError, match="effort"):
        normalize_model_preference("nova", catalog=invalid_effort)


def test_model_catalog_rejects_duplicate_matcher_before_picker_selection():
    catalog = {
        "one": ModelSpec(key="one", aliases=("one",), exact_title_patterns=(r"^shared$",)),
        "two": ModelSpec(key="two", aliases=("two",), exact_title_patterns=(r"^shared$",)),
    }
    with pytest.raises(ValueError, match="matcher"):
        normalize_model_preference("one", catalog=catalog)


def test_model_picker_unknown_and_ambiguous_options_fail_closed():
    with pytest.raises(ModelVerificationError, match="unavailable"):
        _choose_model_radio(
            [ModelRadioOption(index=0, text="Mystery Model", checked=False, disabled=False)],
            "6.2",
        )
    with pytest.raises(ModelVerificationError, match="ambiguous"):
        _choose_model_radio(
            [
                ModelRadioOption(index=0, text="GPT-6.2 High", checked=False, disabled=False),
                ModelRadioOption(index=1, text="GPT-6.2 Extra High", checked=False, disabled=False),
            ],
            "6.2",
        )


def _passed_version(store: LabStore):
    obs = observation()
    candidate = propose(obs)
    evaluation = gate(obs, oracle(obs, candidate["sha256"]), candidate)
    version = store.register_passed(candidate, evaluation)
    return candidate, evaluation, version


def test_r8_promotion_requires_explicit_exact_gate_approval(tmp_path: Path):
    store = LabStore(tmp_path / "missing")
    _candidate, evaluation, version = _passed_version(store)
    with pytest.raises(EvolutionError, match="explicit.*approval"):
        store.promote(version["version_id"], expected_generation=0, reason="missing approval")
    assert store.status()["active"] is None

    store = LabStore(tmp_path / "mismatch")
    _candidate, evaluation, version = _passed_version(store)
    with pytest.raises(EvolutionError, match="approval.*mismatch"):
        store.promote(
            version["version_id"],
            expected_generation=0,
            reason="wrong approval",
            approved_evaluation_sha256="0" * 64,
        )
    assert store.status()["active"] is None

    store = LabStore(tmp_path / "approved")
    _candidate, evaluation, version = _passed_version(store)
    pointer = store.promote(
        version["version_id"],
        expected_generation=0,
        reason="exact gate approval",
        approved_evaluation_sha256=evaluation["sha256"],
    )
    assert pointer["generation"] == 1


def test_r8_learning_and_proposal_leave_live_control_surfaces_byte_identical(tmp_path: Path):
    package_root = Path(cdpa_learning.__file__).resolve().parent
    paths = (
        package_root / "chatgpt.py",
        package_root / "dom_heal.py",
        package_root / "cdpa_config.py",
        package_root / "cdpa_defaults" / "cdpa.json",
    )
    before_bytes = {path: path.read_bytes() for path in paths}
    before_selectors = copy.deepcopy(chatgpt_module.SELECTORS)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "LEARNING.md").write_text(
        "# LEARNING.md\n\n## Dashboard and operations\n\n- Existing lesson.\n",
        encoding="utf-8",
    )
    signal = cdpa_learning.normalize_learning_signal(
        "role_lesson",
        role="DEV",
        facts={"lesson": "Keep recovery evidence separate from action authority."},
    )
    cdpa_learning.update_learning_signal(repo, signal)
    propose(observation(provider_challenge=False, existing_page_ready=False, stall_detected=True, same_state_observations=3, durable_progress_events=0))
    with pytest.raises(cdpa_learning.LearningEditError):
        cdpa_learning.normalize_learning_signal(
            "role_lesson",
            role="DEV",
            facts={"lesson": "patch src/playwright_auto/chatgpt.py for cdpa-idem-deadbeef"},
        )

    assert chatgpt_module.SELECTORS == before_selectors
    assert {path: path.read_bytes() for path in paths} == before_bytes


class _SelectorOnlyPage:
    def __init__(self):
        self.clicked = False

    async def evaluate(self, script, arg):
        if "DOM_HEAL_DISCOVER" in script:
            return [
                {"selector": "#wrong-scope", "source": "aria_label", "evidence": {}},
                {"selector": "#disabled", "source": "testid", "evidence": {}},
            ]
        selector = arg[0]
        outcomes = {
            "#old": {"ok": False, "count": 0, "evidence": {}},
            "#wrong-scope": {"ok": False, "count": 0, "evidence": {"scope": "wrong"}},
            "#disabled": {"ok": False, "count": 0, "evidence": {"enabled": False}},
            "#malicious": {"ok": False, "count": 2, "evidence": {"count": 2}},
        }
        return outcomes.get(selector, {"ok": False, "count": 0, "evidence": {}})

    async def click(self, *_args, **_kwargs):
        self.clicked = True


def test_r1_dom_heal_rejects_wrong_scope_disabled_and_malicious_ai_without_actions():
    async def ai_provider(_request):
        return [{"selector": "#malicious", "command": "click_send_button"}]

    contract = SelectorContract(
        key="stop",
        tag="button",
        visible=True,
        enabled=True,
        labels=("stop",),
        negative_terms=("send",),
        scope_selector="form",
    )
    page = _SelectorOnlyPage()
    healer = DomHealer({"stop": contract}, ai_candidate_provider=ai_provider)

    with pytest.raises(LookupError):
        asyncio.run(healer.resolve(page, "stop", "#old"))

    assert page.clicked is False
    assert not hasattr(healer, "send_prompt")
    assert not hasattr(healer, "done")


def _write_model_catalog_config(tmp_path: Path, catalog: dict, *, default_model: str) -> Path:
    path = write_config(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["browser"]["model_catalog"] = catalog
    raw["browser"]["default_model"] = default_model
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    return path


def _nova_catalog_config() -> dict:
    return {
        "nova": {
            "aliases": ["nova", "gpt-nova"],
            "exact_title_patterns": [r"^gpt-nova(?:\\s|$)"],
            "loose_title_patterns": [r"\\bgpt-nova\\b"],
            "parsed_versions": ["9.1"],
            "parsed_matches": [["9.1", None]],
            "fallback_key": "latest",
            "allowed_efforts": ["xhigh", "high"],
        },
        "latest": {
            "aliases": ["latest"],
            "exact_title_patterns": [r"^latest$"],
            "parsed_matches": [[None, None]],
            "allowed_efforts": ["xhigh", "high", "pro"],
        },
    }


def test_model_catalog_config_drives_custom_runtime_model(tmp_path: Path):
    config = load_cdpa_config(
        _write_model_catalog_config(tmp_path, _nova_catalog_config(), default_model="nova"),
        repository_root=tmp_path,
    )

    assert config.default_model == "nova"
    assert config.model_catalog["nova"].fallback_key == "latest"
    assert normalize_model_preference("gpt-nova", catalog=config.model_catalog) == "nova"


def test_model_catalog_config_drives_task_store_runtime_selection(tmp_path: Path):
    config = load_cdpa_config(
        _write_model_catalog_config(tmp_path, _nova_catalog_config(), default_model="nova"),
        repository_root=tmp_path,
    )
    store = TaskStore(config)

    state = store.create_task(
        "custom model catalog task",
        requested_team="custom-model",
        task_id="custom-model-task",
        model_preference="gpt-nova",
    )

    assert state["model_preference"] == "nova"


def test_model_catalog_config_rejects_unknown_fields_before_runtime(tmp_path: Path):
    catalog = _nova_catalog_config()
    catalog["nova"]["command"] = "click_send_button"

    with pytest.raises(ValueError, match="unknown.*model catalog"):
        load_cdpa_config(
            _write_model_catalog_config(tmp_path, catalog, default_model="nova"),
            repository_root=tmp_path,
        )


def test_model_catalog_config_rejects_overlapping_matchers(tmp_path: Path):
    catalog = {
        "one": {
            "aliases": ["one"],
            "exact_title_patterns": [r"^gpt-shared"],
        },
        "two": {
            "aliases": ["gpt-shared"],
            "exact_title_patterns": [r"^gpt-shared.*$"],
        },
    }

    with pytest.raises(ValueError, match="overlapping model catalog matchers"):
        load_cdpa_config(
            _write_model_catalog_config(tmp_path, catalog, default_model="one"),
            repository_root=tmp_path,
        )


def test_model_catalog_config_rejects_fallback_cycles(tmp_path: Path):
    catalog = {
        "one": {
            "aliases": ["one"],
            "exact_title_patterns": [r"^one$"],
            "fallback_key": "two",
        },
        "two": {
            "aliases": ["two"],
            "exact_title_patterns": [r"^two$"],
            "fallback_key": "one",
        },
    }

    with pytest.raises(ValueError, match="fallback cycle"):
        load_cdpa_config(
            _write_model_catalog_config(tmp_path, catalog, default_model="one"),
            repository_root=tmp_path,
        )


def test_model_dom_direct_uses_catalog_rules_and_fails_closed_on_ambiguity():
    source = model_gate_module._DOM_DIRECT_SWITCH_JS

    assert "modelRules" in source
    assert "model_ambiguous" in source
    assert "key === '5.6'" not in source
    assert "modelPreference === '5.6'" not in source


def test_r6_reset_chat_mode_rejects_snapshot_and_live_url_contradiction():
    with pytest.raises(RoleOwnershipError, match="chat mode"):
        CDPATabActions._assert_reset_chat_mode(
            "temporary",
            "https://chatgpt.com/?temporary-chat=true",
            page_url="https://chatgpt.com/",
        )


def test_worker_carries_validated_model_catalog_to_page_client(tmp_path: Path):
    config = load_cdpa_config(write_config(tmp_path), repository_root=tmp_path)
    worker = object.__new__(CDPAWorker)
    worker.config = config
    client = SimpleNamespace()
    acquired = SimpleNamespace(
        client=client,
        page_id="page-dev",
        url="https://chatgpt.com/",
        created=False,
        new_chat=False,
        conversation_id=None,
    )
    state = {
        "roles": {
            "DEV": {
                "status": "active",
                "page_id": "page-dev",
                "page_url": "https://chatgpt.com/",
                "online": True,
                "last_error": None,
                "reset_requested": False,
                "last_activity_at": "already-active",
                "conversation_generation": 1,
            }
        },
        "model_preference": "5.6",
        "thinking_effort": "xhigh",
        "conversation_mode": "persistent",
    }

    worker._record_acquired(state, "DEV", acquired)

    assert client.model_catalog is config.model_catalog
