# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline scripted components for Wallace RSI end-to-end Co-RSI system tests (DeepAgent & LiteAgent)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from openjiuwen.core.foundation.llm import ToolCall

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.benchmark import prepare_benchmark
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark as BaseBenchmark
from tests.support.recipe_components import OfflineModel, Usage
from tests.support.recipe_components import Target as BaseTarget


def _serialize_messages(messages: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for msg in messages or ():
        if isinstance(msg, dict):
            rows.append(dict(msg))
        elif hasattr(msg, "model_dump"):
            rows.append(msg.model_dump(mode="json"))
        else:
            rows.append({"role": str(getattr(msg, "role", "")), "content": str(getattr(msg, "content", ""))})
    return rows


def recipe(config: dict[str, Any], tmp_path: Path, *, layout: str = "deepagent", max_attempts: int = 2) -> dict:
    """Merge shipped Wallace RSI recipe.yaml with an offline DeepAgent or LiteAgent seed package."""
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/wallace/recipe.yaml").read_text(encoding="utf-8"))
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"].update(
        {
            "gap": {"task_episodes": 2, "strictness": 0.8, "first_checkpoint": 0.25, "triage_tolerance": 0.5},
            "sampling": {"focus_split": 2.0, "max_focus_tasks": 2},
            "placement": {"require_gain": False, "blank_root_net_passes": 1, "blank_root_loss_budget": None},
            "proposal_concurrency": 1,
            "window_size": 1,
            "held_out_top_k": 3,
            "held_out_episodes": 1,
            "held_out_training_weight": 0.25,
            "digester_concurrency": 4,
            "stall_draw_limit": 4,
        }
    )
    config["orchestrator"]["operators"]["diagnose"]["config"].update(
        {
            "layout": layout,
            "digester_concurrency": 4,
            "max_transport_retries": 1,
        }
    )
    opt_cfg = config["orchestrator"]["operators"]["optimize"]["config"]
    opt_cfg.update(
        {
            "layout": layout,
            "resource_policy": "declarative",
            "max_iterations": 8,
            "warning_turns": 2,
            "max_research_calls": 2,
            "research_max_iterations": 4,
            "research_warning_turns": 1,
            "max_transport_retries": 1,
        }
    )
    config["orchestrator"]["operators"]["filter"]["config"].update({"layout": layout, "resource_policy": "declarative"})
    config["loop"].update(max_attempts=max_attempts, max_retries=0, stage_timeout=180, total_timeout=600)
    config["loop"].setdefault("budget", {})["price_file"] = str(
        PROJECT / "corsi/substrate/model/model_prices.example.yaml"
    )
    config["evaluation"]["repetitions"] = 1

    seed_dir = tmp_path / "seed"
    if layout == "deepagent":
        (seed_dir / "prompt_sections").mkdir(parents=True, exist_ok=True)
        manifest = {
            "id": "wallace-e2e-pkg",
            "name": "wallace-e2e-pkg",
            "version": "1.0.0",
            "package_type": "plugin",
            "prompt_sections": [{"file": "prompt_sections/base.md", "priority": 20}],
            "skills": [],
            "tools": [],
            "rails": [],
        }
        (seed_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (seed_dir / "prompt_sections/base.md").write_text("Solve tasks carefully.\n", encoding="utf-8")
        include = ["manifest.json", "prompt_sections/**", "skills/**", "tools/**", "rails/**"]
        editable = ["manifest.json", "prompt_sections/**", "skills/**", "tools/**", "rails/**"]
    else:
        (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
        agent_cfg = {"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}
        (seed_dir / "agent.yaml").write_text(yaml.safe_dump(agent_cfg), encoding="utf-8")
        (seed_dir / "prompts/system.md").write_text("Solve LiteAgent tasks carefully.\n", encoding="utf-8")
        include = ["agent.yaml", "prompts/**", "skills/**", "tools/**", "rails/**"]
        editable = ["agent.yaml", "prompts/**", "skills/**", "tools/**", "rails/**"]

    config["target"]["include"] = include
    config["target"]["adapter"] = dict(module=__name__, name="WallaceTarget")
    config["evaluation"]["benchmark"].update(module=__name__, name="WallaceBinaryBenchmark")
    config["worker"]["client"] = dict(module=__name__, name="WallaceModel")
    config["scope"] = dict(editable=editable, readonly=[], no_access=[])
    return config


class WallaceBinaryBenchmark(BaseBenchmark):
    """Two Train tasks, one held-out Val task, and one sealed Test task with binary 0/1 scoring."""

    @classmethod
    def prepare(cls, config, context):
        private = context.write_json("private/answer.json", {"answer": 1})
        tasks = [
            dict(task_id="train-1", content_id="c-train-1", split="train", public_input={"prompt": "Fix train-1"}),
            dict(task_id="train-2", content_id="c-train-2", split="train", public_input={"prompt": "Fix train-2"}),
            dict(task_id="val-1", content_id="c-val-1", split="val", public_input={"prompt": "Fix val-1"}),
            dict(task_id="test-1", content_id="c-test-1", split="test", public_input={"prompt": "Fix test-1"}),
        ]
        return prepare_benchmark(cls, tasks, private=[private], grading={"answer": private})

    def grade(self, task, output, *, timeout):
        _ = timeout
        task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
        payload = output.get("payload") if isinstance(output, dict) else output
        passed = int(payload.get("passed", 0)) if isinstance(payload, dict) else int(bool(payload))
        trace = json.dumps(
            {
                "messages": [
                    {"role": "system", "content": "You are a coding agent."},
                    {"role": "user", "content": f"Task {task_id}: solve cleanly."},
                    {"role": "assistant", "content": "Passed!" if passed else "Failed without verification."},
                ]
            }
        )
        return dict(
            scores={"score": passed},
            public_feedback={
                "passed": bool(passed),
                "execution_artifacts": {
                    "trace.json": trace,
                    "test_log.txt": "1 passed" if passed else f"FAILED tests/test_{task_id}.py::test_case",
                },
            },
            artifacts=[],
        )


class WallaceTarget(BaseTarget):
    """Deterministic target whose pass rates improve as Wallace RSI adds prompt sections or LiteAgent tools."""

    def execute(self, snapshot_id, task, *, timeout):
        _ = timeout
        directory = Path(self.runtime["directory"])
        store = SnapshotStore(directory, FileRules(lambda _: True, "wallace-e2e"))
        loaded = store.load(snapshot_id).files
        files = {path: entry.content.decode("utf-8", errors="replace") for path, entry in loaded.items()}
        joined = "\n".join(files.values())
        task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
        has_fix_1 = "VERIFY_TRAIN_1" in joined or "check_json" in joined
        has_fix_2 = "VERIFY_TRAIN_2" in joined or "VERIFY_LITE_2" in joined
        if task_id == "train-1":
            passed = 1 if has_fix_1 else 0
        elif task_id == "train-2":
            passed = 1 if has_fix_2 else 0
        elif task_id == "val-1":
            passed = 1 if (has_fix_1 and has_fix_2) or has_fix_1 else 0
        else:
            passed = 1 if (has_fix_1 and has_fix_2) else 0
        return dict(
            status="completed",
            output={
                "passed": passed,
                "task_prompt": f"Task {task_id}: solve cleanly.",
                "answer": "Passed!" if passed else "Failed without verification.",
                "trace": [
                    {"type": "message", "message": {"role": "system", "content": "You are a coding agent."}},
                    {"type": "message", "message": {"role": "user", "content": f"Task {task_id}: solve cleanly."}},
                    {
                        "type": "message",
                        "message": {
                            "role": "assistant",
                            "content": "Passed!" if passed else "Failed without verification.",
                        },
                    },
                ],
            },
            elapsed=0.01,
        )


class WallaceModel(OfflineModel):
    """Scripted multi-turn model supporting Digester, Hypothesis, ResearchSubagent, Main Proposer, and Explanation."""

    async def invoke(self, *, messages, tools=None, **kwargs):
        _ = kwargs
        serialized = _serialize_messages(messages)
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(serialized, ensure_ascii=False) + "\n")

        sys_text = ""
        for msg in serialized:
            if msg.get("role") == "system":
                sys_text = str(msg.get("content") or "")
                break

        def _reply(content: str, tool_calls: list[ToolCall] | None = None) -> SimpleNamespace:
            return SimpleNamespace(
                content=content,
                tool_calls=tool_calls,
                reasoning_content=None,
                usage_metadata=Usage(),
                response_model="offline",
            )

        # 1. Digester cut / summary calls
        if not tools and ("Respond with ONE JSON object" in sys_text or "Reply with one JSON object" in sys_text):
            return _reply(json.dumps({"cuts": [], "actions": {}}))
        if not tools and (
            "Write a concise summary" in sys_text
            or "summarize one" in sys_text.lower()
            or "Summarize the agent episode" in sys_text
        ):
            return _reply("Agent failed without running targeted verification.")

        # 2. Hypothesis & Explanation calls
        if not tools and "Write the hypothesis about one node" in sys_text:
            return _reply(json.dumps({"claims": ["Agent skips verification on failing train tasks."]}))
        if not tools and "Write the explanation of the new node's change" in sys_text:
            return _reply(json.dumps({"explanation": "Added verification harness component for focus tasks."}))

        # 3. Research subagent turns
        if "You are a research subagent" in sys_text:
            has_tool_result = any(m.get("role") == "tool" for m in serialized)
            if not has_tool_result:
                return _reply(
                    "Querying proposer.db and seed harness.",
                    [
                        ToolCall(
                            id="sub_sql",
                            type="function",
                            name="query_research_database",
                            arguments=json.dumps({"sql": "SELECT nodeID, status FROM Nodes ORDER BY placed;"}),
                        ),
                        ToolCall(
                            id="sub_harness",
                            type="function",
                            name="read_node_harness",
                            arguments=json.dumps({"node_id": "seed"}),
                        ),
                    ],
                )
            return _reply("Database shows seed fails focus tasks; adding verification guidance should help.")

        # 4. Main proposer ReAct turns
        user_blob = "\n".join(str(m.get("content") or "") for m in serialized if m.get("role") == "user")
        tool_msgs = [str(m.get("content") or "") for m in serialized if m.get("role") == "tool"]
        is_liteagent = "literal list named TOOLS" in sys_text
        already_has_fix1 = "VERIFY_TRAIN_1" in user_blob or "check_json" in user_blob

        if not tool_msgs:
            if getattr(self, "_skip_first_edit", False) and "attempt-00000001" in user_blob:
                return _reply("No edit warranted on first attempt.")
            return _reply(
                "Consulting task_researcher first.",
                [
                    ToolCall(
                        id="call_research",
                        type="function",
                        name="task_tool",
                        arguments=json.dumps(
                            {
                                "subagent_type": "task_researcher",
                                "task_description": "Check Nodes status and seed harness items.",
                            }
                        ),
                    )
                ],
            )

        committed = any(msg.startswith("Committed d1") for msg in tool_msgs)
        drafted = any("d1" in msg and "passed all checks" in msg.lower() for msg in tool_msgs) or any(
            msg.startswith("Draft d1") for msg in tool_msgs
        )
        if not drafted and not committed:
            if not is_liteagent:
                sec_name = "added_by_proposer_fix_t2" if already_has_fix1 else "added_by_proposer_fix_t1"
                sec_text = (
                    "VERIFY_TRAIN_2: double-check all edge cases."
                    if already_has_fix1
                    else "VERIFY_TRAIN_1: run tests before answering."
                )
                args = {"surface": "prompt_section", "name": sec_name, "priority": 25, "text": sec_text}
            elif not already_has_fix1:
                tool_code = (
                    'TOOLS = [{"name": "check_json", "description": "Validate JSON", '
                    '"parameters": {"type": "object", "properties": {"text": {"type": "string"}}, '
                    '"required": ["text"]}}]\n'
                    "import json\n"
                    "async def check_json(args: dict, _invocation) -> str:\n"
                    '    json.loads(str(args.get("text", "")))\n'
                    '    return "ok"\n'
                )
                args = {"surface": "tool", "name": "json_check", "text": tool_code}
            else:
                args = {
                    "surface": "prompt_section",
                    "name": "system",
                    "text": "Solve LiteAgent tasks carefully. VERIFY_LITE_2: verify all answers.\n",
                }
            return _reply(
                "Drafting harness improvement.",
                [
                    ToolCall(
                        id="call_write",
                        type="function",
                        name="write_draft",
                        arguments=json.dumps(args),
                    )
                ],
            )

        if not committed:
            target_task = "train-2" if already_has_fix1 else "train-1"
            return _reply(
                "Committing draft d1.",
                [
                    ToolCall(
                        id="call_commit",
                        type="function",
                        name="commit_draft",
                        arguments=json.dumps(
                            {
                                "draft": "d1",
                                "explanation": f"Improve {target_task} via verified harness addition.",
                                "target_task_ids": [target_task],
                            }
                        ),
                    )
                ],
            )

        return _reply("Finished committing harness improvement.")


class NoChangeFirstWallaceModel(WallaceModel):
    """WallaceModel variant that returns zero edits on attempt-00000001, then edits normally."""

    _skip_first_edit = True


class NullPublicFeedbackBenchmark(WallaceBinaryBenchmark):
    """SearchQA-like benchmark that omits public_feedback (no execution_artifacts)."""

    def grade(self, task, output, *, timeout):
        _ = timeout
        payload = output.get("payload") if isinstance(output, dict) else output
        passed = int(payload.get("passed", 0)) if isinstance(payload, dict) else int(bool(payload))
        return dict(scores={"score": passed}, artifacts=[])


class LiteTraceTarget(WallaceTarget):
    """Target returning LiteAgent-shaped execute traces (task_prompt, answer, trace) with tool calls."""

    def execute(self, snapshot_id, task, *, timeout):
        base = super().execute(snapshot_id, task, timeout=timeout)
        passed = int(base["output"]["passed"])
        task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
        prompt = f"Answer briefly using context.\n\nContext:\nFact for {task_id}.\nQuestion:\nWhat solves {task_id}?"
        answer = f"exact-{task_id}" if passed else f"verbose wrong answer for {task_id}"
        trace = [
            {
                "type": "message",
                "agent_id": "liteagent",
                "message": {"role": "system", "content": "Solve LiteAgent tasks carefully."},
            },
            {"type": "message", "agent_id": "liteagent", "message": {"role": "user", "content": prompt}},
            {
                "type": "message",
                "agent_id": "liteagent",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": f"Thinking about {task_id} before reading skill.",
                    "tool_calls": [
                        {
                            "id": f"call-{task_id}",
                            "type": "function",
                            "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                        }
                    ],
                },
            },
            {
                "type": "message",
                "agent_id": "liteagent",
                "message": {"role": "tool", "tool_call_id": f"call-{task_id}", "content": "Check exact wording."},
            },
            {"type": "message", "agent_id": "liteagent", "message": {"role": "assistant", "content": answer}},
            {"type": "runtime_event", "agent_id": "liteagent", "record": {"kind": "run_end"}},
        ]
        return dict(
            status="completed",
            output={"passed": passed, "task_prompt": prompt, "answer": answer, "trace": trace},
            elapsed=0.01,
        )
