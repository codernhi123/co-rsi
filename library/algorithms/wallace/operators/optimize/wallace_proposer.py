# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native WallaceAgentProposer: ReActAgent + 5 rails + ResearchSubagent + DigesterSwarm on Co-RSI."""

from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openjiuwen.core.single_agent.schema.agent_card import AgentCard

from corsi.contracts.interfaces import CandidateWorkspace, OptimizeContext, OptimizeOperator
from corsi.contracts.models import DiagnosisReport
from corsi.substrate.configuration import ConfigurationError, fields, integer
from library.algorithms.wallace.checks import package_checks
from library.algorithms.wallace.digester import (
    CleanedRun,
    DigesterSwarm,
    LogRules,
    TaskDatabase,
    Wrapper,
    clean_corsi_episode,
    find_wrapper,
    load_log_rules,
)
from library.algorithms.wallace.edit_tools import (
    COMMIT_TOOL,
    EDIT_TOOL,
    READ_TOOL,
    REMOVE_TOOL,
    WRITE_TOOL,
    CandidateEditor,
)
from library.algorithms.wallace.lineage import EDITS_ARTIFACT, NOTES_ARTIFACT, unified_snapshot_diff
from library.algorithms.wallace.proposer import (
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
from library.algorithms.wallace.proposer.rails import (
    AgentLog,
    AgentLogRail,
    CompactionRail,
    FinalTurnRail,
    ResearchCapRail,
    WallaceAnomalyRail,
)
from library.algorithms.wallace.proposer.react import build_react_agent, release_rails, teardown_tools
from library.algorithms.wallace.proposer.subagent import (
    RESEARCH_SUBAGENT_NAME,
    TASK_TOOL,
    ResearchSubagentConfig,
    ResearchTaskTool,
    build_research_subagent,
    build_research_tools,
    query_history_text,
    read_snapshot_files,
)
from library.algorithms.wallace.proposer.subagent_prompt import (
    BRIEFING_SUMMARY_NOTE,
    HARNESS_TOOL,
    PARENT_HARNESS_LEFT_OUT,
    RESEARCH_DESCRIPTION,
    proposer_knowledge,
)
from library.algorithms.wallace.proposer.system_prompts import agent_prompt
from library.algorithms.wallace.surfaces import (
    CODE_SURFACES,
    LAYOUTS,
    SURFACE_NAMES,
    HarnessSurfaces,
    SurfaceError,
    package_files,
    read_surfaces,
)

RECORD_ARTIFACT = "wallace-record"
_MAX_PASSED_PER_TASK = 2
_MAX_BACKGROUND_DIGESTS = 12


def _read_workspace_files(candidate: CandidateWorkspace) -> dict[str, bytes]:
    return {path: candidate.read_bytes(path) for path in candidate.list_paths()}


def _item_passed(item: Mapping[str, Any]) -> bool | None:
    if item.get("status") != "graded" and item.get("score_source") != "failure":
        return None
    scores = item.get("scores")
    if isinstance(scores, Mapping) and scores:
        first_val = next(iter(scores.values()))
        if isinstance(first_val, bool):
            return first_val
        if isinstance(first_val, (int, float)):
            return bool(first_val >= 1.0)
    feedback = item.get("public_feedback")
    if isinstance(feedback, Mapping):
        for key in ("resolved", "passed"):
            if isinstance(feedback.get(key), bool):
                return bool(feedback.get(key))
    return None


def _load_execution_artifacts(history_query: Any, evaluation_id: str, task_id: str, repetition: int) -> dict[str, str]:
    raw_names = query_history_text(
        history_query,
        {"kind": "execution_artifacts", "evaluation_id": evaluation_id, "task_id": task_id, "repetition": repetition},
    )
    if not raw_names:
        return {}
    try:
        names = json.loads(raw_names)
    except ValueError:
        return {}
    if not isinstance(names, list):
        return {}
    artifacts: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str):
            continue
        content = query_history_text(
            history_query,
            {
                "kind": "execution_artifacts",
                "evaluation_id": evaluation_id,
                "task_id": task_id,
                "repetition": repetition,
                "name": name,
            },
        )
        if content is not None:
            artifacts[name] = content
    return artifacts


