# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI proposer rails: FinalTurn, ResearchCap, Compaction, AnomalyRetry, and AgentLog.

Together with ``CandidateChangesRail`` in ``subagent.py``, these form all six Wallace proposer rails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from corsi.substrate.metering.llm_meter import BudgetExhausted

from .model_bridge import error_message, require_openjiuwen

try:
    from openjiuwen.core.common.logging import logger
    from openjiuwen.core.foundation.llm import ToolMessage, UserMessage
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail
    from openjiuwen.harness.rails.context_engineer import ContextProcessorRail
    from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail
except ImportError:
    logger = logging.getLogger(__name__)  # type: ignore[assignment]
    ToolMessage = None  # type: ignore[assignment,misc]
    UserMessage = None  # type: ignore[assignment,misc]
    AgentCallbackContext = Any  # type: ignore[assignment,misc]
    AgentRail = object  # type: ignore[assignment,misc]
    ContextProcessorRail = object  # type: ignore[assignment,misc]
    ModelAnomalyDetectionRail = object  # type: ignore[assignment,misc]


def _is_budget_exhausted(exc: BaseException | None) -> bool:
    cause = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, BudgetExhausted):
            return True
        cause = cause.__cause__ or getattr(cause, "cause", None) or cause.__context__
    return False


_TURN_KEY = "_wallace_model_turn"
_ITERATION_KEY = "_wallace_model_turn_iteration"
_SKIP_KEY = "_skip_tool_calls"

TURN_NOTE = "Turn {turn} of {max_iterations}."
COUNTDOWN_NOTE = "{turns_left} turns with tools left, this one included."
LAST_TOOL_TURN_NOTE = "This is your last turn with tools."

DEFAULT_BASE_DELAY_SECONDS = 2.0
DEFAULT_MAX_DELAY_SECONDS = 30.0


def system_reminder(text: str) -> str:
    """Wrap an internal harness turn reminder so context compaction ignores it as a user turn."""
    return f"<system-reminder>\n{text}\n</system-reminder>"


def _countdown_turn(max_iterations: int, warning_turns: int) -> int:
    return max(1, max_iterations - warning_turns) if warning_turns > 0 else 0


class FinalTurnRail(AgentRail):
    """Show 'Turn X of Y', count down the final ``warning_turns`` tool turns, and strip tools on the last turn."""

    def __init__(self, max_iterations: int, note: str, *, warning_turns: int = 0, warning: str = "") -> None:
        require_openjiuwen()
        super().__init__()
        self._max_iterations = max_iterations
        self._note = note
        self._countdown_turn = _countdown_turn(max_iterations, warning_turns)
        self._warning = warning

    def set_limits(self, max_iterations: int, *, warning_turns: int = 0, note: str | None = None) -> None:
        """Update turn limits for a subsequent run on the same session (e.g., repair round)."""
        self._max_iterations = max_iterations
        if note is not None:
            self._note = note
        self._countdown_turn = _countdown_turn(max_iterations, warning_turns)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        iteration = int(getattr(ctx.inputs, "react_iteration", 0) or 0)
        repeat = ctx.retry_attempt > 0 or (iteration > 0 and ctx.extra.get(_ITERATION_KEY) == iteration)
        if repeat:
            if int(ctx.extra.get(_TURN_KEY, 0)) >= self._max_iterations:
                ctx.inputs.tools = None
            return
        ctx.extra[_ITERATION_KEY] = iteration
        turn = int(ctx.extra.get(_TURN_KEY, 0)) + 1
        ctx.extra[_TURN_KEY] = turn
        turns_left = self._max_iterations - turn
        if turns_left <= 0:
            ctx.inputs.tools = None
            text = self._note
        elif self._countdown_turn and turn >= self._countdown_turn:
            text = COUNTDOWN_NOTE.format(turns_left=turns_left) if turns_left > 1 else LAST_TOOL_TURN_NOTE
            if turn == self._countdown_turn and self._warning:
                text = f"{text}\n{self._warning}"
        else:
            text = TURN_NOTE.format(turn=turn, max_iterations=self._max_iterations)
        await ctx.context.add_messages(UserMessage(content=system_reminder(text)))


