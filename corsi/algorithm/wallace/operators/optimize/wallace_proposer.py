# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native WallaceAgentProposer: ReActAgent + rails + ephemeral read-only ResearchSubagent on Co-RSI."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.algorithm.wallace.checks import package_checks
from corsi.algorithm.wallace.digester import TaskDatabase, Wrapper
from corsi.algorithm.wallace.edit_tools import (
    COMMIT_TOOL,
    EDIT_TOOL,
    READ_TOOL,
    REMOVE_TOOL,
    WRITE_TOOL,
    CandidateEditor,
)
from corsi.algorithm.wallace.lineage import EDITS_ARTIFACT, NOTES_ARTIFACT, unified_snapshot_diff
from corsi.algorithm.wallace.proposer import (
    LOOKUP_TOOL,
    BoundChatModel,
    BoundOpenJiuwenModel,
    ContextSection,
    NoteWriter,
    call_chat_model,
    format_result_count,
    lookup_tool,
    render_examples,
    render_harness,
    render_lineage_sections,
    render_results,
    render_task_wrapper,
    trim_lineage,
)
from corsi.algorithm.wallace.proposer.model_bridge import error_message, require_openjiuwen
from corsi.algorithm.wallace.proposer.subagent_prompt import (
    BRIEFING_SUMMARY_NOTE,
    HARNESS_TOOL,
    PARENT_HARNESS_LEFT_OUT,
    RESEARCH_DESCRIPTION,
    proposer_knowledge,
)
from corsi.algorithm.wallace.proposer.system_prompts import agent_prompt
from corsi.algorithm.wallace.surfaces import (
    CODE_SURFACES,
    LAYOUTS,
    SURFACE_NAMES,
    HarnessSurfaces,
    SurfaceError,
    package_files,
    read_surfaces,
)
from corsi.contracts.interfaces import CandidateWorkspace, OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask, OperatorContext
from corsi.substrate.configuration import ConfigurationError, fields, integer

logger = logging.getLogger(__name__)

RECORD_ARTIFACT = "wallace-record"
_MIN_EVIDENCE_CHARS = 2_000

#: Post-run repair rounds remain disabled to match upstream Wallace (dormant code retained).
FINAL_CHECKS = False


def _cfg_int(cfg: Mapping[str, Any], key: str, default: int) -> int:
    value = cfg.get(key)
    return default if value is None else int(value)


def _read_workspace_files(candidate: CandidateWorkspace) -> dict[str, bytes]:
    return {path: candidate.read_bytes(path) for path in candidate.list_paths()}


