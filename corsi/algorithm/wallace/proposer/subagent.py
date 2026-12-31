# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI ResearchSubagent, ResearchTaskTool, and StateView-backed read_node_harness."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from corsi.algorithm.wallace.digester.database import (
    _ANSWER_CHARS,
    _CELL_CHARS,
    _QUERY_ROWS,
    _QUERY_SECONDS,
    TaskDatabase,
)
from corsi.algorithm.wallace.surfaces import (
    CODE_SURFACES,
    SURFACE_NAMES,
    SurfaceError,
    package_files,
    read_surfaces,
)
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .model_bridge import BoundOpenJiuwenModel, clip_marker, error_message, require_openjiuwen
from .prompt import render_skill
from .rails import CompactionRail, FinalTurnRail, system_reminder
from .react import build_react_agent, release_rails
from .subagent_prompt import (
    CANDIDATE_CHANGE,
    CANDIDATE_CHANGES_HEADER,
    FINAL_TURN_NOTE,
    HARNESS_TOOL,
    HARNESS_TOOL_DESCRIPTION,
    HARNESS_TOOL_PARAMS,
    NO_CANDIDATE_CHANGES,
    QUERY_TOOL,
    QUERY_TOOL_DESCRIPTION,
    QUERY_TOOL_SQL,
    REMOVED_ITEM,
    RESEARCH_DESCRIPTION,
    TURN_LIMIT_WARNING,
    research_system_prompt,
)

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm import Model
    from openjiuwen.core.foundation.tool import Input, LocalFunction, Output, ToolCard
    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

try:
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.common.exception.errors import build_error
    from openjiuwen.core.common.logging import logger
    from openjiuwen.core.foundation.llm import UserMessage
    from openjiuwen.core.foundation.tool import Tool, tool
    from openjiuwen.core.foundation.tool import ToolCard as _ToolCard
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.rail.base import AgentRail
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard as _AgentCard
except ImportError:
    StatusCode = None  # type: ignore[assignment,misc]
    build_error = None  # type: ignore[assignment,misc]
    logger = logging.getLogger(__name__)  # type: ignore[assignment]
    UserMessage = None  # type: ignore[assignment,misc]
    Tool = object  # type: ignore[assignment,misc]
    _ToolCard = None  # type: ignore[assignment,misc]
    tool = None  # type: ignore[assignment,misc]
    Runner = None  # type: ignore[assignment,misc]
    AgentRail = object  # type: ignore[assignment,misc]
    _AgentCard = None  # type: ignore[assignment,misc]

RESEARCH_SUBAGENT_NAME = "task_researcher"
TASK_TOOL = "task_tool"
EMPTY_OUTPUT = "Subagent finished without output."
_TIMEOUT_SECONDS = 720.0
_TIMEOUT_ENV = "OPENJIUWEN_SUBAGENT_TASK_TIMEOUT_S"
_SHOWN_KEY = "_research_candidate_changes_shown"

CandidateChanges = Callable[[], list[tuple[str, str, str | None]]]
SpawnSubagent = Callable[[], Awaitable["ReActAgent"]]

_TASK_PARAMETERS = {
    "type": "object",
    "properties": {
        "subagent_type": {
            "type": "string",
            "description": (
                'Required subagent type; must exactly match a name from the "Available subagent types" list above. '
                "Do not use any name that is not listed there."
            ),
        },
        "task_description": {
            "type": "string",
            "description": "Required task description with full context for the subagent",
        },
    },
    "required": ["subagent_type", "task_description"],
}


class HistoryQueryError(RuntimeError):
    """Raised when reading snapshot state from Co-RSI fails."""


def query_history_text(history_query: Any, request: dict[str, Any], *, max_pages: int = 32) -> str | None:
    """Read paginated text from a legacy history-query adapter; raises ``HistoryQueryError`` on errors."""
    if history_query is None:
        return None
    chunks: list[str] = []
    offset = 0
    for _ in range(max_pages):
        payload = dict(request)
        if offset > 0:
            payload["offset"] = offset
        resp = history_query.query(payload)
        if not isinstance(resp, dict):
            raise HistoryQueryError(f"unexpected state query response: {type(resp).__name__}")
        if "error" in resp:
            err = str(resp.get("error") or "unknown error")
            logger.warning("[wallace.subagent] state query error (%s): %s", request.get("kind"), err)
            raise HistoryQueryError(err)
        chunks.append(str(resp.get("content") or ""))
        nxt = resp.get("next_offset")
        if nxt is None or int(nxt) <= offset:
            break
        offset = int(nxt)
    return "".join(chunks)