class ResearchCapRail(AgentRail):
    """Allow at most ``max_calls`` invocations of ``task_tool`` per draw; refuse further calls."""

    def __init__(self, max_calls: int, *, task_tool: str, refusal: str) -> None:
        require_openjiuwen()
        super().__init__()
        self._max_calls = max_calls
        self._task_tool = task_tool
        self._refusal = refusal
        self.calls = 0

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        inputs = ctx.inputs
        if getattr(inputs, "tool_name", "") != self._task_tool:
            return
        if self.calls < self._max_calls:
            self.calls += 1
            return
        call = getattr(inputs, "tool_call", None)
        call_id = str(getattr(call, "id", "") or "")
        ctx.extra.setdefault(_SKIP_KEY, {})[call_id] = True
        inputs.tool_result = self._refusal
        inputs.tool_msg = ToolMessage(content=self._refusal, tool_call_id=call_id)


class _AsDeepAgent:
    """Expose a plain ``ReActAgent`` as its own ``react_agent`` so ``ContextProcessorRail`` can attach."""

    def __init__(self, agent: Any) -> None:
        object.__setattr__(self, "_agent", agent)

    @property
    def react_agent(self) -> Any:
        return self._agent

    def __getattr__(self, name: str) -> Any:
        return getattr(self._agent, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._agent, name, value)


class CompactionRail(ContextProcessorRail):
    """Preset openjiuwen context compaction chain adapted for plain ``ReActAgent`` instances."""

    def __init__(self, *, model: Any = None) -> None:
        require_openjiuwen()
        super().__init__(preset=True)
        self._bound_llm: Any = model
        self._context_engine: Any = None
        self._context_engine_config: Any = None

    def init(self, agent: Any) -> None:
        super().init(_AsDeepAgent(agent))
        self._context_engine = getattr(agent, "context_engine", None)
        self._context_engine_config = getattr(getattr(agent, "config", None), "context_engine_config", None)
        if not getattr(getattr(agent, "config", None), "context_processors", None):
            logger.warning(
                "[CompactionRail] agent %s has no context processors: its context will not be compacted",
                getattr(getattr(agent, "card", None), "name", "?"),
            )

    def _rebind_context_processors(self, context: Any) -> int:
        if context is None or self._bound_llm is None:
            return 0
        if self._context_engine_config is not None:
            model_config = getattr(self._bound_llm, "model_config", None)
            model_client_config = getattr(self._bound_llm, "model_client_config", None)
            ctx_rebind = getattr(context, "rebind_model", None)
            if callable(ctx_rebind):
                try:
                    return int(
                        bool(
                            ctx_rebind(
                                self._context_engine_config,
                                model=self._bound_llm,
                                model_config=model_config,
                                model_client_config=model_client_config,
                            )
                        )
                    )
                except Exception as exc:
                    logger.warning("[CompactionRail] context.rebind_model failed: %s", error_message(exc))
                    return 0
            engine_rebind = getattr(self._context_engine, "rebind_context_model", None)
            if callable(engine_rebind):
                sid_fn = getattr(context, "session_id", None)
                cid_fn = getattr(context, "context_id", None)
                try:
                    return int(
                        engine_rebind(
                            self._context_engine_config,
                            session_id=sid_fn() if callable(sid_fn) else None,
                            context_id=cid_fn() if callable(cid_fn) else None,
                            model=self._bound_llm,
                            model_config=model_config,
                            model_client_config=model_client_config,
                        )
                    )
                except Exception as exc:
                    logger.warning(
                        "[CompactionRail] context_engine.rebind_context_model failed: %s", error_message(exc)
                    )
                    return 0
        return 0

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        self._rebind_context_processors(ctx.context)

    def uninit(self, agent: Any) -> None:
        try:
            super().uninit(_AsDeepAgent(agent))
        except Exception:
            return

    def fork_for_agent(self, *, model: Any = None) -> CompactionRail:
        return type(self)(model=self._bound_llm if model is None else model)