def _collect_node_episodes(
    history_query: Any,
    eval_ids_by_task: Mapping[str, Sequence[str]],
    *,
    surfaces: HarnessSurfaces | None,
    log_rules: Sequence[LogRules],
    eval_cache: dict[str, dict[str, Any]],
) -> tuple[dict[str, CleanedRun], dict[str, list[tuple[str, CleanedRun]]], Wrapper]:
    """Collect one failed episode and up to 2 passed episodes per task via HistoryService."""
    failed_raw: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    passed_raw: dict[str, list[tuple[str, dict[str, Any], dict[str, str]]]] = {}
    statements: list[str] = []

    for task_id, eval_ids in eval_ids_by_task.items():
        for eval_id in eval_ids:
            report = eval_cache.get(eval_id)
            if report is None:
                raw_report = query_history_text(history_query, {"kind": "evaluation", "evaluation_id": eval_id})
                if not raw_report:
                    continue
                try:
                    parsed = json.loads(raw_report)
                except ValueError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                eval_cache[eval_id] = parsed
                report = parsed
            for item in report.get("items") or ():
                if not isinstance(item, Mapping) or item.get("task_id") != task_id:
                    continue
                verdict = _item_passed(item)
                if verdict is None:
                    continue
                rep = int(item.get("repetition") or 0)
                if verdict is False and task_id not in failed_raw:
                    arts = _load_execution_artifacts(history_query, eval_id, task_id, rep)
                    failed_raw[task_id] = (dict(item), arts)
                    stmt = _extract_statement_hint(item, arts)
                    if stmt:
                        statements.append(stmt)
                elif verdict is True:
                    bucket = passed_raw.setdefault(task_id, [])
                    if len(bucket) < _MAX_PASSED_PER_TASK:
                        arts = _load_execution_artifacts(history_query, eval_id, task_id, rep)
                        bucket.append((f"{eval_id}:r{rep}", dict(item), arts))

    wrapper = find_wrapper(statements) if len(statements) >= 2 else Wrapper()
    failed_runs: dict[str, CleanedRun] = {}
    for task_id, (item, arts) in failed_raw.items():
        failed_runs[task_id] = clean_corsi_episode(
            task_id=task_id,
            item=item,
            artifacts=arts,
            surfaces=surfaces,
            wrapper=wrapper,
            log_rules=log_rules,
        )
    passed_runs: dict[str, list[tuple[str, CleanedRun]]] = {}
    for task_id, entries in passed_raw.items():
        cleaned_list: list[tuple[str, CleanedRun]] = []
        for ep_id, item, arts in entries:
            cleaned_list.append(
                (
                    ep_id,
                    clean_corsi_episode(
                        task_id=task_id,
                        item=item,
                        artifacts=arts,
                        surfaces=surfaces,
                        wrapper=wrapper,
                        log_rules=log_rules,
                    ),
                )
            )
        if cleaned_list:
            passed_runs[task_id] = cleaned_list
    return failed_runs, passed_runs, wrapper