def read_snapshot_files(history_query: Any, snapshot_id: str) -> dict[str, bytes] | None:
    """Read all Scope-visible files of a recorded Train snapshot via RunState StateView."""
    if history_query is None:
        return None
    view_fn = getattr(history_query, "view", None)
    if callable(view_fn):
        try:
            scoped_view = view_fn(snapshot_id)
            return dict(scoped_view.files)
        except Exception as exc:
            raise HistoryQueryError(str(exc)) from exc
    raw_paths = query_history_text(history_query, {"kind": "snapshot_view", "snapshot_id": snapshot_id})
    if raw_paths is None:
        return None
    try:
        paths = json.loads(raw_paths)
    except ValueError:
        return None
    if not isinstance(paths, list):
        return None
    files: dict[str, bytes] = {}
    for rel in paths:
        if not isinstance(rel, str):
            continue
        text = query_history_text(history_query, {"kind": "snapshot_view", "snapshot_id": snapshot_id, "path": rel})
        if text is not None:
            files[rel] = text.encode("utf-8")
    return files


def read_node_harness(
    node_snapshots: Mapping[str, str],
    history_query: Any,
    node_id: str,
    *,
    surface: str = "",
    name: str = "",
    path: str = "",
    package_root: str = "",
    layout: str = "auto",
    cache: dict[str, dict[str, bytes]] | None = None,
) -> str:
    """Read one node's harness items through Co-RSI StateView (zero host filesystem access)."""
    if surface and surface not in SURFACE_NAMES:
        return f"No surface {surface!r}; the surfaces are: {', '.join(SURFACE_NAMES)}."
    snapshot_id = node_snapshots.get(node_id)
    if not snapshot_id:
        return f"No node {node_id!r} with a harness in the tree; a draw still being written or tested is not in it yet."
    files = cache.get(snapshot_id) if cache is not None else None
    if files is None:
        try:
            files = read_snapshot_files(history_query, snapshot_id)
        except HistoryQueryError as exc:
            return f"The harness of node {node_id!r} (snapshot {snapshot_id!r}) could not be read: {exc}"
        if files is None:
            return f"The harness of node {node_id!r} (snapshot {snapshot_id!r}) cannot be read from history."
        if cache is not None:
            cache[snapshot_id] = files
    try:
        scoped = package_files(files, package_root=package_root)
        surfaces = read_surfaces(scoped, layout=layout)
    except SurfaceError as exc:
        return f"The harness of node {node_id!r} cannot be read: {exc}"
    if not surface:
        return "\n".join(f"{one}: {', '.join(surfaces.names(one)) or '(none)'}" for one in SURFACE_NAMES)
    if not name:
        names = surfaces.names(surface)
        if not names:
            return f"Node {node_id} has no {surface}."
        return f"Node {node_id}'s {surface} items: {', '.join(names)}."
    try:
        if surface == "prompt_section":
            text = surfaces.section(name).text
        elif surface in CODE_SURFACES:
            text = surfaces.code_item(surface, name).text
        elif not path:
            text = render_skill(surfaces.skill(name))
        else:
            skill = surfaces.skill(name)
            if path in skill.files:
                text = skill.files.get(path, "")
            else:
                avail = ", ".join(skill.files)
                return f"Skill {name!r} of node {node_id} has no text file {path!r}; its text files are: {avail}."
    except KeyError as exc:
        return f"Not found in node {node_id}: {exc.args[0]}"
    return clip_marker(text, _ANSWER_CHARS)


