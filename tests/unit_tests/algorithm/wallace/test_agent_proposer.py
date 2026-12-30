# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests driving WallaceAgentProposer's real ReActAgent, 5 rails, and ResearchSubagent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall

from corsi.algorithm.wallace.lineage import EDITS_ARTIFACT, NOTES_ARTIFACT
from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
from corsi.algorithm.wallace.operators.optimize.wallace_proposer import (
    RECORD_ARTIFACT,
    WallaceAgentProposer,
)
from corsi.contracts.models import DiagnoseInput, EditTask, OperatorContext, ScopeView

pytestmark = pytest.mark.unit


class _InMemoryWorkspace:
    def __init__(self, files: dict[str, bytes], parent_id: str = "snap-seed") -> None:
        self._files = dict(files)
        self._parent_id = parent_id

    @property
    def parent_id(self) -> str:
        return self._parent_id

    def list_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._files))

    def access(self, path: str) -> str:
        return "editable"

    def read_bytes(self, path: str) -> bytes:
        return self._files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        self._files[path] = content

    def delete(self, path: str) -> None:
        self._files.pop(path, None)


class _FakeHistoryQuery:
    def __init__(
        self,
        *,
        snapshots: dict[str, dict[str, bytes]],
        evaluations: dict[str, dict[str, Any]],
        artifacts: dict[tuple[str, str, int], dict[str, str]],
    ) -> None:
        self._snapshots = snapshots
        self._evaluations = evaluations
        self._artifacts = artifacts

    def query(self, request: dict[str, Any]) -> dict[str, Any]:
        kind = request.get("kind")
        if kind == "snapshot_view":
            sid = str(request.get("snapshot_id") or "")
            files = self._snapshots.get(sid)
            if files is None:
                return {"error": "unknown snapshot"}
            if "path" in request:
                path = str(request.get("path"))
                if path not in files:
                    return {"error": "unknown path"}
                text = files[path].decode("utf-8", errors="replace")
            else:
                text = json.dumps(sorted(files))
            return {"kind": kind, "content": text, "total_chars": len(text), "next_offset": None}
        if kind == "evaluation":
            eid = str(request.get("evaluation_id") or "")
            report = self._evaluations.get(eid)
            if report is None:
                return {"error": "unknown evaluation"}
            text = json.dumps(report)
            return {"kind": kind, "content": text, "total_chars": len(text), "next_offset": None}
        if kind == "execution_artifacts":
            key = (
                str(request.get("evaluation_id") or ""),
                str(request.get("task_id") or ""),
                int(request.get("repetition") or 0),
            )
            arts = self._artifacts.get(key, {})
            if "name" in request:
                name = str(request.get("name"))
                if name not in arts:
                    return {"error": "unknown artifact"}
                text = arts[name]
            else:
                text = json.dumps(sorted(arts))
            return {"kind": kind, "content": text, "total_chars": len(text), "next_offset": None}
        return {"error": f"unsupported kind {kind}"}