def _extract_statement_hint(item: Mapping[str, Any], artifacts: Mapping[str, str]) -> str:
    feedback = item.get("public_feedback")
    if isinstance(feedback, Mapping):
        for key in ("task_prompt", "prompt", "statement", "query"):
            val = feedback.get(key)
            if isinstance(val, str) and val.strip():
                return val
    for name in ("trace.json", "trajectory.json", "messages.json"):
        raw = artifacts.get(name)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else ())
        for msg in msgs or ():
            if isinstance(msg, dict) and msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content
    return ""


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
    """Native Co-RSI Wallace RSI proposer running ReActAgent, 5 rails, ResearchSubagent, and DigesterSwarm."""

    required_capabilities = ("model",)
    retry_safe = True

    @classmethod
    def normalize_config(cls, config: Mapping[str, Any], *, base_dir: Path | None = None) -> dict[str, Any]:
        _ = base_dir
        result = fields(
            dict(config),
            {
                "history_enabled": True,
                "history_max_queries": 512,
                "history_max_chars": 250_000,
                "surfaces": list(SURFACE_NAMES),
                "layout": "auto",
                "package_root": "",
                "resource_policy": "code",
                "benchmark_rules": ["swebench"],
                "max_iterations": 40,
                "warning_turns": 4,
                "max_research_calls": 12,
                "max_item_chars": 12_000,
                "max_skill_chars": 24_000,
                "max_diff_chars": 24_000,
                "max_prompt_chars": 120_000,
                "max_repair_rounds": 2,
                "repair_max_iterations": 8,
                "research_max_iterations": 16,
                "research_warning_turns": 3,
                "research_max_report_chars": 12_000,
                "research_max_briefing_chars": 48_000,
                "digester_max_calls": 8,
                "digester_summary_chars": 5_000,
                "max_transport_retries": 4,
                "max_background_digests": _MAX_BACKGROUND_DIGESTS,
            },
        )
        if not isinstance(result.get("history_enabled"), bool):
            raise ConfigurationError("history_enabled", "Expected a boolean")
        for key in (
            "history_max_queries",
            "history_max_chars",
            "max_iterations",
            "max_item_chars",
            "max_skill_chars",
            "max_diff_chars",
            "max_prompt_chars",
            "repair_max_iterations",
            "research_max_iterations",
            "research_max_report_chars",
            "research_max_briefing_chars",
            "digester_max_calls",
            "digester_summary_chars",
        ):
            integer(result.get(key), key, minimum=1)
        for key in (
            "warning_turns",
            "max_research_calls",
            "max_repair_rounds",
            "research_warning_turns",
            "max_transport_retries",
            "max_background_digests",
        ):
            integer(result.get(key), key, minimum=0)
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

    def optimize(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OptimizeContext,
    ) -> None:
        if ctx.model is None:
            raise ValueError("WallaceAgentProposer requires ctx.model capability")
        asyncio.run(self._optimize_async(candidate, diagnosis, ctx))

    async def _optimize_async(
        self,
        candidate: CandidateWorkspace,
        diagnosis: DiagnosisReport,
        ctx: OptimizeContext,
    ) -> None:
        _ = diagnosis
        inputs = dict(ctx.inputs) if isinstance(getattr(ctx, "inputs", None), Mapping) else {}
        before_files = _read_workspace_files(candidate)
        package_root = str(self.cfg.get("package_root") or "")
        configured_layout = str(self.cfg.get("layout") or "auto")
        parent_surfaces = read_surfaces(before_files, package_root=package_root, layout=configured_layout)
        layout = parent_surfaces.layout
        allowed_surfaces = tuple(self.cfg.get("surfaces") or SURFACE_NAMES)

        parent_node_id = str(inputs.get("wallace_parent_node_id") or "seed")
        candidate_id = str(inputs.get("wallace_candidate_id") or f"attempt-{uuid.uuid4().hex[:8]}")
        focus_tasks = [str(t) for t in (inputs.get("wallace_focus_tasks") or ())]
        all_tasks = [str(t) for t in (inputs.get("wallace_all_tasks") or focus_tasks)]
        parent_results = inputs.get("wallace_parent_results") or {}
        parent_eval_ids = inputs.get("wallace_parent_eval_ids") or {}
        placement_rules = inputs.get("wallace_placement_rules") or {}
        search_tree_text = str(inputs.get("wallace_search_tree") or "")
        lineage_entries = list(inputs.get("wallace_lineage") or ())
        db_sync = inputs.get("wallace_db_sync") if isinstance(inputs.get("wallace_db_sync"), Mapping) else {}

        model = BoundOpenJiuwenModel(ctx.model)
        chat = BoundChatModel(model)

        async def _metered_call(messages: list[dict[str, str]], *, stage: str = "wallace") -> str:
            return await call_chat_model(
                chat,
                messages,
                stage=stage,
                operation_name=stage,
                max_retries=int(self.cfg.get("max_transport_retries") or 0),
            )

        state_dir_raw = (ctx.config or {}).get("component_state_dir") if isinstance(ctx.config, Mapping) else None
        temp_ctx = None
        if state_dir_raw:
            state_dir = Path(str(state_dir_raw))
        else:
            temp_ctx = tempfile.TemporaryDirectory(prefix="wallace_state_")
            state_dir = Path(temp_ctx.name)

        draw_dir = state_dir / "draws" / candidate_id
        draw_dir.mkdir(parents=True, exist_ok=True)
        db = TaskDatabase(state_dir / "wallace_db")
        log_rules = load_log_rules(self.cfg.get("benchmark_rules") or ())
        record: dict[str, Any] = {"candidate_id": candidate_id, "parent_node_id": parent_node_id, "layout": layout}

        agent = None
        subagent = None
        try:
            if db_sync:
                await db.sync_from_payload(db_sync)

            swarm = DigesterSwarm(
                chat=lambda msgs: _metered_call(msgs, stage="digest"),
                db_conn=db,
                log_dir=state_dir / "digests",
                log_rules=log_rules,
                max_calls=int(self.cfg.get("digester_max_calls") or 8),
                summary_chars=int(self.cfg.get("digester_summary_chars") or 5_000),
            )
            eval_cache: dict[str, dict[str, Any]] = {}
            focus_digests, wrapper = await self._digest_parent_and_tree(
                swarm=swarm,
                db=db,
                history_query=ctx.history_query,
                parent_node_id=parent_node_id,
                parent_surfaces=parent_surfaces,
                parent_eval_ids=parent_eval_ids,
                focus_tasks=focus_tasks,
                db_sync=db_sync,
                log_rules=log_rules,
                eval_cache=eval_cache,
            )

            writer = NoteWriter(
                call=_metered_call,
                max_item_chars=int(self.cfg.get("max_item_chars") or 12_000),
                max_diff_chars=int(self.cfg.get("max_diff_chars") or 24_000),
                max_skill_chars=int(self.cfg.get("max_skill_chars") or 24_000),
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
            overview = await db.overview(parent_node_id, focus_tasks, ancestors=ancestors)
            surface_history_nodes = int(db_sync.get("surface_history_nodes") or 12)
            surface_history = await db.surface_history(allowed_surfaces, recent_nodes=surface_history_nodes)
            passed_episodes = await db.passed_episodes(parent_node_id)

            root_surfaces = self._read_lineage_root_surfaces(
                ctx.history_query, lineage_entries, package_root=package_root, layout=layout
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
                max_item_chars=int(self.cfg.get("max_item_chars") or 12_000),
                known_task_ids=all_tasks,
                package_root=package_root,
                layout=layout,
                resource_policy=str(self.cfg.get("resource_policy") or "code"),
                role="candidate",
                editable_predicate=(lambda p: access_fn(p) == "editable") if callable(access_fn) else None,
            )

            node_snapshots = {
                str(entry.get("node_id")): str(entry.get("snapshot_id"))
                for entry in (db_sync.get("nodes") or ())
                if entry.get("node_id") and entry.get("snapshot_id")
            }
            if inputs.get("wallace_parent_snapshot_id"):
                node_snapshots.setdefault(parent_node_id, str(inputs.get("wallace_parent_snapshot_id")))

            agent_log = AgentLog(draw_dir / "agent_log.jsonl")
            max_retries = int(self.cfg.get("max_transport_retries") or 0)
            research_tools = build_research_tools(
                db=db,
                node_snapshots=node_snapshots,
                history_query=ctx.history_query,
                package_root=package_root,
                layout=layout,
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
                max_iterations=int(self.cfg.get("research_max_iterations") or 16),
                warning_turns=int(self.cfg.get("research_warning_turns") or 3),
                max_report_chars=int(self.cfg.get("research_max_report_chars") or 12_000),
                max_briefing_chars=int(self.cfg.get("research_max_briefing_chars") or 48_000),
            )
            subagent = build_research_subagent(
                sub_cfg,
                node_id=parent_node_id,
                focus_task_ids=focus_tasks,
                tools=research_tools,
                briefing=briefing,
                proposer_knows=knows,
                database_layout=db.layouts,
                candidate_changes=editor.current_changes,
                rails=[WallaceAnomalyRail(max_retries), AgentLogRail(agent_log, RESEARCH_SUBAGENT_NAME)],
                search=agent_prompt.search_section(placement_rules, for_researcher=True),
            )

            task_desc = agent_prompt.TASK_TOOL_DESCRIPTION.format(
                researcher=RESEARCH_SUBAGENT_NAME,
                description=RESEARCH_DESCRIPTION,
                tools=", ".join(t.card.name for t in research_tools) or "none",
            )
            task_tool = ResearchTaskTool(
                {RESEARCH_SUBAGENT_NAME: lambda: subagent.spawn(model)},
                description=task_desc,
            )

            allow_code = any(surf in allowed_surfaces for surf in CODE_SURFACES)
            example_files = render_examples(allowed_surfaces, layout=layout) if allow_code else ""
            max_iterations = int(self.cfg.get("max_iterations") or 40)
            max_research = int(self.cfg.get("max_research_calls") or 12)
            sys_prompt = agent_prompt.agent_system_prompt(
                surfaces=allowed_surfaces,
                focus_task_ids=focus_tasks,
                max_item_chars=int(self.cfg.get("max_item_chars") or 12_000),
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

            main_tools: list[Any] = [*editor.tools(), task_tool]
            if allow_code:
                main_tools.append(lookup_tool())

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
                final_turn_rail,
                research_cap_rail,
                CompactionRail(),
                WallaceAnomalyRail(max_retries),
                AgentLogRail(agent_log, "main"),
            ]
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
            final_text = str(result.get("output") if isinstance(result, dict) else result or "").strip()
            summaries: list[dict[str, Any]] = [{"round": 0, "text": final_text}]

            # Post-run static checks + repair loop if needed
            max_repair = int(self.cfg.get("max_repair_rounds") or 0)
            repair_iters = int(self.cfg.get("repair_max_iterations") or 8)
            failures = package_checks(
                "candidate",
                editor.files,
                package_root=package_root,
                layout=layout,
                policy=str(self.cfg.get("resource_policy") or "code"),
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
                rep_text = str(rep_res.get("output") if isinstance(rep_res, dict) else rep_res or "").strip()
                summaries.append({"round": round_num, "text": rep_text})
                failures = package_checks(
                    "candidate",
                    editor.files,
                    package_root=package_root,
                    layout=layout,
                    policy=str(self.cfg.get("resource_policy") or "code"),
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
                await release_rails(agent)
                teardown_tools(agent)
            if subagent is not None:
                subagent.release()
            db.close()
            if temp_ctx is not None:
                temp_ctx.cleanup()

    async def _digest_parent_and_tree(
        self,
        *,
        swarm: DigesterSwarm,
        db: TaskDatabase,
        history_query: Any,
        parent_node_id: str,
        parent_surfaces: HarnessSurfaces,
        parent_eval_ids: Mapping[str, Sequence[str]],
        focus_tasks: Sequence[str],
        db_sync: Mapping[str, Any],
        log_rules: Sequence[LogRules],
        eval_cache: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, str], Wrapper]:
        if history_query is None:
            return {}, Wrapper()

        # 1. Digest parent's focus tasks (failed + up to 2 passed)
        parent_eval_subset = {t: parent_eval_ids.get(t, ()) for t in focus_tasks if parent_eval_ids.get(t)}
        failed_runs, passed_runs, wrapper = _collect_node_episodes(
            history_query,
            parent_eval_subset,
            surfaces=parent_surfaces,
            log_rules=log_rules,
            eval_cache=eval_cache,
        )
        focus_digests = await swarm.digest_episodes(
            node_id=parent_node_id,
            failed_runs=failed_runs,
            passed_runs=passed_runs,
        )

        # 2. Lazily digest other placed nodes (live & dead) for focus tasks not yet in proposer.db
        budget = int(self.cfg.get("max_background_digests") or 0)
        if budget <= 0:
            return focus_digests, wrapper
        focus_set = set(focus_tasks)
        digested_extra = 0
        for entry in db_sync.get("nodes") or ():
            if digested_extra >= budget:
                break
            nid = str(entry.get("node_id") or "")
            if not nid or nid == parent_node_id:
                continue
            own_eval_ids = entry.get("own_eval_ids")
            if not isinstance(own_eval_ids, Mapping):
                continue
            node_focus = set(entry.get("focus_tasks") or ()) | focus_set
            needed_evals: dict[str, Sequence[str]] = {}
            for tid in sorted(node_focus):
                eids = own_eval_ids.get(tid)
                if not eids:
                    continue
                if not await db.has_any_digest(nid, tid):
                    needed_evals[tid] = eids
                    digested_extra += 1
                    if digested_extra >= budget:
                        break
            if not needed_evals:
                continue
            n_failed, n_passed, _ = _collect_node_episodes(
                history_query,
                needed_evals,
                surfaces=None,
                log_rules=log_rules,
                eval_cache=eval_cache,
            )
            if n_failed or n_passed:
                await swarm.digest_episodes(node_id=nid, failed_runs=n_failed, passed_runs=n_passed)
        return focus_digests, wrapper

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
        files = read_snapshot_files(history_query, root_snapshot)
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
        db: TaskDatabase,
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
        max_skill = int(self.cfg.get("max_skill_chars") or 24_000)
        max_prompt = int(self.cfg.get("max_prompt_chars") or 120_000)
        max_briefing = int(self.cfg.get("research_max_briefing_chars") or 48_000)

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
        fixed_chars = len(parent_harness_sec.text) + len(parent_results_sec.text) + sum(
            len(sec.text) + 2 for sec in tail_sections
        )
        lineage_room = max(0, max_prompt - fixed_chars)
        trimmed_lineage, dropped = trim_lineage(lineage_secs, room=lineage_room)
        main_sections = [parent_harness_sec, parent_results_sec, *trimmed_lineage, *tail_sections]
        user_prompt = "\n\n".join(sec.text for sec in main_sections)

        # Build compact briefing for research subagents (summaries for long digests)
        briefing_digests: dict[str, str] = {}
        summary_notes: dict[str, str] = {}
        for tid in focus_tasks:
            raw_digest = str(focus_digests.get(tid) or "")
            summary = await db.get_summary(parent_node_id, tid)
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
        brief_lineage, _ = trim_lineage(trimmed_lineage, room=brief_room)
        briefing = "\n\n".join(sec.text for sec in (brief_harness, parent_results_sec, *brief_lineage, *briefing_tail))
        return user_prompt, briefing, dropped