def build_research_tools(
    *,
    db: TaskDatabase | None,
    node_snapshots: Mapping[str, str],
    history_query: Any,
    package_root: str = "",
    layout: str = "auto",
    max_queries: int | None = None,
    max_chars: int | None = None,
) -> list[LocalFunction]:
    """Create ``query_research_database`` and ``read_node_harness`` tools for research subagents."""
    require_openjiuwen()
    tools: list[LocalFunction] = []
    usage = {"queries": 0, "chars": 0}
    usage_lock = asyncio.Lock()

    async def _reserve_query() -> str | None:
        async with usage_lock:
            if max_queries is not None and usage["queries"] >= max_queries:
                return f"History query limit reached ({max_queries} queries); synthesize your findings now."
            if max_chars is not None and usage["chars"] >= max_chars:
                return f"History character budget exhausted ({max_chars} chars); synthesize your findings now."
            usage["queries"] += 1
            return None

    async def _charge_chars(text: str) -> str:
        if max_chars is None:
            return text
        async with usage_lock:
            remaining = max(0, max_chars - usage["chars"])
            if remaining <= 0:
                return f"History character budget exhausted ({max_chars} chars); synthesize your findings now."
            if len(text) > remaining:
                clipped = clip_marker(text, remaining)
                usage["chars"] = max_chars
                return clipped
            usage["chars"] += len(text)
            return text

    if db is not None:

        @tool(
            name=QUERY_TOOL,
            description=QUERY_TOOL_DESCRIPTION.format(
                max_rows=_QUERY_ROWS,
                cell_chars=_CELL_CHARS,
                answer_chars=_ANSWER_CHARS,
                query_seconds=_QUERY_SECONDS,
            ),
            input_params={
                "type": "object",
                "properties": {"sql": {"type": "string", "description": QUERY_TOOL_SQL}},
                "required": ["sql"],
            },
        )
        async def query_research_database(sql: str) -> str:
            denied = await _reserve_query()
            if denied is not None:
                return denied
            return await _charge_chars(await db.query(sql))

        tools.append(query_research_database)

    snapshot_cache: dict[str, dict[str, bytes]] = {}
    if history_query is not None and node_snapshots:

        @tool(
            name=HARNESS_TOOL,
            description=HARNESS_TOOL_DESCRIPTION.format(max_chars=_ANSWER_CHARS),
            input_params={
                "type": "object",
                "properties": {
                    key: {"type": "string", "description": desc} for key, desc in HARNESS_TOOL_PARAMS.items()
                },
                "required": ["node_id"],
            },
        )
        async def read_node_harness_tool(
            node_id: str,
            surface: str = "",
            name: str = "",
            path: str = "",
        ) -> str:
            denied = await _reserve_query()
            if denied is not None:
                return denied
            result = await asyncio.to_thread(
                read_node_harness,
                node_snapshots,
                history_query,
                node_id,
                surface=surface,
                name=name,
                path=path,
                package_root=package_root,
                layout=layout,
                cache=snapshot_cache,
            )
            return await _charge_chars(result)

        tools.append(read_node_harness_tool)
    return tools


@dataclass(frozen=True, slots=True)
class ResearchSubagentConfig:
    """Turn limits and briefing/report caps for research subagents (upstream Wallace defaults)."""

    max_iterations: int = 20
    warning_turns: int = 3
    max_report_chars: int = 4_000
    max_briefing_chars: int = 200_000


class CandidateChangesRail(AgentRail):
    """Inject the proposer's currently committed candidate changes before each subagent's first turn."""

    def __init__(self, changes: CandidateChanges) -> None:
        require_openjiuwen()
        super().__init__()
        self._changes = changes

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if ctx.extra.get(_SHOWN_KEY):
            return
        ctx.extra[_SHOWN_KEY] = True
        content = system_reminder(render_candidate_changes(self._changes()))
        await ctx.context.add_messages(UserMessage(content=content))


def render_candidate_changes(items: Sequence[tuple[str, str, str | None]]) -> str:
    """Format the proposer's committed changes so far for a subagent reminder."""
    blocks = [
        CANDIDATE_CHANGE.format(surface=surface, name=name, text=REMOVED_ITEM if text is None else text.strip())
        for surface, name, text in items
    ]
    return CANDIDATE_CHANGES_HEADER.format(changes="\n".join(blocks) if blocks else NO_CANDIDATE_CHANGES)


@dataclass(frozen=True)
class ResearchSubagent:
    """Configured factory for spawning one draw's ``task_researcher`` ReActAgents."""

    agent_card: AgentCard
    system_prompt: str
    tools: list[Tool | ToolCard]
    model: Model | BoundOpenJiuwenModel | None
    rails: list[AgentRail] = field(default_factory=list)
    max_iterations: int = 16

    async def spawn(self, default_model: Model | BoundOpenJiuwenModel) -> ReActAgent:
        effective_model = self.model or default_model
        rails = [
            rail.fork_for_agent(model=effective_model)
            if isinstance(rail, CompactionRail)
            else (rail.fork_for_agent() if callable(getattr(rail, "fork_for_agent", None)) else rail)
            for rail in self.rails
        ]
        return await build_react_agent(
            card=self.agent_card,
            model=effective_model,
            system_prompt=self.system_prompt,
            tools=self.tools,
            rails=rails,
            max_iterations=self.max_iterations,
        )

    def release(self) -> None:
        require_openjiuwen()
        for item in self.tools:
            card = getattr(item, "card", item)
            if not getattr(card, "stateless", True) and Runner.resource_mgr.get_tool(card.id) is not None:
                Runner.resource_mgr.remove_tool(card.id)