def _shuffle_focus_tasks(focus_tasks: Sequence[str], *, random_seed: int, candidate_id: str) -> list[str]:
    """Deterministically shuffle focus tasks per draw, matching upstream Wallace's ``random_seed``."""
    ordered = list(focus_tasks)
    if len(ordered) <= 1:
        return ordered
    digest = hashlib.sha256(f"{random_seed}:{candidate_id}".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    rng.shuffle(ordered)
    return ordered


def _build_focus_section(
    focus_tasks: Sequence[str],
    parent_results: Mapping[str, Mapping[str, Any]],
    digests: Mapping[str, str],
    *,
    wrapper: Wrapper,
    summary_notes: Mapping[str, str] | None = None,
) -> str:
    if not focus_tasks:
        return agent_prompt.NO_FOCUS_TASKS
    blocks = [agent_prompt.FOCUS_TASKS_HEADER.format(count=len(focus_tasks))]
    shown_wrapper = render_task_wrapper(wrapper)
    if shown_wrapper:
        blocks.append(shown_wrapper)
    for number, task_id in enumerate(focus_tasks, start=1):
        result = format_result_count(parent_results.get(task_id))
        body = str(digests.get(task_id) or "").strip() or agent_prompt.NO_DIGEST
        if summary_notes and task_id in summary_notes and body != agent_prompt.NO_DIGEST:
            body = f"{summary_notes.get(task_id)}\n{body}"
        blocks.append(agent_prompt.FOCUS_TASK.format(number=number, task_id=task_id, result=result, digest=body))
    return "\n\n".join(blocks)


def _format_repair_message(
    *,
    round_number: int,
    max_rounds: int,
    max_iterations: int,
    surfaces: Sequence[str],
    failures: Sequence[Any],
    files: Mapping[str, bytes],
) -> str:
    failed_summary = "\n".join(f"- {chk.name}: {chk.error}" for chk in failures)
    file_list = "\n".join(f"- {path}" for path in sorted(files))
    context_blocks: list[str] = []
    for path in sorted(files):
        if any(path in f"{chk.name} {chk.error}" for chk in failures):
            text = files.get(path, b"").decode("utf-8", errors="replace")
            context_blocks.append(f"### {path}\n```\n{text[:4000]}\n```")
    file_context = "\n\n".join(context_blocks) if context_blocks else "(see failed check details above)"
    return agent_prompt.REPAIR_MESSAGE.format(
        round=round_number,
        max_rounds=max_rounds,
        max_iterations=max_iterations,
        surfaces=", ".join(surfaces),
        failed_summary=failed_summary,
        files=file_list,
        file_context=file_context,
    )


class WallaceAgentProposer(OptimizeOperator):
    """Native Co-RSI Wallace RSI proposer running ReActAgent, proposer rails, and read-only ResearchSubagent."""

    required_capabilities = ("model",)
    retry_safe = True

    @classmethod
    def normalize_config(cls, config: Mapping[str, Any], *, base_dir: Path | None = None) -> dict[str, Any]:
        _ = base_dir
        try:
            require_openjiuwen()
        except ImportError as exc:
            raise ConfigurationError("", str(exc)) from exc
        raw = dict(config)
        if not FINAL_CHECKS:
            for key in ("max_repair_rounds", "repair_max_iterations"):
                if key in raw:
                    raise ConfigurationError(
                        key,
                        f"{key} has no effect while FINAL_CHECKS is off; remove it from the configuration",
                    )
        defaults: dict[str, Any] = {
            "history_enabled": True,
            "history_max_queries": 512,
            "history_max_chars": 250_000,
            "surfaces": list(SURFACE_NAMES),
            "layout": "auto",
            "package_root": "",
            "resource_policy": "code",
            "max_iterations": 60,
            "warning_turns": 5,
            "max_research_calls": 12,
            "max_item_chars": 12_000,
            "max_skill_chars": 36_000,
            "max_prompt_chars": 600_000,
            "random_seed": None,
            "research_max_iterations": 20,
            "research_warning_turns": 3,
            "research_max_report_chars": 4_000,
            "research_max_briefing_chars": 200_000,
            "max_transport_retries": 4,
        }
        if FINAL_CHECKS:
            defaults["max_repair_rounds"] = 2
            defaults["repair_max_iterations"] = 8
        result = fields(raw, defaults)
        if not isinstance(result.get("history_enabled"), bool):
            raise ConfigurationError("history_enabled", "Expected a boolean")
        for key in (
            "history_max_queries",
            "history_max_chars",
            "max_item_chars",
            "max_skill_chars",
            "research_max_report_chars",
            "research_max_briefing_chars",
        ):
            integer(result.get(key), key, minimum=1)
        integer(result.get("max_prompt_chars"), "max_prompt_chars", minimum=_MIN_EVIDENCE_CHARS)
        integer(result.get("max_iterations"), "max_iterations", minimum=2)
        integer(result.get("research_max_iterations"), "research_max_iterations", minimum=2)
        for key in ("warning_turns", "max_research_calls", "research_warning_turns", "max_transport_retries"):
            integer(result.get(key), key, minimum=0)
        if result.get("random_seed") is not None:
            integer(result.get("random_seed"), "random_seed")
        if int(result.get("warning_turns")) >= int(result.get("max_iterations")):
            raise ConfigurationError("warning_turns", "Must be less than max_iterations")
        if int(result.get("research_warning_turns")) >= int(result.get("research_max_iterations")):
            raise ConfigurationError("research_warning_turns", "Must be less than research_max_iterations")
        if FINAL_CHECKS:
            integer(result.get("max_repair_rounds"), "max_repair_rounds", minimum=0)
            integer(result.get("repair_max_iterations"), "repair_max_iterations", minimum=2)
        layout = result.get("layout")
        if layout not in LAYOUTS:
            raise ConfigurationError("layout", f"Expected one of {LAYOUTS}")
        policy = result.get("resource_policy")
        if policy not in ("code", "declarative"):
            raise ConfigurationError("resource_policy", "Expected 'code' or 'declarative'")
        surfaces = result.get("surfaces")
        if not isinstance(surfaces, list) or not surfaces or any(s not in SURFACE_NAMES for s in surfaces):
            raise ConfigurationError("surfaces", f"Expected non-empty subset of {SURFACE_NAMES}")
        result["surfaces"] = list(dict.fromkeys(surfaces))
        return result

    def __init__(self, **config: Any) -> None:
        self.cfg = self.normalize_config(config)

    def edit(
        self,
        workspace: CandidateWorkspace,
        request: EditTask | DiagnosisReport,
        ctx: OperatorContext,
    ) -> EditReceipt:
        extra_inputs: dict[str, Any] | None = None
        if isinstance(request, EditTask):
            if isinstance(request.stage_notes, Mapping) and request.stage_notes:
                extra_inputs = dict(request.stage_notes)
            diagnosis = DiagnosisReport(
                parent_snapshot_id=workspace.parent_id,
                summary=request.instruction or "Wallace edit",
            )
        else:
            diagnosis = request
        self._optimize_sync(workspace, diagnosis, ctx, extra_inputs=extra_inputs)
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OperatorContext,
    ) -> None:
        self._optimize_sync(candidate, diagnosis, ctx, extra_inputs=None)

    def _optimize_sync(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OperatorContext,
        *,
        extra_inputs: Mapping[str, Any] | None,
    ) -> None:
        primary_model = getattr(ctx, "llm", None) or getattr(ctx, "model", None)
        if primary_model is None:
            raise ValueError("WallaceAgentProposer requires ctx.llm capability")
        asyncio.run(
            self._optimize_async(
                candidate,
                diagnosis,
                ctx,
                primary_model=primary_model,
                extra_inputs=extra_inputs,
            )
        )

    async def _optimize_async(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OperatorContext,
        *,
        primary_model: Any,
        extra_inputs: Mapping[str, Any] | None = None,
    ) -> None:
        _ = diagnosis
        inputs = (
            dict(extra_inputs)
            if extra_inputs is not None
            else (dict(ctx.inputs) if isinstance(getattr(ctx, "inputs", None), Mapping) else {})
        )
        before_files = _read_workspace_files(candidate)
        package_root = str(self.cfg.get("package_root") or "")
        configured_layout = str(self.cfg.get("layout") or "auto")
        parent_surfaces = read_surfaces(before_files, package_root=package_root, layout=configured_layout)
        layout = parent_surfaces.layout
        allowed_surfaces = tuple(self.cfg.get("surfaces") or SURFACE_NAMES)

        parent_node_id = str(inputs.get("wallace_parent_node_id") or "seed")
        candidate_id = str(inputs.get("wallace_candidate_id") or f"attempt-{uuid.uuid4().hex[:8]}")
        raw_focus = [str(t) for t in (inputs.get("wallace_focus_tasks") or ())]
        cfg_seed = self.cfg.get("random_seed")
        effective_seed = int(cfg_seed) if cfg_seed is not None else int(inputs.get("wallace_run_seed") or 0)
        focus_tasks = _shuffle_focus_tasks(
            raw_focus,
            random_seed=effective_seed,
            candidate_id=candidate_id,
        )
        all_tasks = [str(t) for t in (inputs.get("wallace_all_tasks") or focus_tasks)]
        parent_results = inputs.get("wallace_parent_results") or {}
        placement_rules = inputs.get("wallace_placement_rules") or {}
        search_tree_text = str(inputs.get("wallace_search_tree") or "")
        lineage_entries = list(inputs.get("wallace_lineage") or ())
        raw_wrapper = inputs.get("wallace_wrapper")
        wrapper = (
            Wrapper(
                prefix=tuple(raw_wrapper.get("prefix") or ()),
                suffix=tuple(raw_wrapper.get("suffix") or ()),
            )
            if isinstance(raw_wrapper, Mapping)
            else Wrapper()
        )

        model = BoundOpenJiuwenModel(primary_model)
        named_models = getattr(ctx, "models", None) or {}
        research_bound = named_models.get("research") if isinstance(named_models, Mapping) else None
        research_model = BoundOpenJiuwenModel(research_bound) if research_bound is not None else model
        chat = BoundChatModel(model)

        async def _metered_call(messages: list[dict[str, str]], *, stage: str = "wallace") -> str:
            return await call_chat_model(
                chat,
                messages,
                stage=stage,
                operation_name=stage,
                max_retries=int(self.cfg.get("max_transport_retries") or 0),
            )

        state_dir_raw = getattr(ctx, "component_state_dir", None)
        if state_dir_raw is None and isinstance(ctx.config, Mapping):
            state_dir_raw = ctx.config.get("component_state_dir")
        temp_ctx = None
        db: TaskDatabase | None = None
        agent = None
        subagent = None
        try:
            if state_dir_raw:
                draw_dir = Path(str(state_dir_raw)) / "draws" / candidate_id
            else:
                temp_ctx = tempfile.TemporaryDirectory(prefix="wallace_draw_")
                draw_dir = Path(temp_ctx.name) / candidate_id
            draw_dir.mkdir(parents=True, exist_ok=True)

            history_enabled = bool(self.cfg.get("history_enabled", True))
            history_max_queries = _cfg_int(self.cfg, "history_max_queries", 24)
            history_max_chars = _cfg_int(self.cfg, "history_max_chars", 16_000)

            sync_payload = inputs.get("wallace_db_sync")
            archived_digests = inputs.get("wallace_digests")
            if history_enabled and (isinstance(sync_payload, Mapping) or isinstance(archived_digests, Sequence)):
                db = TaskDatabase(":memory:")
                if isinstance(sync_payload, Mapping):
                    await db.sync_from_payload(sync_payload)
                if isinstance(archived_digests, Sequence) and not isinstance(archived_digests, (str, bytes)):
                    db.load_digests(archived_digests)
                db.set_read_only()

            record: dict[str, Any] = {"candidate_id": candidate_id, "parent_node_id": parent_node_id, "layout": layout}
            focus_digests: dict[str, str] = {}
            provided_digests = inputs.get("wallace_focus_digests")
            if isinstance(provided_digests, Mapping):
                focus_digests.update({str(k): str(v) for k, v in provided_digests.items() if v is not None and str(v)})
            if db is not None:
                for tid in focus_tasks:
                    if not focus_digests.get(tid):
                        digest_text = await db.get(parent_node_id, tid)
                        if digest_text:
                            focus_digests[tid] = digest_text

            max_item = int(self.cfg.get("max_item_chars") or 12_000)
            max_skill = int(self.cfg.get("max_skill_chars") or 36_000)
            max_prompt = int(self.cfg.get("max_prompt_chars") or 600_000)

            writer = NoteWriter(
                call=_metered_call,
                max_item_chars=max_item,
                max_diff_chars=max_prompt,
                max_skill_chars=max_skill,
            )
            hypothesis = await writer.hypothesis(
                node_id=parent_node_id,
                surfaces=parent_surfaces,
                parent_results=parent_results,
                focus_task_ids=focus_tasks,
                digests=focus_digests,
                folder=draw_dir,
                record=record,
                wrapper=wrapper,
            )

            ancestors = [str(item.get("node_id") or "") for item in lineage_entries[:-1]] if lineage_entries else []
            surface_history_nodes = int(inputs.get("wallace_surface_history_nodes") or 12)
            if db is not None:
                overview = await db.overview(parent_node_id, focus_tasks, ancestors=ancestors)
                surface_history = await db.surface_history(allowed_surfaces, last_nodes=surface_history_nodes)
                passed_episodes = await db.passed_episodes(parent_node_id)
                db_layouts = db.layouts
            else:
                overview = agent_prompt.NO_DATABASE_OVERVIEW
                surface_history = ""
                passed_episodes = {}
                db_layouts = ""

            history_source = (
                (getattr(ctx, "state", None) or getattr(ctx, "history_query", None)) if history_enabled else None
            )
            root_surfaces = self._read_lineage_root_surfaces(
                history_source, lineage_entries, package_root=package_root, layout=layout
            )
            user_prompt, briefing, trimmed_nodes = await self._build_prompts(
                db=db,
                parent_node_id=parent_node_id,
                parent_surfaces=parent_surfaces,
                parent_results=parent_results,
                focus_tasks=focus_tasks,
                focus_digests=focus_digests,
                wrapper=wrapper,
                lineage_entries=lineage_entries,
                root_surfaces=root_surfaces,
                search_tree_text=search_tree_text,
                overview=overview,
                surface_history=surface_history,
                hypothesis=hypothesis,
            )

            access_fn = getattr(candidate, "access", None)
            editor = CandidateEditor(
                before_files,
                allowed_surfaces=allowed_surfaces,
                max_item_chars=max_item,
                known_task_ids=all_tasks,
                package_root=package_root,
                layout=layout,
                resource_policy=str(self.cfg.get("resource_policy") or "code"),
                role="candidate",
                editable_predicate=(lambda p: access_fn(p) == "editable") if callable(access_fn) else None,
            )

            node_snapshots: dict[str, str] = {}
            raw_snaps = inputs.get("wallace_node_snapshots")
            if isinstance(raw_snaps, Mapping):
                node_snapshots.update({str(k): str(v) for k, v in raw_snaps.items() if k and v})
            if inputs.get("wallace_parent_snapshot_id"):
                node_snapshots.setdefault(parent_node_id, str(inputs.get("wallace_parent_snapshot_id")))

            from corsi.algorithm.wallace.proposer.rails import (
                AgentLog,
                AgentLogRail,
                BudgetAbortRail,
                CompactionRail,
                FinalTurnRail,
                ResearchCapRail,
                WallaceAnomalyRail,
            )
            from corsi.algorithm.wallace.proposer.react import build_react_agent
            from corsi.algorithm.wallace.proposer.subagent import (
                RESEARCH_SUBAGENT_NAME,
                TASK_TOOL,
                ResearchSubagentConfig,
                ResearchTaskTool,
                build_research_subagent,
                build_research_tools,
            )

            agent_log = AgentLog(draw_dir / "agent_log.jsonl")
            max_retries = int(self.cfg.get("max_transport_retries") or 0)
            research_tools = (
                build_research_tools(
                    db=db,
                    node_snapshots=node_snapshots,
                    history_query=history_source,
                    package_root=package_root,
                    layout=layout,
                    max_queries=history_max_queries,
                    max_chars=history_max_chars,
                )
                if history_enabled
                else []
            )
            trimmed_offset = len(trimmed_nodes)
            changed_in_lineage = [
                str(entry.get("node_id") or "")
                for entry in lineage_entries[trimmed_offset:]
                if entry.get("derived_from") and entry.get("derived_from") != "blank-root"
            ]
            seed_in_prompt = (
                str(lineage_entries[0].get("node_id") or "")
                if root_surfaces is not None and not trimmed_nodes and lineage_entries
                else ""
            )
            knows = proposer_knowledge(
                parent=parent_node_id,
                ancestors=ancestors,
                omitted=len(trimmed_nodes),
                changed=changed_in_lineage,
                seed=seed_in_prompt,
                focus_task_ids=focus_tasks,
                digest_task_ids=[tid for tid in focus_tasks if str(focus_digests.get(tid) or "").strip()],
                has_hypothesis=bool(hypothesis),
                has_search_tree=bool(search_tree_text),
                has_surface_history=bool(surface_history),
                passed_episodes={t: eps for t, eps in passed_episodes.items() if t in focus_tasks},
            )
            sub_cfg = ResearchSubagentConfig(
                max_iterations=_cfg_int(self.cfg, "research_max_iterations", 20),
                warning_turns=_cfg_int(self.cfg, "research_warning_turns", 3),
                max_report_chars=_cfg_int(self.cfg, "research_max_report_chars", 4_000),
                max_briefing_chars=_cfg_int(self.cfg, "research_max_briefing_chars", 200_000),
            )
            subagent = build_research_subagent(
                sub_cfg,
                node_id=parent_node_id,
                focus_task_ids=focus_tasks,
                tools=research_tools,
                briefing=briefing,
                proposer_knows=knows,
                database_layout=db_layouts,
                candidate_changes=editor.current_changes,
                rails=[WallaceAnomalyRail(max_retries), AgentLogRail(agent_log, RESEARCH_SUBAGENT_NAME)],
                search=agent_prompt.search_section(placement_rules, for_researcher=True),
                model=research_model,
            )

            budget_abort: list[BaseException] = []
            task_desc = agent_prompt.TASK_TOOL_DESCRIPTION.format(
                researcher=RESEARCH_SUBAGENT_NAME,
                description=RESEARCH_DESCRIPTION,
                tools=", ".join(t.card.name for t in research_tools) or "none",
            )
            task_tool = ResearchTaskTool(
                {RESEARCH_SUBAGENT_NAME: lambda: subagent.spawn(research_model)},
                description=task_desc,
                budget_abort=budget_abort,
            )

            allow_code = any(surf in allowed_surfaces for surf in CODE_SURFACES)
            example_files = render_examples(allowed_surfaces, layout=layout) if allow_code else ""
            max_iterations = _cfg_int(self.cfg, "max_iterations", 60)
            max_research = _cfg_int(self.cfg, "max_research_calls", 12) if history_enabled else 0
            sys_prompt = agent_prompt.agent_system_prompt(
                surfaces=allowed_surfaces,
                focus_task_ids=focus_tasks,
                max_item_chars=max_item,
                rules=placement_rules,
                max_iterations=max_iterations,
                max_research_calls=max_research,
                write_tool=WRITE_TOOL,
                edit_tool=EDIT_TOOL,
                commit_tool=COMMIT_TOOL,
                remove_tool=REMOVE_TOOL,
                read_tool=READ_TOOL,
                task_tool=TASK_TOOL,
                researcher=RESEARCH_SUBAGENT_NAME,
                layout=layout,
                lookup_tool=LOOKUP_TOOL if allow_code else "",
                example_files=example_files,
            )

            max_repair = int(self.cfg.get("max_repair_rounds") or 0) if FINAL_CHECKS else 0
            main_tools: list[Any] = [*editor.tools(repair_rounds=max_repair)]
            if history_enabled:
                main_tools.append(task_tool)
            if allow_code:
                main_tools.append(lookup_tool(layout=layout))

            final_turn_rail = FinalTurnRail(
                max_iterations,
                agent_prompt.FINAL_TURN_NOTE,
                warning_turns=int(self.cfg.get("warning_turns") or 0),
                warning=agent_prompt.TURN_LIMIT_WARNING,
            )
            research_cap_rail = ResearchCapRail(
                max_research,
                task_tool=TASK_TOOL,
                refusal=agent_prompt.RESEARCH_CAP_REACHED.format(max_research_calls=max_research),
            )
            main_rails = [
                BudgetAbortRail(budget_abort),
                final_turn_rail,
                research_cap_rail,
                CompactionRail(model=model),
                WallaceAnomalyRail(max_retries),
                AgentLogRail(agent_log, "main"),
            ]
            from openjiuwen.core.single_agent.schema.agent_card import AgentCard

            agent = await build_react_agent(
                card=AgentCard(name="wallace_proposer", description="Wallace RSI harness proposer"),
                model=model,
                system_prompt=sys_prompt,
                tools=main_tools,
                rails=main_rails,
                max_iterations=max_iterations,
            )

            session_id = f"wallace_{candidate_id}_{uuid.uuid4().hex[:6]}"
            result = await agent.invoke({"query": user_prompt, "conversation_id": session_id})
            if budget_abort:
                raise budget_abort[0]
            if isinstance(result, dict) and result.get("result_type") == "error":
                raise RuntimeError(f"WallaceAgentProposer ended in an error: {result.get('output') or 'agent error'}")
            final_text = str(result.get("output") if isinstance(result, dict) else result or "").strip()
            summaries: list[dict[str, Any]] = [{"round": 0, "text": final_text}]

            # Dormant post-run repair loop (disabled while FINAL_CHECKS is False, matching upstream Wallace).
            failures: list[Any] = []
            if FINAL_CHECKS and editor.edits:
                repair_iters = int(self.cfg.get("repair_max_iterations") or 8)
                failures = list(
                    package_checks(
                        "candidate",
                        editor.files,
                        package_root=package_root,
                        layout=layout,
                        policy=str(self.cfg.get("resource_policy") or "code"),
                        changed_rails=editor.changed_rails(editor.files),
                    )
                )
                for round_num in range(1, max_repair + 1):
                    if not failures:
                        break
                    editor.round = round_num
                    final_turn_rail.set_limits(repair_iters, note=agent_prompt.REPAIR_FINAL_TURN_NOTE)
                    repair_msg = _format_repair_message(
                        round_number=round_num,
                        max_rounds=max_repair,
                        max_iterations=repair_iters,
                        surfaces=allowed_surfaces,
                        failures=failures,
                        files=editor.files,
                    )
                    rep_res = await agent.invoke({"query": repair_msg, "conversation_id": session_id})
                    if isinstance(rep_res, dict) and rep_res.get("result_type") == "error":
                        raise RuntimeError(
                            f"WallaceAgentProposer repair round {round_num} ended in an error: "
                            f"{rep_res.get('output') or 'agent error'}"
                        )
                    rep_text = str(rep_res.get("output") if isinstance(rep_res, dict) else rep_res or "").strip()
                    summaries.append({"round": round_num, "text": rep_text})
                    failures = list(
                        package_checks(
                            "candidate",
                            editor.files,
                            package_root=package_root,
                            layout=layout,
                            policy=str(self.cfg.get("resource_policy") or "code"),
                            changed_rails=editor.changed_rails(editor.files),
                        )
                    )

            changed_paths = editor.apply_to_workspace(candidate)
            diff_text = unified_snapshot_diff(
                before_files, editor.files, before_id=parent_node_id, after_id=candidate_id
            )
            explanation = ""
            if changed_paths:
                explanation = await writer.explanation(
                    node_id=candidate_id,
                    derived_from_id=parent_node_id,
                    surfaces=editor.surfaces,
                    diff_text=diff_text,
                    hypothesis=hypothesis,
                    notes=editor.edits,
                    summaries=summaries,
                    folder=draw_dir,
                    record=record,
                )

            record["changed_paths"] = changed_paths
            record["research_calls"] = research_cap_rail.calls
            record["draft_count"] = len(editor.drafts)
            record["edit_count"] = len(editor.edits)
            record["static_failures"] = [f"{chk.name}: {chk.error}" for chk in failures]

            if callable(ctx.record):
                ctx.record(NOTES_ARTIFACT, {"hypothesis": hypothesis, "explanation": explanation})
                ctx.record(EDITS_ARTIFACT, editor.edits)
                ctx.record(RECORD_ARTIFACT, record)
        finally:
            if agent is not None:
                from corsi.algorithm.wallace.proposer.react import release_rails, teardown_tools

                await release_rails(agent)
                teardown_tools(agent)
            if subagent is not None:
                subagent.release()
            if db is not None:
                db.close()
            if temp_ctx is not None:
                temp_ctx.cleanup()

    @staticmethod
    def _read_lineage_root_surfaces(
        history_query: Any,
        lineage_entries: Sequence[Mapping[str, Any]],
        *,
        package_root: str,
        layout: str,
    ) -> HarnessSurfaces | None:
        if len(lineage_entries) < 2 or history_query is None:
            return None
        root_snapshot = str(lineage_entries[0].get("snapshot_id") or "")
        if not root_snapshot:
            return None
        from corsi.algorithm.wallace.proposer.subagent import HistoryQueryError, read_snapshot_files

        try:
            files = read_snapshot_files(history_query, root_snapshot)
        except HistoryQueryError as exc:
            logger.warning(
                "[WallaceAgentProposer] could not read lineage root snapshot %s: %s",
                root_snapshot,
                error_message(exc),
            )
            return None
        if not files:
            return None
        try:
            scoped = package_files(files, package_root=package_root)
            return read_surfaces(scoped, layout=layout)
        except SurfaceError:
            return None

    async def _build_prompts(
        self,
        *,
        db: TaskDatabase | None,
        parent_node_id: str,
        parent_surfaces: HarnessSurfaces,
        parent_results: Mapping[str, Mapping[str, Any]],
        focus_tasks: Sequence[str],
        focus_digests: Mapping[str, str],
        wrapper: Wrapper,
        lineage_entries: Sequence[Mapping[str, Any]],
        root_surfaces: HarnessSurfaces | None,
        search_tree_text: str,
        overview: str,
        surface_history: str,
        hypothesis: str,
    ) -> tuple[str, str, list[str]]:
        max_item = int(self.cfg.get("max_item_chars") or 12_000)
        max_skill = int(self.cfg.get("max_skill_chars") or 36_000)
        max_prompt = int(self.cfg.get("max_prompt_chars") or 600_000)
        max_briefing = int(self.cfg.get("research_max_briefing_chars") or 200_000)

        parent_harness_sec = ContextSection(
            "parent_harness",
            render_harness(parent_node_id, parent_surfaces, max_item_chars=max_item, max_skill_chars=max_skill),
        )
        parent_results_sec = ContextSection("parent_results", render_results(parent_results, focus_tasks))
        tail_sections: list[ContextSection] = []
        if search_tree_text:
            tail_sections.append(ContextSection("search_tree", agent_prompt.SEARCH_TREE.format(tree=search_tree_text)))
        tail_sections.append(
            ContextSection(
                "database_overview",
                agent_prompt.DATABASE_OVERVIEW.format(overview=overview or agent_prompt.NO_OVERVIEW),
            )
        )
        if surface_history:
            tail_sections.append(
                ContextSection("surface_history", agent_prompt.SURFACE_HISTORY.format(history=surface_history))
            )
        tail_sections.append(
            ContextSection(
                "hypothesis",
                agent_prompt.HYPOTHESIS.format(
                    node_id=parent_node_id,
                    hypothesis=hypothesis.strip() or agent_prompt.NO_HYPOTHESIS,
                ),
            )
        )
        focus_sec = ContextSection(
            "focus_tasks",
            _build_focus_section(focus_tasks, parent_results, focus_digests, wrapper=wrapper),
        )
        tail_sections.append(focus_sec)

        lineage_secs = render_lineage_sections(
            lineage_entries,
            root_surfaces=root_surfaces,
            task_ids=focus_tasks,
            max_item_chars=max_item,
            max_skill_chars=max_skill,
        )
        fixed_chars = (
            len(parent_harness_sec.text)
            + len(parent_results_sec.text)
            + sum(len(sec.text) + 2 for sec in tail_sections)
        )
        lineage_room = max(0, max_prompt - fixed_chars)
        trimmed_lineage, dropped = trim_lineage(lineage_secs, room=lineage_room)
        main_sections = [parent_harness_sec, parent_results_sec, *trimmed_lineage, *tail_sections]
        user_prompt = "\n\n".join(sec.text for sec in main_sections)

        briefing_digests: dict[str, str] = {}
        summary_notes: dict[str, str] = {}
        for tid in focus_tasks:
            raw_digest = str(focus_digests.get(tid) or "")
            summary = await db.get_summary(parent_node_id, tid) if db is not None else None
            if summary and len(summary) < len(raw_digest):
                briefing_digests[tid] = summary
                summary_notes[tid] = BRIEFING_SUMMARY_NOTE.format(node_id=parent_node_id, task_id=tid)
            else:
                briefing_digests[tid] = raw_digest
        briefing_focus = ContextSection(
            "focus_tasks",
            _build_focus_section(
                focus_tasks,
                parent_results,
                briefing_digests,
                wrapper=wrapper,
                summary_notes=summary_notes,
            ),
        )
        briefing_tail = [*tail_sections[:-1], briefing_focus]
        briefing_fixed = len(parent_results_sec.text) + sum(len(sec.text) + 2 for sec in briefing_tail)
        if briefing_fixed + len(parent_harness_sec.text) > max_briefing:
            brief_harness = ContextSection(
                "parent_harness",
                PARENT_HARNESS_LEFT_OUT.format(node_id=parent_node_id, harness_tool=HARNESS_TOOL),
            )
        else:
            brief_harness = parent_harness_sec
        brief_room = max(0, max_briefing - briefing_fixed - len(brief_harness.text))
        brief_lineage, _ = trim_lineage(lineage_secs, room=brief_room)
        briefing = "\n\n".join(sec.text for sec in (brief_harness, parent_results_sec, *brief_lineage, *briefing_tail))
        return user_prompt, briefing, dropped
