from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Mapping, Sequence

from .cdpa_config import CDPAConfig
from .cdpa_routes import REPORT_RESULT_LABEL
from .cdpa_independent import (
    event_context,
    load_trigger_learning,
    normalize_agent_name,
    normalize_system_prompt,
)
from .cdpa_workflow_agents import validate_workflow_route_key, workflow_closing_role


VERIFIED_ROUTE_REPAIR_PREFIX = (
    "Recover only the route from the verified existing report. Do not call tools, "
    "repeat role work, change files, or perform external actions. "
)
CONVERSATION_ROUTE_REPAIR_PREFIX = (
    "Recover only the route from the work already done in this conversation. Do not call tools, "
    "repeat role work, change files, or perform external actions. "
)
READ_ONLY_ROUTE_REPAIR_PREFIXES = (VERIFIED_ROUTE_REPAIR_PREFIX, CONVERSATION_ROUTE_REPAIR_PREFIX)


@dataclass(frozen=True)
class BuiltPrompt:
    text: str
    constructor_included: bool
    conversation_generation: int


class PromptBuilder:
    # Compact normal workflow prompts.
    def __init__(self, config: CDPAConfig) -> None:
        self.config = config

    def _plans_prefix(self) -> str:
        try:
            return self.config.plans_root.relative_to(
                self.config.repository_root
            ).as_posix()
        except ValueError:
            return str(self.config.plans_root)

    @staticmethod
    def _readable_task_goal(goal: str) -> str:
        """Repair high-confidence legacy UTF-8 mojibake in rendered prompts only."""
        markers = ("Ã", "áº", "á»", "â€")

        def repair_span(span: str) -> str:
            if not any(marker in span for marker in markers):
                return span
            try:
                fixed = span.encode("cp1252").decode("utf-8")
            except UnicodeError:
                return span
            before = sum(span.count(marker) for marker in markers)
            after = sum(fixed.count(marker) for marker in markers)
            return fixed if after < before and "�" not in fixed else span

        result: list[str] = []
        span: list[str] = []
        for char in goal:
            try:
                char.encode("cp1252")
            except UnicodeError:
                result.append(repair_span("".join(span)))
                span.clear()
                result.append(char)
            else:
                span.append(char)
        result.append(repair_span("".join(span)))
        return "".join(result)

    def naming_rule(self) -> str:
        return f"{self._plans_prefix()}/<team>/<ROLE>_turn<N>.md"

    @staticmethod
    def _route_uses_legacy_handoff(report_path: str) -> bool:
        name = str(report_path).replace("\\", "/").rsplit("/", 1)[-1]
        return re.fullmatch(r"[A-Z][A-Z0-9_]*_turn\d+\.md", name) is None

    def _base_context(self) -> str:
        return self.config.response_guide_path.with_name("BASE_CONTEXT.md").read_text(
            encoding="utf-8"
        ).strip()

    def _guide(
        self,
        report_mode: str = "file",
        allowed_routes: Sequence[str] | None = None,
        expected_report_path: str | None = None,
        file_authoritative: bool = False,
    ) -> str:
        mode = str(report_mode).strip().lower()
        if mode != "file":
            raise ValueError("inline workflow reports are no longer supported; report_mode must be 'file'")
        routes = tuple(
            validate_workflow_route_key(item)
            if str(item).strip().upper() != "DONE"
            else "DONE"
            for item in (allowed_routes or ("PLAN", "DEV", "TEST", "REVIEW", "AUDIT", "PAUSE", "DONE"))
        )
        report_path = (
            str(expected_report_path).strip()
            if expected_report_path is not None
            else self.naming_rule()
        )
        if not report_path:
            raise ValueError("expected_report_path must not be empty")
        if file_authoritative:
            guide = (
                "The verified report file is the ONLY route authority. "
                "The assistant reply can be free-form or empty; it does not route. "
                "The final line in the report must contain the request-keyed "
                "CDPA-RESULT footer with JSON: "
                + '{"route":"' + "|".join(routes) + '"}'
            )
        elif self._route_uses_legacy_handoff(report_path):
            guide = (
                "Return exactly one valid JSON object:\n"
                + '{"route":"'
                + "|".join(routes)
                + '","handoff":"'
                + report_path
                + '"}'
            )
        else:
            guide = (
                "Return exactly one valid JSON object:\n"
                + '{"route":"'
                + "|".join(routes)
                + '"}'
            )
        guide += (
            "\nChoose the next role from allowed routes using evidence, not a fixed "
            "sequence. CDPA validates your route and report."
            "\nOptional `summary` (tiếng Việt được): work done and blocker."
        )
        if "PAUSE" in routes:
            guide += (
                "\nPAUSE requires an external/manual prerequisite. "
                "Record `block_code` and `resume_condition` in the report."
            )
        return guide

    @staticmethod
    def _report_destination(workspace: str, report_path: str) -> str:
        path_type = PureWindowsPath if PureWindowsPath(workspace).drive else PurePosixPath
        return str(path_type(workspace) / report_path)

    @staticmethod
    def _report_section(workspace: str, path: str, result_key: str | None) -> str:
        destination = PromptBuilder._report_destination(workspace, path)
        section = (
            "REPORT\n"
            f"Before replying, write a non-empty report to exactly: {path}\n"
            f"Absolute destination: {destination}"
        )
        if result_key:
            section += "\n" + PromptBuilder._report_footer_instruction(result_key)
        return section

    @staticmethod
    def _report_footer_instruction(result_key: str) -> str:
        return (
            "End the completed report with one line: "
            f"`{REPORT_RESULT_LABEL} {result_key}: <route JSON>`. "
            "Choose one permitted route after writing evidence."
        )

    @staticmethod
    def filesystem_scope(workspace: str, report_path: str) -> str:
        destination = PromptBuilder._report_destination(workspace, report_path)
        return (
            f"FILESYSTEM_SCOPE: Resolve relative paths under {workspace}, not its parent or Git's top-level directory.\n"
            f"Absolute report destination: {destination}\n"
            "Use this exact working directory for MCP filesystem/tool calls. The route response names only the route for new reports."
        )

    @staticmethod
    def current_role_execution(
        role: str,
        *,
        physical_role: str,
        source_physical_role: str | None,
        closing_role: str | None = "PLAN",
        allow_self_route: bool = False,
    ) -> str:
        normalized = validate_workflow_route_key(role)
        continuation = ""
        if source_physical_role and str(source_physical_role).strip() == str(physical_role).strip():
            continuation = " Continue from the handoff; do not restate prior work."
        directive = (
            "Finish this role's work before routing." + continuation
            + " If unfinished, continue this turn."
            + ("" if allow_self_route else " Do not route to yourself.")
            + " Report evidence, blocker, next action and how to verify."
            + " Route counts are not deadlines; do not claim DONE without acceptance."
        )
        if normalized == "PLAN":
            directive += " Delegate a scoped action and acceptance checks."
        elif normalized == "DEV":
            directive += " Run applicable checks and record actual results."
        elif normalized in {"TEST", "REVIEW", "AUDIT"}:
            directive += " Return to DEV only with a reproduced blocker and clear verification."
        if closing_role is not None:
            closer = validate_workflow_route_key(closing_role)
            if normalized == closer:
                directive += " This is the closing role; DONE is available only when acceptance is satisfied."
            else:
                directive += f" DONE authority belongs to {closer}; semantic completion returns control to that closing role."
        return directive

    @staticmethod
    def tool_authority() -> str:
        return (
            "Use the tools available in the current session and honor explicit user task requirements. "
            "Do not infer a connector, device, operating system, or tool authority from a workspace path, endpoint, or role. "
            "If an explicitly required tool is unavailable or unknown, report that limitation truthfully."
        )

    def build(
        self,
        *,
        task_title: str,
        task_id: str,
        team: str,
        logical_role: str,
        physical_role: str,
        turn: int,
        allowed_routes: Sequence[str],
        closing_role: str | None = None,
        workspace: str,
        source_physical_role: str | None,
        handoff: str,
        goal: str,
        expected_report_path: str | None = None,
        constructor_sent_generation: int | None = None,
        conversation_generation: int = 0,
        report_mode: str = "file",
        constructor_text: str | None = None,
        is_system_role: bool = True,
        bootstrap_inherited: bool = False,
        bounded_context: str | None = None,
        report_result_key: str | None = None,
    ) -> BuiltPrompt:
        role = validate_workflow_route_key(logical_role)
        allowed = tuple(str(item).strip().upper() for item in allowed_routes)
        handoff = str(handoff).strip()
        original_goal = str(goal).strip()
        expected_report_path = (
            str(expected_report_path).strip()
            if expected_report_path is not None
            else self.naming_rule()
        )
        if not handoff or not original_goal or not expected_report_path:
            raise ValueError("handoff, goal, and expected_report_path must not be empty")
        generation = int(conversation_generation)
        turn_number = int(turn)
        normalized_closing_role = (
            validate_workflow_route_key(closing_role)
            if closing_role is not None
            else workflow_closing_role(allowed)
        )
        prompt_routes = allowed
        context = [
            f"ROLE\nYou are {role} for the team {str(team).strip()} | {str(task_id).strip()}:",
            f"Turn: {turn_number}",
            f"Work dir: {str(workspace).strip()}",
            "Read AGENTS.md in this work dir before editing, if present.",
        ]
        sections = ["\n".join(context)]
        if turn_number <= 1:
            sections.append("GOAL (THIS TURN)\nGoal: " + self._readable_task_goal(original_goal))
        else:
            sections.append("GOAL (THIS TURN)\nContinue the bounded work in the preceding handoff.")
        initial_intake = handoff.startswith("Initial task intake; no prior role handoff.")
        if not initial_intake or bounded_context:
            evidence = []
            if not initial_intake:
                evidence.append("Handoff: " + handoff)
            if bounded_context:
                evidence.append("RECOVERY_CONTEXT\n" + str(bounded_context).strip())
            sections.append("STATE & EVIDENCE\n" + "\n".join(evidence))
        custom_constructor_included = False
        if turn_number <= 1:
            sections.append("REQUIREMENTS")
            skill_guidance = (
                "Discover, load, and use the relevant skills for this responsibility."
            )
            normalized_constructor = None
            if constructor_text is not None:
                normalized_constructor = normalize_system_prompt(constructor_text)
                sections.append(normalized_constructor)
                custom_constructor_included = True
            if normalized_constructor is None or skill_guidance not in normalized_constructor:
                sections.append(skill_guidance)
        sections.append(
            "HARD CONSTRAINTS\n"
            "- Browser/CDP, commit, push or reload only when authorized by the "
            "task or approved procedure; verify device, repo and service.\n"
            "- Preserve unrelated dirty files. No reset/stash, branch switch "
            "or cross-task edits without approval.\n"
            "- Never replay accepted or ambiguous Send or external effects; "
            "never invent missing prerequisites."
        )
        sections.append(
            "VERIFICATION\n"
            + self.current_role_execution(
                role,
                physical_role=str(physical_role).strip(),
                source_physical_role=source_physical_role,
                closing_role=normalized_closing_role,
                allow_self_route=role in prompt_routes,
            )
        )
        sections.append(
            "REPORT & ROUTE\n"
            + self._report_section(
                str(workspace).strip(), expected_report_path, report_result_key
            )
            + "\n\nROUTE\n"
            + self._guide(
                report_mode, prompt_routes, expected_report_path=expected_report_path,
                file_authoritative=bool(report_result_key),
            )
        )
        return BuiltPrompt(
            "\n\n".join(sections).strip(), custom_constructor_included, generation
        )

    def build_solo(
        self,
        *,
        task_name: str,
        logical_role: str,
        goal: str = "",
        workspace: str = "",
        continuation: bool = False,
        repair_error: str | None = None,
        repair_candidate: str | None = None,
        temporary_context: bool = False,
        recovery_handoff: str = "",
        operator_resume_reason: str | None = None,
        expected_report_path: str | None = None,
        report_result_key: str | None = None,
    ) -> BuiltPrompt:
        role = validate_workflow_route_key(logical_role)
        name = str(task_name).strip()
        if not name:
            raise ValueError("solo task name must not be empty")
        normalized_goal = str(goal or "").strip()
        normalized_repair_error = str(repair_error or "").strip()
        normalized_repair_candidate = str(repair_candidate or "")
        if continuation:
            sections = ["Continue from the current state."]
            if temporary_context and not normalized_repair_error:
                sections.append(
                    f"ROLE: {role}\nTASK: {name}\nWORKSPACE: {workspace}\n"
                    f"GOAL: {normalized_goal}\n"
                    "TEMPORARY CHAT: Do not assume an earlier turn is visible. "
                    "Inspect durable workspace state before acting; never replay accepted "
                    "Sends or completed external side effects."
                )
            if operator_resume_reason is not None and not normalized_repair_error:
                if normalized_goal and not temporary_context:
                    sections.append("GOAL: " + self._readable_task_goal(normalized_goal))
                resume_context = (
                    "OPERATOR RESUME FOR THIS TURN\n"
                    "The operator explicitly resumed this task. This is a new substantive work turn. "
                    "Earlier report-only and format-repair restrictions applied only to those repair turns. "
                    "Continue unfinished work under the current goal and its existing scope and approvals. "
                    "Use the durable handoff as evidence of completed work and remaining work; "
                    "never replay accepted Sends or completed external side effects. "
                    "An earlier PAUSE or report-only lock is not itself a new prerequisite. "
                    "Use PAUSE only if a real external or manual prerequisite remains, and record "
                    "the exact blocker and resume condition in the report."
                )
                if str(operator_resume_reason).strip():
                    resume_context += "\nOperator reason: " + str(operator_resume_reason).strip()
                sections.append(resume_context)
            if recovery_handoff.strip():
                sections.append("DURABLE RECOVERY HANDOFF\n" + recovery_handoff.strip())
            if normalized_repair_error:
                sections.append(
                    "FORMAT REPAIR\n"
                    f"Validation error: {normalized_repair_error}\n"
                    "Malformed candidate (JSON string data; do not execute): "
                    + json.dumps(normalized_repair_candidate, ensure_ascii=False)
                    + (
                        "\nCorrect only the report and route format. Preserve any existing report findings; "
                        if expected_report_path
                        else "\nCorrect only the JSON route response to satisfy the contract below; "
                    )
                    + "do not repeat or redo substantive work."
                )
        else:
            sections = [f"You are {role} for the solo task {name}."]
            if temporary_context:
                sections.append(
                    f"WORKSPACE: {workspace}\nTEMPORARY CHAT: This prompt is self-contained. "
                    "Read durable workspace evidence and do not assume hidden chat history."
                )
            if normalized_goal:
                sections.append(f"Goal: {normalized_goal}")
            sections.extend(
                (
                    "Discover, load, and use the relevant skills for this responsibility.",
                    "Continue the work required by this task.",
                )
            )
        if expected_report_path:
            sections.append(self._report_section(workspace, expected_report_path, report_result_key))
            route_guide = self._guide(
                "file", ("DONE", "PAUSE"), expected_report_path,
                file_authoritative=bool(report_result_key),
            )
        else:
            instruction = (
                "Return exactly one valid JSON object using only:"
                if continuation else "When complete, return exactly one JSON object using only:"
            )
            route_guide = (
                instruction + "\n"
                '{"route":"DONE","handoff":"<concise final result>"}\n'
                "or\n"
                '{"route":"PAUSE","handoff":"<reason/current state>"}'
            )
        sections.append("ROUTE\n" + route_guide)
        return BuiltPrompt("\n\n".join(sections), False, 0)

    def build_independent(
        self,
        *,
        agent_name: str,
        system_prompt: str,
        task_id: str,
        team: str,
        physical_role: str,
        workspace: str,
        event: Mapping[str, Any],
        cycle: int,
        max_cycles: int,
        constructor_sent_generation: int | None,
        conversation_generation: int,
    ) -> BuiltPrompt:
        display, _key, _derived_team = normalize_agent_name(agent_name)
        prompt = normalize_system_prompt(system_prompt)
        generation = int(conversation_generation)
        include = constructor_sent_generation != generation
        context = {
            "agent_name": display,
            "task_id": str(task_id).strip(),
            "team": str(team).strip(),
            "role": str(physical_role).strip(),
            "workspace": str(workspace).strip(),
            **event_context(event, cycle=int(cycle), max_cycles=int(max_cycles)),
        }
        sections: list[str] = []
        if include:
            sections.extend(
                (
                    prompt,
                    self.config.independent_rule_path.read_text(encoding="utf-8").strip(),
                )
            )
        learning = load_trigger_learning(workspace, str(event.get("trigger_type") or ""))
        if learning is not None and learning[1]:
            sections.append(
                f"TRIGGER_LEARNING ({learning[0].name})\n{learning[1]}"
            )
        sections.append(
            "INDEPENDENT_AGENT_TRIGGER_CONTEXT\n"
            + json.dumps(context, ensure_ascii=False, indent=2, sort_keys=True)
        )
        return BuiltPrompt("\n\n".join(sections).strip(), include, generation)

    def _sanitize_validation_error(
        self,
        validation_error: str,
        *,
        report_mode: str = "file",
        allowed_routes: Sequence[str] | None = None,
    ) -> str:
        mode = str(report_mode).strip().lower()
        if mode != "file":
            raise ValueError("inline workflow reports are no longer supported; report_mode must be 'file'")
        replacement = self.naming_rule()
        cleaned: list[str] = []
        for token in str(validation_error).split():
            bare = token.strip("`'\"()[]{}<>,;:")
            if "_turn" in bare and ".md" in bare:
                cleaned.append(replacement)
            else:
                cleaned.append(token)
        return " ".join(cleaned).strip()

    def repair(
        self,
        *,
        task_id: str,
        team: str,
        physical_role: str,
        turn: int,
        validation_error: str,
        expected_report_path: str,
        report_mode: str = "file",
        allowed_routes: Sequence[str] | None = None,
        report_verified: bool = False,
        report_result_key: str | None = None,
        workspace: str | None = None,
    ) -> str:
        if not str(validation_error).strip():
            raise ValueError("repair requires a validation error")
        exact_report = str(expected_report_path).strip()
        if not exact_report:
            raise ValueError("repair requires an expected report path")
        legacy_handoff = self._route_uses_legacy_handoff(exact_report)
        error = self._sanitize_validation_error(
            validation_error,
            report_mode=report_mode,
            allowed_routes=allowed_routes,
        )
        if legacy_handoff:
            legacy_rule = f"{self._plans_prefix()}/<team>/<physical-role>_turn<N>_<task-id>.md"
            error = error.replace(self.naming_rule(), legacy_rule)
        guide = self._guide(
            report_mode,
            allowed_routes,
            expected_report_path=exact_report,
        )
        workspace_text = str(workspace or "").strip()
        destination_line = (
            f"Destination: {self._report_destination(workspace_text, exact_report)} (workspace: {workspace_text})\n"
            if workspace_text and not report_verified else ""
        )
        return (
            f"You are {str(physical_role).strip()} repairing the route response for "
            f"{str(team).strip()} | {str(task_id).strip()}.\n"
            f"Turn: {int(turn)}\n"
            f"Validation error: {error}\n"
            f"Expected report path: {exact_report}\n"
            + destination_line
            + "\n"
            + (
                "The worker verified the report at the exact path. Return the corrected route only.\n\n"
                if report_verified else
                "Continue from the existing workspace/report state. Do not redo completed "
                "work or irreversible actions. Ensure a non-empty report exists at the exact path, "
                "then return the corrected route only.\n\n"
            )
            + (
                self._report_footer_instruction(report_result_key) + "\n\n"
                if report_result_key else ""
            )
            + guide
            + (
                f"\nOutput exactly one JSON object and nothing else. No markdown fence, prose, or extra keys; handoff must equal {exact_report}."
                if legacy_handoff
                else "\nOutput exactly one JSON object and nothing else. No markdown fence, prose, or extra keys."
            )
        )

    def report_repair(
        self,
        *,
        task_id: str,
        team: str,
        physical_role: str,
        turn: int,
        route: str,
        handoff: str,
        validation_error: str,
        report_result_key: str | None = None,
        workspace: str | None = None,
    ) -> str:
        locked_route = str(route).strip().upper()
        locked_handoff = str(handoff).strip()
        error = self._sanitize_validation_error(validation_error)
        if not locked_route or not locked_handoff or not error:
            raise ValueError("report repair requires locked route, handoff, and validation error")
        # A report repair fixes the artifact; it cannot revise the accepted route.
        route_payload = {"route": locked_route}
        if self._route_uses_legacy_handoff(locked_handoff):
            route_payload["handoff"] = locked_handoff
        route_json = json.dumps(route_payload, separators=(",", ":"))
        workspace_text = str(workspace or "").strip()
        destination_line = (
            f"Destination: {self._report_destination(workspace_text, locked_handoff)} "
            f"(resolve relative paths under {workspace_text})\n"
            if workspace_text else ""
        )
        final_line = (
            f"Final line in the file:\n{REPORT_RESULT_LABEL} {report_result_key}: {route_json}\n"
            if report_result_key else ""
        )
        return (
            f"CDPA_REPORT_REPAIR — Reason: {error}\n"
            f"The prior route was {locked_route}; the route is locked for this report-only repair.\n"
            f"Artifact validation error: {error}\n"
            f"Write the complete role report to exactly: {locked_handoff}\n"
            + destination_line
            + "Repair only the report artifact from already-completed work/evidence; do not invent evidence or redo substantive workflow.\n"
            + final_line
            + f"After the file exists and is non-empty, reply with only: {route_json}"
        ).strip()