def build_research_subagent(
    config: ResearchSubagentConfig,
    *,
    node_id: str,
    focus_task_ids: Sequence[str],
    tools: Sequence[Tool | ToolCard],
    briefing: str = "",
    proposer_knows: str = "",
    database_layout: str = "",
    candidate_changes: CandidateChanges | None = None,
    rails: Sequence[AgentRail] = (),
    search: str = "",
    model: Model | BoundOpenJiuwenModel | None = None,
) -> ResearchSubagent:
    """Create the draw's ``ResearchSubagent`` definition."""
    require_openjiuwen()
    rail_list: list[AgentRail] = []
    if candidate_changes is not None:
        rail_list.append(CandidateChangesRail(candidate_changes))
    rail_list.append(
        FinalTurnRail(
            config.max_iterations,
            FINAL_TURN_NOTE,
            warning_turns=config.warning_turns,
            warning=TURN_LIMIT_WARNING,
        )
    )
    rail_list.append(CompactionRail(model=model))
    rail_list.extend(rails)
    return ResearchSubagent(
        agent_card=_AgentCard(name=RESEARCH_SUBAGENT_NAME, description=RESEARCH_DESCRIPTION),
        system_prompt=research_system_prompt(
            node_id=node_id,
            focus_task_ids=focus_task_ids,
            max_report_chars=config.max_report_chars,
            max_iterations=config.max_iterations,
            briefing=briefing,
            proposer_knows=proposer_knows,
            database_layout=database_layout,
            search=search,
        ),
        tools=list(tools),
        model=model,
        rails=rail_list,
        max_iterations=config.max_iterations,
    )


def _timeout_seconds() -> float:
    try:
        value = float(os.getenv(_TIMEOUT_ENV) or 0)
    except ValueError:
        value = 0.0
    return value if value > 0 else _TIMEOUT_SECONDS


def _failed(reason: str) -> Exception:
    require_openjiuwen()
    return build_error(StatusCode.TOOL_TASK_TOOL_INVOKED, reason=reason)


class ResearchTaskTool(Tool):
    """Main proposer's ``task_tool``: spawns one research subagent per call and returns its report."""

    def __init__(
        self,
        spawn: dict[str, SpawnSubagent],
        *,
        description: str,
        budget_abort: list[BudgetExhausted] | None = None,
    ) -> None:
        require_openjiuwen()
        super().__init__(
            _ToolCard(
                id=TASK_TOOL,
                name=TASK_TOOL,
                description=description,
                input_params=_TASK_PARAMETERS,
                properties={"resilience": {"timeout_s": _timeout_seconds()}},
            )
        )
        self._spawn = spawn
        self._budget_abort = budget_abort

    async def invoke(self, inputs: Input, **kwargs: Any) -> str:
        if not isinstance(inputs, dict):
            raise _failed(f"Invalid inputs type: {type(inputs)}")
        subagent_type = inputs.get("subagent_type")
        task = inputs.get("task_description")
        if not subagent_type or not task:
            raise _failed("Both 'subagent_type' and 'task_description' are required")
        subagent_type = str(subagent_type).strip()
        if subagent_type not in self._spawn:
            raise _failed(f"Subagent type '{subagent_type}' is not available through task_tool")

        parent = kwargs.get("session")
        parent_id = parent.get_session_id() if hasattr(parent, "get_session_id") else "session"
        session_id = f"{parent_id}_sub_{subagent_type}_{uuid.uuid4().hex[:8]}"
        logger.info("[ResearchTaskTool] sending subagent %s, session=%s", subagent_type, session_id)
        agent = None
        try:
            spawner = self._spawn.get(subagent_type)
            if spawner is None:
                raise _failed(f"Subagent type '{subagent_type}' is not available through task_tool")
            agent = await spawner()
            result = await agent.invoke({"query": task, "conversation_id": session_id})
        except BudgetExhausted as exc:
            if self._budget_abort is not None:
                self._budget_abort.append(exc)
            raise
        except Exception as exc:
            safe_err = error_message(exc)
            logger.error("[ResearchTaskTool] Subagent %s failed: %s", subagent_type, safe_err)
            raise _failed(f"Subagent {subagent_type} execution failed: {safe_err}") from exc
        finally:
            if agent is not None:
                await release_rails(agent)
        output = result.get("output") if isinstance(result, dict) else result
        if isinstance(result, dict) and result.get("result_type") == "error":
            raise _failed(f"Subagent {subagent_type} execution failed: {output or 'subagent failed'}")
        text = "" if output is None else str(output)
        return text or EMPTY_OUTPUT

    async def stream(self, inputs: Input, **kwargs: Any) -> Output:
        _ = (inputs, kwargs)
        raise _failed(f"{self.card.name} does not stream")
