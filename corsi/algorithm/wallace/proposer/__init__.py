# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI proposer core: model bridge, prompts, NoteWriter, API reference, rails, and subagents."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api_reference import API, EXAMPLES, LOOKUP_TOOL, lookup, lookup_tool, render_examples
    from .explanation import build_explanation_messages, parse_explanation, render_notes, render_summaries
    from .hypothesis import build_hypothesis_messages, parse_hypothesis
    from .model_bridge import (
        BoundChatModel,
        BoundOpenJiuwenModel,
        ChatCallable,
        call_chat_model,
        clip_marker,
        error_message,
        one_line,
        parse_reply_mapping,
    )
    from .notes import NoteWriter
    from .prompt import (
        NODE_PREFIX,
        ContextSection,
        format_result_count,
        render_change,
        render_harness,
        render_lineage_node,
        render_lineage_sections,
        render_results,
        render_skill,
        render_task_wrapper,
        result_line,
        trim_lineage,
    )
    from .rails import (
        AgentLog,
        AgentLogRail,
        CompactionRail,
        FinalTurnRail,
        ResearchCapRail,
        WallaceAnomalyRail,
        system_reminder,
    )
    from .react import LANGUAGE, build_react_agent, release_rails
    from .subagent import (
        RESEARCH_SUBAGENT_NAME,
        TASK_TOOL,
        CandidateChangesRail,
        ResearchSubagent,
        ResearchSubagentConfig,
        ResearchTaskTool,
        build_research_subagent,
        build_research_tools,
        query_history_text,
        read_node_harness,
        read_snapshot_files,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "API": (".api_reference", "API"),
    "EXAMPLES": (".api_reference", "EXAMPLES"),
    "LOOKUP_TOOL": (".api_reference", "LOOKUP_TOOL"),
    "lookup": (".api_reference", "lookup"),
    "lookup_tool": (".api_reference", "lookup_tool"),
    "render_examples": (".api_reference", "render_examples"),
    "build_explanation_messages": (".explanation", "build_explanation_messages"),
    "parse_explanation": (".explanation", "parse_explanation"),
    "render_notes": (".explanation", "render_notes"),
    "render_summaries": (".explanation", "render_summaries"),
    "build_hypothesis_messages": (".hypothesis", "build_hypothesis_messages"),
    "parse_hypothesis": (".hypothesis", "parse_hypothesis"),
    "BoundChatModel": (".model_bridge", "BoundChatModel"),
    "BoundOpenJiuwenModel": (".model_bridge", "BoundOpenJiuwenModel"),
    "ChatCallable": (".model_bridge", "ChatCallable"),
    "call_chat_model": (".model_bridge", "call_chat_model"),
    "clip_marker": (".model_bridge", "clip_marker"),
    "error_message": (".model_bridge", "error_message"),
    "one_line": (".model_bridge", "one_line"),
    "parse_reply_mapping": (".model_bridge", "parse_reply_mapping"),
    "NoteWriter": (".notes", "NoteWriter"),
    "NODE_PREFIX": (".prompt", "NODE_PREFIX"),
    "ContextSection": (".prompt", "ContextSection"),
    "format_result_count": (".prompt", "format_result_count"),
    "render_change": (".prompt", "render_change"),
    "render_harness": (".prompt", "render_harness"),
    "render_lineage_node": (".prompt", "render_lineage_node"),
    "render_lineage_sections": (".prompt", "render_lineage_sections"),
    "render_results": (".prompt", "render_results"),
    "render_skill": (".prompt", "render_skill"),
    "render_task_wrapper": (".prompt", "render_task_wrapper"),
    "result_line": (".prompt", "result_line"),
    "trim_lineage": (".prompt", "trim_lineage"),
    "AgentLog": (".rails", "AgentLog"),
    "AgentLogRail": (".rails", "AgentLogRail"),
    "CompactionRail": (".rails", "CompactionRail"),
    "FinalTurnRail": (".rails", "FinalTurnRail"),
    "ResearchCapRail": (".rails", "ResearchCapRail"),
    "WallaceAnomalyRail": (".rails", "WallaceAnomalyRail"),
    "system_reminder": (".rails", "system_reminder"),
    "LANGUAGE": (".react", "LANGUAGE"),
    "build_react_agent": (".react", "build_react_agent"),
    "release_rails": (".react", "release_rails"),
    "RESEARCH_SUBAGENT_NAME": (".subagent", "RESEARCH_SUBAGENT_NAME"),
    "TASK_TOOL": (".subagent", "TASK_TOOL"),
    "CandidateChangesRail": (".subagent", "CandidateChangesRail"),
    "ResearchSubagent": (".subagent", "ResearchSubagent"),
    "ResearchSubagentConfig": (".subagent", "ResearchSubagentConfig"),
    "ResearchTaskTool": (".subagent", "ResearchTaskTool"),
    "build_research_subagent": (".subagent", "build_research_subagent"),
    "build_research_tools": (".subagent", "build_research_tools"),
    "query_history_text": (".subagent", "query_history_text"),
    "read_node_harness": (".subagent", "read_node_harness"),
    "read_snapshot_files": (".subagent", "read_snapshot_files"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "API",
    "EXAMPLES",
    "LANGUAGE",
    "LOOKUP_TOOL",
    "NODE_PREFIX",
    "RESEARCH_SUBAGENT_NAME",
    "TASK_TOOL",
    "AgentLog",
    "AgentLogRail",
    "BoundChatModel",
    "BoundOpenJiuwenModel",
    "CandidateChangesRail",
    "ChatCallable",
    "CompactionRail",
    "ContextSection",
    "FinalTurnRail",
    "NoteWriter",
    "ResearchCapRail",
    "ResearchSubagent",
    "ResearchSubagentConfig",
    "ResearchTaskTool",
    "WallaceAnomalyRail",
    "build_explanation_messages",
    "build_hypothesis_messages",
    "build_react_agent",
    "build_research_subagent",
    "build_research_tools",
    "call_chat_model",
    "clip_marker",
    "error_message",
    "format_result_count",
    "lookup",
    "lookup_tool",
    "one_line",
    "parse_explanation",
    "parse_hypothesis",
    "parse_reply_mapping",
    "query_history_text",
    "read_node_harness",
    "read_snapshot_files",
    "release_rails",
    "render_change",
    "render_examples",
    "render_harness",
    "render_lineage_node",
    "render_lineage_sections",
    "render_notes",
    "render_results",
    "render_skill",
    "render_summaries",
    "render_task_wrapper",
    "result_line",
    "system_reminder",
    "trim_lineage",
]