class _ScriptedWallaceModel:
    """Routes single-turn digester/note calls and multi-turn main/subagent ReActAgent calls."""

    model_name = "scripted-wallace"

    def __init__(self, *, layout: str) -> None:
        self.layout = layout
        self.main_turn = 0
        self.sub_turn = 0
        self.research_cap_seen = False

    async def invoke(self, **kwargs: Any) -> AssistantMessage:
        messages = kwargs.get("messages") or []
        tools = kwargs.get("tools")
        sys_text = ""
        for msg in messages:
            role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            if role == "system":
                sys_text = str(content or "")
                break

        # 1. Digester cut/summary calls (no tools)
        if not tools and ("Respond with ONE JSON object" in sys_text or "Reply with one JSON object" in sys_text):
            return AssistantMessage(content=json.dumps({"cuts": [], "actions": {"S002": "run tests"}}))
        if not tools and (
            "Write a concise summary" in sys_text
            or "summarize one" in sys_text.lower()
            or "Summarize the agent episode" in sys_text
        ):
            return AssistantMessage(content="Episode failed on S002 after skipping test verification.")

        # 2. Hypothesis & Explanation calls
        if not tools and "Write the hypothesis about one node" in sys_text:
            return AssistantMessage(
                content=json.dumps({"claims": ["Agent skips running verification on t1 before answering."]})
            )
        if not tools and "Write the explanation of the new node's change" in sys_text:
            return AssistantMessage(
                content=json.dumps({"explanation": "Added verification harness item targeting t1."})
            )

        # 3. Research subagent ReAct turns
        if "You are a research subagent" in sys_text:
            self.sub_turn += 1
            if self.sub_turn == 1:
                return AssistantMessage(
                    content="Querying database and seed harness.",
                    tool_calls=[
                        ToolCall(
                            id="sub_sql_1",
                            type="function",
                            name="query_research_database",
                            arguments=json.dumps({"sql": "SELECT nodeID, status FROM Nodes ORDER BY placed;"}),
                        ),
                        ToolCall(
                            id="sub_h_1",
                            type="function",
                            name="read_node_harness",
                            arguments=json.dumps({"node_id": "seed", "surface": "prompt_section", "name": "base"}),
                        ),
                    ],
                )
            return AssistantMessage(
                content="Report: dead node attempt-00000001 failed on t1; seed prompt base lacks explicit verification."
            )

        # 4. Main proposer ReAct turns
        self.main_turn += 1
        # Check if previous tool message showed ResearchCapRail refusal
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
            if "you have sent all 1 research subagents" in str(content):
                self.research_cap_seen = True

        if self.layout == "liteagent_research":
            if self.main_turn == 1:
                return AssistantMessage(
                    content="Delegating research on t1.",
                    tool_calls=[
                        ToolCall(
                            id="call_research_1",
                            type="function",
                            name="task_tool",
                            arguments=json.dumps(
                                {
                                    "subagent_type": "task_researcher",
                                    "task_description": "Check Nodes status and seed base prompt for t1.",
                                }
                            ),
                        )
                    ],
                )
            if self.main_turn == 2:
                return AssistantMessage(
                    content="Drafting new prompt section and testing lookup_api + research cap.",
                    tool_calls=[
                        ToolCall(
                            id="call_lookup",
                            type="function",
                            name="lookup_api",
                            arguments=json.dumps({"name": "AgentRail"}),
                        ),
                        ToolCall(
                            id="call_research_2_capped",
                            type="function",
                            name="task_tool",
                            arguments=json.dumps(
                                {
                                    "subagent_type": "task_researcher",
                                    "task_description": "Second call should be refused by ResearchCapRail.",
                                }
                            ),
                        ),
                        ToolCall(
                            id="call_write",
                            type="function",
                            name="write_draft",
                            arguments=json.dumps(
                                {
                                    "surface": "prompt_section",
                                    "name": "added_by_proposer_verify",
                                    "priority": 25,
                                    "text": "Always run the targeted test suite before finishing.",
                                }
                            ),
                        ),
                    ],
                )
            if self.main_turn == 3:
                return AssistantMessage(
                    content="Committing draft d1.",
                    tool_calls=[
                        ToolCall(
                            id="call_commit",
                            type="function",
                            name="commit_draft",
                            arguments=json.dumps(
                                {
                                    "draft": "d1",
                                    "explanation": "Add test verification habit to fix t1 failure.",
                                    "target_task_ids": ["t1"],
                                }
                            ),
                        )
                    ],
                )
            return AssistantMessage(content="Committed added_by_proposer_verify targeting t1.")

        # LiteAgent flow: draft and commit a valid LiteAgent tool module
        if self.main_turn == 1:
            tool_code = (
                'TOOLS = [{"name": "check_json", "description": "Check JSON", '
                '"parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]\n'
                "import json\n"
                "async def check_json(args: dict, _invocation) -> str:\n"
                '    json.loads(str(args.get("text", "")))\n'
                '    return "ok"\n'
            )
            return AssistantMessage(
                content="Drafting LiteAgent JSON check tool.",
                tool_calls=[
                    ToolCall(
                        id="lite_write",
                        type="function",
                        name="write_draft",
                        arguments=json.dumps(
                            {
                                "surface": "tool",
                                "name": "json_check",
                                "text": tool_code,
                            }
                        ),
                    )
                ],
            )
        if self.main_turn == 2:
            return AssistantMessage(
                content="Committing LiteAgent tool draft d1.",
                tool_calls=[
                    ToolCall(
                        id="lite_commit",
                        type="function",
                        name="commit_draft",
                        arguments=json.dumps(
                            {
                                "draft": "d1",
                                "explanation": "Provide JSON validation tool for t1.",
                                "target_task_ids": ["t1"],
                            }
                        ),
                    )
                ],
            )
        return AssistantMessage(content="Committed LiteAgent json_check tool.")