class WallaceAnomalyRail(ModelAnomalyDetectionRail):
    """``ModelAnomalyDetectionRail`` with a per-run retry budget and capped exponential backoff."""

    def __init__(
        self,
        max_retries: int,
        *,
        base_delay_seconds: float = DEFAULT_BASE_DELAY_SECONDS,
        max_delay_seconds: float = DEFAULT_MAX_DELAY_SECONDS,
    ) -> None:
        require_openjiuwen()
        super().__init__(transient_max_retries=max_retries, transient_base_delay_seconds=base_delay_seconds)
        self.max_delay_seconds = max(base_delay_seconds, max_delay_seconds)

    def fork_for_agent(self) -> WallaceAnomalyRail:
        return WallaceAnomalyRail(
            self.transient_max_retries,
            base_delay_seconds=self.transient_base_delay_seconds,
            max_delay_seconds=self.max_delay_seconds,
        )

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        if _is_budget_exhausted(ctx.exception):
            return
        await super().on_model_exception(ctx)

    def _request_transient_retry(self, ctx: AgentCallbackContext, decision: Any) -> None:
        current = self.transient_retry_count
        if current >= self.transient_max_retries:
            self.transient_retry_count = 0
            return
        if decision.retry_after_seconds is not None:
            delay = decision.retry_after_seconds
        else:
            delay = min(self.max_delay_seconds, self.transient_base_delay_seconds * (2**current))
        self.transient_retry_count = current + 1
        logger.warning(
            "[WallaceAnomalyRail] retrying model call after transient provider failure status=%s (%d/%d) "
            "after %.2fs backoff",
            decision.status_code if decision.status_code is not None else "none",
            current + 1,
            self.transient_max_retries,
            delay,
        )
        ctx.request_retry(delay_seconds=delay)


class BudgetAbortRail(AgentRail):
    """Immediately force-finish the ReAct loop when a tool/subagent hits BudgetExhausted."""

    priority = 100

    def __init__(self, budget_abort: list[BaseException]) -> None:
        require_openjiuwen()
        super().__init__()
        self._budget_abort = budget_abort

    def _abort_if_exhausted(self, ctx: AgentCallbackContext) -> None:
        if not self._budget_abort:
            return
        exc = self._budget_abort[0]
        ctx.request_force_finish({"output": str(exc), "result_type": "error"})

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        self._abort_if_exhausted(ctx)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        self._abort_if_exhausted(ctx)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        self._abort_if_exhausted(ctx)

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        self._abort_if_exhausted(ctx)


class AgentLog:
    """Thread-safe JSONL trace writer shared across main agent and research subagents."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, entry: dict[str, Any]) -> None:
        line = json.dumps({"time": round(time.time(), 3), **entry}, ensure_ascii=False, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")


class AgentLogRail(AgentRail):
    """Record every model reply, tool call, and exception to ``AgentLog`` at lowest priority."""

    priority = 1

    def __init__(self, log: AgentLog, agent: str) -> None:
        require_openjiuwen()
        super().__init__()
        self._log = log
        self._agent = agent

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        response = getattr(ctx.inputs, "response", None)
        if response is None:
            return
        calls = [
            {"name": getattr(call, "name", ""), "arguments": getattr(call, "arguments", "")}
            for call in (getattr(response, "tool_calls", None) or [])
        ]
        await self._write(
            ctx,
            "model",
            text=_as_text(getattr(response, "content", "")),
            reasoning=_as_text(getattr(response, "reasoning_content", "")),
            tool_calls=calls,
        )

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        await self._write(ctx, "model_error", error=_format_error(ctx.exception), retry_attempt=ctx.retry_attempt)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        inputs = ctx.inputs
        message = getattr(inputs, "tool_msg", None)
        result = getattr(message, "content", None) if message is not None else None
        if result is None:
            result = getattr(inputs, "tool_result", None)
        await self._write(
            ctx,
            "tool",
            tool=getattr(inputs, "tool_name", ""),
            args=getattr(inputs, "tool_args", None),
            result=result,
        )

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        inputs = ctx.inputs
        await self._write(
            ctx,
            "tool_error",
            tool=getattr(inputs, "tool_name", ""),
            args=getattr(inputs, "tool_args", None),
            error=_format_error(ctx.exception),
        )

    async def _write(self, ctx: AgentCallbackContext, event: str, **fields: Any) -> None:
        session = ctx.session.get_session_id() if hasattr(ctx.session, "get_session_id") else None
        try:
            await asyncio.to_thread(
                self._log.append,
                {
                    "agent": self._agent,
                    "session": session,
                    "turn": getattr(ctx.inputs, "react_iteration", None),
                    "event": event,
                    **fields,
                },
            )
        except Exception:
            return


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _format_error(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    return f"{type(exc).__name__}: {error_message(exc)}"


__all__ = [
    "COUNTDOWN_NOTE",
    "DEFAULT_BASE_DELAY_SECONDS",
    "DEFAULT_MAX_DELAY_SECONDS",
    "LAST_TOOL_TURN_NOTE",
    "TURN_NOTE",
    "AgentLog",
    "AgentLogRail",
    "CompactionRail",
    "FinalTurnRail",
    "ResearchCapRail",
    "WallaceAnomalyRail",
    "system_reminder",
]