def _make_history(seed_files: dict[str, bytes]) -> _FakeHistoryQuery:
    trace = json.dumps(
        {
            "messages": [
                {"role": "system", "content": "You are a helpful coding agent."},
                {"role": "user", "content": "Fix failing test t1."},
                {"role": "assistant", "content": "Done without running tests."},
            ]
        }
    )
    return _FakeHistoryQuery(
        snapshots={"snap-seed": seed_files},
        evaluations={
            "eval-seed-fail": {
                "evaluation_id": "eval-seed-fail",
                "snapshot_id": "snap-seed",
                "split": "train",
                "complete": True,
                "metrics": {"resolved": 0.0},
                "items": [{"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"resolved": 0}}],
            },
            "eval-seed-pass": {
                "evaluation_id": "eval-seed-pass",
                "snapshot_id": "snap-seed",
                "split": "train",
                "complete": True,
                "metrics": {"resolved": 1.0},
                "items": [{"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"resolved": 1}}],
            },
            "eval-dead-fail": {
                "evaluation_id": "eval-dead-fail",
                "snapshot_id": "snap-dead",
                "split": "train",
                "complete": True,
                "metrics": {"resolved": 0.0},
                "items": [{"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"resolved": 0}}],
            },
        },
        artifacts={
            ("eval-seed-fail", "t1", 0): {"trace.json": trace, "test_log.txt": "FAILED tests/test_t1.py::test_one"},
            ("eval-seed-pass", "t1", 0): {"trace.json": trace, "test_log.txt": "1 passed"},
            ("eval-dead-fail", "t1", 0): {"trace.json": trace, "test_log.txt": "FAILED tests/test_t1.py::test_one"},
        },
    )


def test_wallace_agent_proposer_liteagent_end_to_end(tmp_path: Path) -> None:
    seed_files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(
            "utf-8"
        ),
        "prompts/system.md": b"Solve tasks carefully.\n",
    }
    workspace = _InMemoryWorkspace(seed_files)
    model = _ScriptedWallaceModel(layout="liteagent_research")
    history = _make_history(seed_files)
    recorded: dict[str, Any] = {}

    # Step 1: WallaceDigester (sole writer) syncs tree state and digests seed + dead node episodes
    # using full Co-RSI operator_feedback item["calls"] trajectories.
    def _episode_item(passed: bool) -> dict[str, Any]:
        return {
            "task_id": "t1",
            "repetition": 0,
            "status": "graded",
            "scores": {"resolved": 1 if passed else 0},
            "calls": [
                {
                    "stage": "execute",
                    "status": "completed",
                    "result": {
                        "output": {
                            "task_prompt": "Fix failing test t1.",
                            "answer": "Passed." if passed else "Done without running tests.",
                            "trace": [
                                {"type": "message", "message": {"role": "system", "content": "Solve tasks carefully."}},
                                {"type": "message", "message": {"role": "user", "content": "Fix failing test t1."}},
                                {
                                    "type": "message",
                                    "message": {
                                        "role": "assistant",
                                        "content": "Passed." if passed else "Done without running tests.",
                                    },
                                },
                            ],
                        }
                    },
                }
            ],
        }

    diag_recorded: dict[str, Any] = {}
    digester = WallaceDigester(layout="liteagent", digester_concurrency=4, max_transport_retries=0)
    diag_state = tmp_path / "diagnose_state"
    diag_notes = {
        "wallace_parent_snapshot_id": "snap-seed",
        "wallace_primary_metric": "resolved",
        "wallace_node_files": {
            "seed": {k: v.decode("utf-8") for k, v in seed_files.items()},
            "attempt-00000001": {k: v.decode("utf-8") for k, v in seed_files.items()},
        },
        "wallace_db_sync": {
            "nodes": [
                {
                    "node_id": "seed",
                    "snapshot_id": "snap-seed",
                    "derived_from": None,
                    "dead": False,
                    "reason": "",
                    "placed": 0,
                    "focus_tasks": [],
                    "hypothesis": "",
                    "explanation": "",
                    "edits": [],
                    "own_counts": {"t1": {"passes": 1, "episodes": 4}},
                },
                {
                    "node_id": "attempt-00000001",
                    "snapshot_id": "snap-dead",
                    "derived_from": "seed",
                    "dead": True,
                    "reason": "blank_root_gate_no_gain_against_derived_from_node",
                    "placed": 1,
                    "focus_tasks": ["t1"],
                    "hypothesis": "Prior hyp",
                    "explanation": "Prior exp",
                    "edits": [],
                    "own_counts": {"t1": {"passes": 0, "episodes": 2}},
                },
            ],
        },
        "wallace_digest_batch": [
            {"node_id": "seed", "task_id": "t1", "passed_episode": "", "item": _episode_item(False)},
            {"node_id": "seed", "task_id": "t1", "passed_episode": "eval-seed-pass", "item": _episode_item(True)},
            {
                "node_id": "attempt-00000001",
                "task_id": "t1",
                "passed_episode": "",
                "item": _episode_item(False),
            },
        ],
    }
    diag_ctx = OperatorContext(
        call_id="digest-00000001:diagnose",
        config={"component_state_dir": str(diag_state)},
        record=lambda name, val: diag_recorded.__setitem__(name, val),
        llm=model,
    )
    diag_report = digester.run(
        DiagnoseInput(
            parent=ScopeView("snap-seed", seed_files),
            rollout={"snapshot_id": "snap-seed"},
            stage_notes=diag_notes,
        ),
        diag_ctx,
    )
    diag_payload = json.loads(diag_report.plan or "{}")
    assert len(diag_payload["succeeded"]) == 3
    assert diag_payload["failed"] == []
    assert "db_path" not in diag_payload
    assert not (diag_state / "wallace_db" / "proposer.db").exists()
    archived_digests = diag_recorded["wallace-digests"]["digests"]
    assert len(archived_digests) == 3

    # Step 2: WallaceAgentProposer populates an ephemeral :memory: DB from sync + archived digests.
    ctx = OperatorContext(
        call_id="attempt-00000002:optimize",
        config={"component_state_dir": str(tmp_path / "opt_state")},
        llm=model,
        state=history,
        record=lambda name, val: recorded.__setitem__(name, val),
    )

    proposer = WallaceAgentProposer(
        max_iterations=8,
        warning_turns=2,
        max_research_calls=1,
        research_max_iterations=4,
        resource_policy="declarative",
    )
    proposer.edit(
        workspace,
        EditTask(
            instruction="Fix t1",
            stage_notes={
                "wallace_draw": 2,
                "wallace_candidate_id": "attempt-00000002",
                "wallace_parent_node_id": "seed",
                "wallace_parent_snapshot_id": "snap-seed",
                "wallace_parent_results": {"t1": {"passes": 1, "episodes": 4}},
                "wallace_focus_tasks": ["t1"],
                "wallace_all_tasks": ["t1"],
                "wallace_placement_rules": {
                    "task_episodes": 4,
                    "pass_threshold": 3,
                    "gain_gap": 2,
                    "require_gain": False,
                    "net_passes": 2,
                    "loss_budget": None,
                },
                "wallace_search_tree": "blank-root\n└── seed [LIVE, 0/1] (PARENT)",
                "wallace_lineage": [],
                "wallace_db_sync": diag_notes["wallace_db_sync"],
                "wallace_digests": archived_digests,
                "wallace_node_snapshots": {"seed": "snap-seed", "attempt-00000001": "snap-dead"},
            },
        ),
        ctx,
    )

    # 1. Workspace mutated with new modular prompt section & compiled prompts/system.md
    assert "prompts/sections/added_by_proposer_verify.md" in workspace._files
    assert "Always run the targeted test suite before finishing." in workspace._files["prompts/system.md"].decode(
        "utf-8"
    )

    # 2. ResearchSubagent actually ran AND ResearchCapRail blocked the 2nd call
    assert model.sub_turn == 2
    assert model.research_cap_seen is True

    # 3. Notes, edits, and record artifacts persisted
    assert recorded[NOTES_ARTIFACT]["hypothesis"].startswith("- Agent skips running verification")
    assert "verification harness item" in recorded[NOTES_ARTIFACT]["explanation"]
    assert len(recorded[EDITS_ARTIFACT]) == 1
    assert recorded[RECORD_ARTIFACT]["research_calls"] == 1
    assert recorded[RECORD_ARTIFACT]["static_failures"] == []

    # 4. Archived digests contain failed & passed digests for seed + dead node, with zero proposer.db on disk
    failed_nodes = {row["node_id"] for row in archived_digests if not row["passed_episode"]}
    passed_nodes = {row["node_id"] for row in archived_digests if row["passed_episode"]}
    assert {"seed", "attempt-00000001"} <= failed_nodes
    assert "seed" in passed_nodes
    assert list(tmp_path.rglob("proposer.db")) == []

    # 5. agent_log.jsonl recorded both main and task_researcher events
    log_path = tmp_path / "opt_state/draws/attempt-00000002/agent_log.jsonl"
    entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    agents_seen = {e["agent"] for e in entries}
    assert {"main", "task_researcher"} <= agents_seen


def test_wallace_agent_proposer_liteagent_tool_commit(tmp_path: Path) -> None:
    seed_files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(
            "utf-8"
        ),
        "prompts/system.md": b"You are a LiteAgent solver.\n",
    }
    workspace = _InMemoryWorkspace(seed_files)
    model = _ScriptedWallaceModel(layout="liteagent")
    recorded: dict[str, Any] = {}

    ctx = OperatorContext(
        call_id="attempt-00000001:optimize",
        config={"component_state_dir": str(tmp_path / "state")},
        llm=model,
        state=None,
        record=lambda name, val: recorded.__setitem__(name, val),
    )

    proposer = WallaceAgentProposer(max_iterations=6, max_research_calls=1, layout="auto")
    proposer.edit(
        workspace,
        EditTask(
            instruction="Fix t1",
            stage_notes={
                "wallace_draw": 1,
                "wallace_candidate_id": "attempt-00000001",
                "wallace_parent_node_id": "seed",
                "wallace_parent_results": {"t1": {"passes": 0, "episodes": 4}},
                "wallace_focus_tasks": ["t1"],
                "wallace_all_tasks": ["t1"],
                "wallace_placement_rules": {"task_episodes": 4, "pass_threshold": 3, "gain_gap": 2, "net_passes": 2},
            },
        ),
        ctx,
    )

    assert "tools/json_check.py" in workspace._files
    cfg = yaml.safe_load(workspace._files["agent.yaml"].decode("utf-8"))
    assert "check_json" in cfg["tools"]
    assert recorded[RECORD_ARTIFACT]["layout"] == "liteagent"
    assert recorded[RECORD_ARTIFACT]["static_failures"] == []


def test_wallace_proposer_rails_direct_behavior(tmp_path: Path) -> None:
    import asyncio
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.rails import (
        AgentLog,
        AgentLogRail,
        CompactionRail,
        FinalTurnRail,
        ResearchCapRail,
        WallaceAnomalyRail,
    )

    # 1. FinalTurnRail counts down and strips tools on the final turn.
    final_rail = FinalTurnRail(3, "FINAL NOTE", warning_turns=1, warning="WARN SOON")
    added: list[Any] = []

    async def _add_messages(msg: Any) -> None:
        added.append(msg)

    extra: dict[str, Any] = {}
    for step in (1, 2, 3):  # test-lint: allow-loop
        ctx = SimpleNamespace(
            retry_attempt=0,
            extra=extra,
            context=SimpleNamespace(add_messages=_add_messages),
            inputs=SimpleNamespace(react_iteration=step, tools=[SimpleNamespace(name="write_draft")]),
        )
        asyncio.run(final_rail.before_model_call(ctx))
        if step < 3:
            assert ctx.inputs.tools is not None
        else:
            assert ctx.inputs.tools is None
    assert any("WARN SOON" in str(m.content) for m in added)
    assert any("FINAL NOTE" in str(m.content) for m in added)

    # 2. ResearchCapRail blocks calls past the cap.
    cap_rail = ResearchCapRail(1, task_tool="task_tool", refusal="Cap reached")
    tc1 = SimpleNamespace(id="tc-1")
    tc2 = SimpleNamespace(id="tc-2")
    cap_ctx_1 = SimpleNamespace(inputs=SimpleNamespace(tool_name="task_tool", tool_call=tc1), extra={})
    asyncio.run(cap_rail.before_tool_call(cap_ctx_1))
    assert not cap_ctx_1.extra.get("_skip_tool")
    cap_ctx_2 = SimpleNamespace(inputs=SimpleNamespace(tool_name="task_tool", tool_call=tc2), extra={})
    asyncio.run(cap_rail.before_tool_call(cap_ctx_2))
    assert cap_ctx_2.inputs.tool_result == "Cap reached"
    assert "Cap reached" in str(cap_ctx_2.inputs.tool_msg.content)

    # 3. CompactionRail instantiates, forks, and rebinds via public context/context_engine APIs only.
    comp_rail = CompactionRail()
    assert isinstance(comp_rail.fork_for_agent(), CompactionRail)
    ctx_rebinds: list[Any] = []
    engine_rebinds: list[Any] = []
    sentinel_llm = SimpleNamespace(model_config=object(), model_client_config=object())
    fake_cfg = object()
    comp_rail._bound_llm = sentinel_llm
    comp_rail._context_engine_config = fake_cfg
    comp_ctx = SimpleNamespace(
        context=SimpleNamespace(
            rebind_model=lambda cfg, *, model=None, model_config=None, model_client_config=None: (
                ctx_rebinds.append((cfg, model)) or True
            )
        ),
    )
    asyncio.run(comp_rail.before_model_call(comp_ctx))
    assert ctx_rebinds == [(fake_cfg, sentinel_llm)]
    comp_rail._context_engine = SimpleNamespace(
        rebind_context_model=lambda cfg, *, session_id=None, context_id=None, model=None, model_config=None, model_client_config=None: (
            engine_rebinds.append((cfg, session_id, context_id, model)) or 1
        )
    )
    engine_ctx = SimpleNamespace(
        context=SimpleNamespace(session_id=lambda: "s1", context_id=lambda: "c1"),
    )
    asyncio.run(comp_rail.before_model_call(engine_ctx))
    assert engine_rebinds == [(fake_cfg, "s1", "c1", sentinel_llm)]

    # 4. WallaceAnomalyRail retries transient errors with capped backoff and AgentLogRail writes JSONL.
    anom = WallaceAnomalyRail(max_retries=2, base_delay_seconds=1.0, max_delay_seconds=5.0)
    assert anom.fork_for_agent().transient_max_retries == 2
    delays: list[float] = []
    retry_ctx = SimpleNamespace(request_retry=lambda *, delay_seconds: delays.append(delay_seconds))
    anom._request_transient_retry(retry_ctx, SimpleNamespace(status_code=429, retry_after_seconds=None))
    anom._request_transient_retry(retry_ctx, SimpleNamespace(status_code=429, retry_after_seconds=None))
    anom._request_transient_retry(retry_ctx, SimpleNamespace(status_code=429, retry_after_seconds=None))
    assert delays == [1.0, 2.0]

    log_file = tmp_path / "rails.jsonl"
    log_rail = AgentLogRail(AgentLog(log_file), "main")
    log_ctx = SimpleNamespace(
        session=SimpleNamespace(get_session_id=lambda: "s1"),
        extra={},
        context=SimpleNamespace(iteration=1),
        inputs=SimpleNamespace(
            react_iteration=1,
            response=SimpleNamespace(content="hello", reasoning_content="", tool_calls=[]),
        ),
    )
    asyncio.run(log_rail.after_model_call(log_ctx))
    assert "hello" in log_file.read_text(encoding="utf-8")


def test_wallace_proposer_validation_error_surfacing_and_digester_failure_reporting(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    import logging

    from corsi.algorithm.wallace.proposer.rails import CompactionRail
    from corsi.algorithm.wallace.proposer.subagent import HistoryQueryError, query_history_text
    from corsi.substrate.configuration import ConfigurationError

    # 1. Repair rounds disabled (D-14 / F-32) and warning_turns < max_iterations (F-39).
    with pytest.raises(ConfigurationError, match="Unknown|max_repair_rounds|repair|Unsupported"):
        WallaceAgentProposer.normalize_config({"max_repair_rounds": 1}, base_dir=tmp_path)
    with pytest.raises(ConfigurationError, match="warning_turns"):
        WallaceAgentProposer.normalize_config({"max_iterations": 5, "warning_turns": 5}, base_dir=tmp_path)
    with pytest.raises(ConfigurationError, match="research_warning_turns"):
        WallaceAgentProposer.normalize_config(
            {"research_max_iterations": 3, "research_warning_turns": 3}, base_dir=tmp_path
        )

    # 2. HistoryQueryError surfaces HistoryService failures instead of returning None (F-35).
    err_history = _FakeHistoryQuery(snapshots={}, evaluations={}, artifacts={})
    with pytest.raises(HistoryQueryError, match="unknown snapshot"):
        query_history_text(err_history, {"kind": "snapshot_view", "snapshot_id": "missing"})

    # 3. CompactionRail.init() warns when context_processors is empty (F-56).
    comp_rail = CompactionRail()
    with caplog.at_level(logging.WARNING):
        comp_rail.init(type("_Agent", (), {"config": type("_Cfg", (), {"context_processors": []})()})())
    assert any("no context processors" in rec.message for rec in caplog.records)

    # 4. WallaceDigester reports failed episodes without poisoning proposer.db (F-20 / D-10).
    class _FailCutModel:
        model_name = "fail-cut"

        async def invoke(self, **kwargs: Any) -> AssistantMessage:
            raise RuntimeError("transient 503")

    fail_recorded: dict[str, Any] = {}
    digester = WallaceDigester(layout="liteagent", digester_concurrency=2, max_transport_retries=0)
    diag_ctx = OperatorContext(
        call_id="digest-00000001:diagnose",
        config={"component_state_dir": str(tmp_path / "diag_fail")},
        record=lambda name, val: fail_recorded.__setitem__(name, val),
        llm=_FailCutModel(),
    )
    report = digester.run(
        DiagnoseInput(
            parent=ScopeView("snap-seed", {}),
            rollout={"snapshot_id": "snap-seed"},
            stage_notes={
                "wallace_parent_snapshot_id": "snap-seed",
                "wallace_primary_metric": "resolved",
                "wallace_digest_batch": [
                    {
                        "node_id": "seed",
                        "task_id": "t1",
                        "passed_episode": "",
                        "item": {
                            "task_id": "t1",
                            "status": "graded",
                            "scores": {"resolved": 0},
                            "calls": [
                                {
                                    "stage": "execute",
                                    "result": {
                                        "output": {
                                            "trace": [
                                                {
                                                    "type": "message",
                                                    "message": {
                                                        "role": "assistant",
                                                        "content": "",
                                                        "tool_calls": [
                                                            {
                                                                "id": "c1",
                                                                "type": "function",
                                                                "function": {
                                                                    "name": "shell",
                                                                    "arguments": '{"command":"pytest"}',
                                                                },
                                                            }
                                                        ],
                                                    },
                                                },
                                                {
                                                    "type": "message",
                                                    "message": {
                                                        "role": "tool",
                                                        "tool_call_id": "c1",
                                                        "content": "fail",
                                                    },
                                                },
                                            ]
                                        }
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
        ),
        diag_ctx,
    )
    payload = json.loads(report.plan or "{}")
    assert payload["succeeded"] == []
    assert len(payload["failed"]) == 1 and payload["failed"][0]["task_id"] == "t1"
    assert fail_recorded["wallace-digests"]["digests"] == []
    assert not list((tmp_path / "diag_fail").rglob("proposer.db"))

    # 5. WallaceAgentProposer raises RuntimeError when ReActAgent returns result_type == "error" (F-31).
    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

    async def _fake_invoke_error(self, inputs, session=None):
        return {"result_type": "error", "output": "model crashed"}

    monkeypatch.setattr(ReActAgent, "invoke", _fake_invoke_error)
    seed_files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(
            "utf-8"
        ),
        "prompts/system.md": b"Solve.\n",
    }
    proposer = WallaceAgentProposer(max_iterations=4, warning_turns=1, max_research_calls=0, layout="liteagent")
    err_ctx = OperatorContext(
        call_id="attempt-00000001:optimize",
        config={"component_state_dir": str(tmp_path / "err_opt")},
        llm=_ScriptedWallaceModel(layout="liteagent"),
    )
    with pytest.raises(RuntimeError, match="model crashed"):
        proposer.edit(
            _InMemoryWorkspace(seed_files),
            EditTask(
                instruction="Fix",
                stage_notes={
                    "wallace_draw": 1,
                    "wallace_candidate_id": "attempt-00000001",
                    "wallace_parent_node_id": "seed",
                    "wallace_parent_results": {"t1": {"passes": 0, "episodes": 4}},
                    "wallace_focus_tasks": ["t1"],
                    "wallace_all_tasks": ["t1"],
                    "wallace_placement_rules": {
                        "task_episodes": 4,
                        "pass_threshold": 3,
                        "gain_gap": 2,
                        "net_passes": 2,
                    },
                },
            ),
            err_ctx,
        )


def test_compaction_rail_attaches_preset_processors_to_real_react_agent(caplog) -> None:
    import logging

    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    from corsi.algorithm.wallace.proposer.rails import CompactionRail

    agent = ReActAgent(AgentCard(id="wallace_compaction_test", name="wallace_compaction_test", description="test"))
    agent.configure(ReActAgentConfig(max_iterations=2, prompt_template=[{"role": "system", "content": "hi"}]))
    rail = CompactionRail()
    with caplog.at_level(logging.WARNING):
        rail.init(agent)
    assert agent.config.context_processors
    assert len(agent.config.context_processors) >= 1
    assert not any("has no context processors" in rec.message for rec in caplog.records)


def test_proposer_rail_and_subagent_propagate_budget_exhausted() -> None:
    import asyncio
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.rails import WallaceAnomalyRail
    from corsi.algorithm.wallace.proposer.subagent import ResearchTaskTool
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    rail = WallaceAnomalyRail(max_retries=2)
    retried = {"called": False}
    fake_ctx = SimpleNamespace(
        exception=BudgetExhausted("Observed run budget exhausted"),
        extra={},
        request_retry=lambda **_kw: retried.__setitem__("called", True),
    )
    asyncio.run(rail.on_model_exception(fake_ctx))
    assert retried["called"] is False

    async def _budget_spawn():
        raise BudgetExhausted("Observed run budget exhausted")

    tool = ResearchTaskTool(spawn={"task_researcher": _budget_spawn}, description="test")
    with pytest.raises(BudgetExhausted):
        asyncio.run(tool.invoke({"subagent_type": "task_researcher", "task_description": "check"}))


def test_wallace_imports_cleanly_without_openjiuwen_and_decouples_internals(tmp_path: Path) -> None:
    import asyncio
    import subprocess
    import sys
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.rails import CompactionRail

    # 1. model_client.py no longer hardcodes Wallace's private sentinel.
    mc_path = Path(__file__).resolve().parents[4] / "corsi/substrate/metering/model_client.py"
    assert "corsi-bound-model" not in mc_path.read_text(encoding="utf-8")

    # 2. CompactionRail takes explicit model, preserves it across fork_for_agent(), and only uses public rebind APIs.
    sentinel = SimpleNamespace(model_config=object(), model_client_config=object())
    other = object()
    rail = CompactionRail(model=sentinel)
    forked = rail.fork_for_agent()
    assert forked._bound_llm is sentinel
    assert rail.fork_for_agent(model=other)._bound_llm is other
    rail._context_engine_config = object()

    ctx_rebound: list[Any] = []
    pool_rebound: list[Any] = []
    private_rebound: list[Any] = []
    ctx = SimpleNamespace(
        agent=SimpleNamespace(
            _llm=other,
            context_engine=SimpleNamespace(
                _context_pool={
                    "other": SimpleNamespace(
                        _processors=[
                            SimpleNamespace(_model=None, rebind_model=lambda *, model=None: pool_rebound.append(model))
                        ]
                    )
                }
            ),
        ),
        context=SimpleNamespace(
            rebind_model=lambda cfg, *, model=None, model_config=None, model_client_config=None: (
                ctx_rebound.append(model) or True
            ),
            _processors=[
                SimpleNamespace(_model=None, rebind_model=lambda *, model=None: private_rebound.append(model) or True)
            ],
        ),
    )
    asyncio.run(rail.before_model_call(ctx))
    assert ctx_rebound == [sentinel]
    assert pool_rebound == []
    assert private_rebound == []

    # 3. Subprocess with openjiuwen blocked imports all Wallace modules cleanly and fails gracefully on use.
    script = """
import sys

class _Blocker:
    def find_spec(self, fullname, path, target=None):
        if fullname == "openjiuwen" or fullname.startswith("openjiuwen."):
            raise ModuleNotFoundError("blocked openjiuwen", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

import corsi.algorithm.wallace
import corsi.algorithm.wallace.orchestrator
import corsi.algorithm.wallace.edit_tools as et
import corsi.algorithm.wallace.operators.optimize.wallace_proposer
import corsi.algorithm.wallace.proposer
import corsi.algorithm.wallace.proposer.api_reference as ar
import corsi.algorithm.wallace.proposer.model_bridge as mb
import corsi.algorithm.wallace.proposer.rails as rails
import corsi.algorithm.wallace.proposer.react as react
import corsi.algorithm.wallace.proposer.subagent as subagent

for label, fn in (
    ("CompactionRail", lambda: rails.CompactionRail()),
    ("BoundOpenJiuwenModel", lambda: mb.BoundOpenJiuwenModel(object())),
    ("lookup_tool", lambda: ar.lookup_tool(layout="liteagent")),
    ("editor.tools", lambda: et.CandidateEditor(
        {"agent.yaml": b"prompts:\\n  system: prompts/system.md\\n", "prompts/system.md": b"hi\\n"},
        allowed_surfaces=("prompt_section",),
        layout="liteagent",
    ).tools()),
):
    try:
        fn()
    except ImportError as exc:
        assert "uv sync --extra openjiuwen" in str(exc), f"{label}: unexpected message {exc}"
    else:
        raise AssertionError(f"{label} did not raise ImportError without openjiuwen")
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_a2_standard_diagnose_contract_findings_and_single_owner_wrs(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace import orchestrator as orch_mod
    from corsi.algorithm.wallace import tree as tree_mod
    from corsi.algorithm.wallace.operators.select.wallace_wrs_selector import WallaceWRSSelector
    from corsi.algorithm.wallace.tree import Observation, SearchTree, Tally
    from corsi.contracts.validation import validate_diagnosis

    # 1. Standard DiagnoseOperator.diagnose(ScopeView, rollout, ctx) without wallace_digest_batch/wallace_node_files.
    cand_files = {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\ntools: []\nrails: []\n",
        "prompts/system.md": b"Solve concisely.\n",
    }
    rollout = {
        "snapshot_id": "snap-std",
        "split": "train",
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"resolved": 0},
                "public_feedback": {"output": "wrong", "reason": "bad answer"},
            }
        ],
    }
    recorded: dict[str, Any] = {}
    digester = WallaceDigester(layout="liteagent", digester_concurrency=1, max_transport_retries=0)
    report = digester.run(
        DiagnoseInput(
            parent=ScopeView("snap-std", cand_files),
            rollout=rollout,
            stage_notes={"wallace_primary_metric": "resolved"},
        ),
        OperatorContext(
            call_id="std:diagnose",
            config={"component_state_dir": str(tmp_path)},
            llm=_ScriptedWallaceModel(layout="liteagent"),
            record=lambda name, val: recorded.__setitem__(name, val),
        ),
    )
    validate_diagnosis(report, parent_id="snap-std", task_ids=("t1",))
    assert len(report.findings) == 1
    assert report.findings[0].task_ids == ("t1",)
    assert len(recorded["wallace-digests"]["digests"]) == 1

    # 2. _refill() with WallaceWRSSelector calls priorities() only once (inside the selector, not in orchestrator).
    calls = {"count": 0}
    orig_priorities = tree_mod.priorities
    import corsi.algorithm.wallace.operators.select.wallace_wrs_selector as sel_mod

    def _counting_priorities(*args, **kwargs):
        calls["count"] += 1
        return orig_priorities(*args, **kwargs)

    monkeypatch.setattr(tree_mod, "priorities", _counting_priorities)
    monkeypatch.setattr(sel_mod, "priorities", _counting_priorities)

    run = object.__new__(orch_mod._Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "resolved"
    run.options = {
        "proposal_concurrency": 1,
        "episode_budget": 0,
        "stall_draw_limit": 0,
        "digester_concurrency": 2,
        "search_tree_chars": 6000,
    }
    run.tree = SearchTree(("t1",))
    run.tree.plant_seed("snap-seed", {"t1": Observation(Tally(4, 0), ("e-seed-t1",))})
    run.search = SimpleNamespace(managed_key=lambda k: k)
    run.runtime = SimpleNamespace(
        max_attempts=5,
        stop_reason=lambda: None,
        config={"run_seed": 1},
        operators=SimpleNamespace(select=WallaceWRSSelector()),
        compute=lambda _k, op, *, request, **_kw: op.run(request, OperatorContext(call_id=_k, config={})),
        start=lambda *_a, **_kw: None,
        register_parent=lambda *_a, **_kw: None,
        evaluation_report=lambda eid: {"evaluation_id": eid, "snapshot_id": "snap-seed", "split": "train", "items": []},
        artifact=lambda call_key, name: (
            {
                "digests": [
                    {
                        "node_id": "seed",
                        "task_id": "t1",
                        "passed_episode": "",
                        "digest": "full digest",
                        "digest_summary": "seed failed t1 due to missing check",
                    }
                ]
            }
            if name == "wallace-digests"
            else None
        ),
    )
    run.state = {
        "attempts": {},
        "placements": {},
        "batches": {},
        "work": {},
        "episodes": 0,
        "stalled": 0,
        "digested": [],
        "digest_records": {},
        "digest_queue": [],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_seq": 0,
        "wrapper": {"prefix": [], "suffix": []},
    }
    run._refill()
    assert calls["count"] == 1

    # 3. _build_optimize_request populates EditTask.feedback from archived focus digests.
    dkey = orch_mod._digest_key("seed", "t1", "")
    run.state["digest_records"] = {dkey: "digest-00000001:diagnose"}
    req = run._build_optimize_request(
        "attempt-00000001",
        {"draw": 1, "base": "seed", "focus": ["t1"], "ref": "e-seed-t1"},
    )
    edit_task = req["task"]
    assert isinstance(edit_task, EditTask)
    assert len(edit_task.feedback) == 1
    assert "seed failed t1 due to missing check" in edit_task.feedback[0]
