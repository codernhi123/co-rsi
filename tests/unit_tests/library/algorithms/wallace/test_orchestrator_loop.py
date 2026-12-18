# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""End-to-end in-process integration tests for Wallace RSI Orchestrator + Digester + Proposer + Guard + Checkpoint."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, UsageMetadata

from corsi.contracts.interfaces import CandidateWorkspace, DiagnoseContext, OptimizeContext
from corsi.contracts.validation import validate_diagnosis
from corsi.substrate.evaluation.evaluator import operator_feedback
from corsi.substrate.metering.llm_meter import BudgetExhausted
from library.algorithms.wallace.checkpoint import CHECKPOINT
from library.algorithms.wallace.digester.database import TaskDatabase
from library.algorithms.wallace.operators.diagnose.wallace_digester import WallaceDigester
from library.algorithms.wallace.operators.filter.wallace_package_guard import WallacePackageGuard
from library.algorithms.wallace.operators.optimize.wallace_proposer import WallaceAgentProposer
from library.algorithms.wallace.orchestrator import Orchestrator
from library.algorithms.wallace.tree import BLANK_ROOT, SEED

pytestmark = pytest.mark.unit


def _liteagent_seed_files() -> dict[str, bytes]:
    return {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\n",
        "prompts/system.md": b"You are a concise solver. Answer the user carefully.\n",
    }


def _deepagent_seed_files() -> dict[str, bytes]:
    manifest = {
        "id": "wallace-e2e-deep",
        "name": "wallace-e2e-deep",
        "version": "1.0.0",
        "package_type": "plugin",
        "prompt_sections": [{"file": "prompt_sections/identity.md", "priority": 10}],
        "skills": [],
        "tools": [],
        "rails": [],
    }
    return {
        "manifest.json": (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
        "prompt_sections/identity.md": b"You are a DeepAgent solver.\n",
    }


def _make_liteagent_eval_report(
    eval_id: str,
    snapshot_id: str,
    split: str,
    task_id: str,
    verdict: bool | None,
    *,
    shell_output: str,
    answer: str,
) -> dict[str, Any]:
    """Build a realistic Co-RSI evaluation report with nested LiteAgent messages inside item['calls']."""
    if verdict is None:
        item = {
            "task_id": task_id,
            "status": "error",
            "score_source": "error",
            "scores": {},
            "calls": [],
        }
        return {
            "evaluation_id": eval_id,
            "snapshot_id": snapshot_id,
            "split": split,
            "complete": False,
            "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
            "items": [item],
        }
    exit_code = 0 if verdict else 1
    shell_payload = json.dumps({"exit_code": exit_code, "timed_out": False, "output": shell_output})
    trace = [
        {"type": "message", "message": {"role": "system", "content": "You are a concise solver."}},
        {"type": "message", "message": {"role": "user", "content": f"Solve task {task_id}\nFormat: ANSWER=<val>"}},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "reasoning_content": f"Testing solution for {task_id}.",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_shell_1",
                        "function": {"name": "shell", "arguments": json.dumps({"command": f"pytest -k {task_id}"})},
                    }
                ],
            },
        },
        {
            "type": "message",
            "message": {"role": "tool", "tool_call_id": "call_shell_1", "name": "shell", "content": shell_payload},
        },
        {"type": "message", "message": {"role": "assistant", "content": f"ANSWER={answer}"}},
    ]
    item = {
        "task_id": task_id,
        "status": "graded",
        "score_source": "grader",
        "scores": {"correct": 1 if verdict else 0},
        "public_feedback": {"execution_artifacts": {"should_be_stripped": "yes"}},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "task_prompt": f"Solve task {task_id}\nFormat: ANSWER=<val>",
                        "answer": f"ANSWER={answer}",
                        "trace": trace,
                        "error": None,
                    }
                },
            }
        ],
    }
    return {
        "evaluation_id": eval_id,
        "snapshot_id": snapshot_id,
        "split": split,
        "complete": True,
        "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
        "items": [item],
    }


class _MemoryWorkspace(CandidateWorkspace):
    """In-memory CandidateWorkspace tracking writes and deletes."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = dict(files)

    def list_paths(self) -> list[str]:
        return sorted(self._files)

    def read_bytes(self, path: str) -> bytes:
        return self._files[path]

    def write_bytes(self, path: str, data: bytes) -> None:
        self._files[path] = bytes(data)

    def delete(self, path: str) -> None:
        self._files.pop(path, None)

    def access(self, path: str) -> str:
        _ = path
        return "editable"

    @property
    def files(self) -> dict[str, bytes]:
        return dict(self._files)


class _InProcessHistoryQuery:
    """HistoryQuery serving Train snapshot_view payloads identically to Co-RSI's HistoryService."""

    def __init__(self, snapshots: dict[str, dict[str, bytes]]) -> None:
        self._snapshots = snapshots
        self.queries: list[dict[str, Any]] = []

    def query(self, request: dict[str, Any]) -> dict[str, Any]:
        self.queries.append(dict(request))
        if request.get("kind") != "snapshot_view":
            return {"error": f"unsupported kind: {request.get('kind')}"}
        snap = self._snapshots.get(str(request.get("snapshot_id") or ""))
        if snap is None:
            return {"error": f"unknown snapshot {request.get('snapshot_id')!r}"}
        path = request.get("path")
        if path is None:
            return {"content": json.dumps(sorted(snap)), "next_offset": None}
        raw = snap.get(str(path))
        if raw is None:
            return {"error": f"missing path {path!r}"}
        return {"content": raw.decode("utf-8", errors="replace"), "next_offset": None}


class _ScriptedBoundModel:
    """Deterministic metered BoundModel driving WallaceDigester, NoteWriter, Proposer ReActAgent, and ResearchSubagent."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]], *, digester_seen: list[str]) -> None:
        self._scripts = scripts
        self._digester_seen = digester_seen
        self._turn_idx: dict[str, int] = {}
        self.model = "scripted-wallace-model"
        self.client = SimpleNamespace(model=SimpleNamespace(model_config=SimpleNamespace(context_window=128_000)))
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, *, messages, tools=None, **kwargs):
        _ = kwargs
        serialized = [
            {
                "role": getattr(m, "role", None) or (m.get("role") if isinstance(m, dict) else ""),
                "content": str(getattr(m, "content", None) if not isinstance(m, dict) else m.get("content", "")),
            }
            for m in (messages if isinstance(messages, list) else [messages])
        ]
        self.calls.append({"messages": serialized, "tool_count": len(tools or ())})
        sys_text = serialized[0]["content"] if serialized else ""
        user_text = next((m["content"] for m in serialized if m["role"] == "user"), "")

        # 1. Digester summary or cut call
        if "condensed record" in sys_text or "digest" in sys_text.lower() and not tools:
            self._digester_seen.append(user_text)
            if "summary" in sys_text.lower() or "one line per turn" in sys_text.lower():
                return AssistantMessage(
                    content="⟦Task⟧ Solve failing task.\n⟦Agent⟧ Ran pytest (S002) and got AssertionError.\n⟦Judge⟧ Failed.",
                    usage_metadata=UsageMetadata(prompt_tokens=20, completion_tokens=15, total_tokens=35),
                )
            return AssistantMessage(
                content=json.dumps({"cuts": []}),
                usage_metadata=UsageMetadata(prompt_tokens=20, completion_tokens=5, total_tokens=25),
            )

        # 2. Hypothesis call
        if '"claims"' in sys_text:
            return AssistantMessage(
                content=json.dumps({"claims": ["Agent misses verification check before answering."]}),
                usage_metadata=UsageMetadata(prompt_tokens=15, completion_tokens=10, total_tokens=25),
            )

        # 3. Explanation call
        if '"explanation"' in sys_text and "Explain" in sys_text or "Write the explanation" in user_text:
            return AssistantMessage(
                content=json.dumps({"explanation": "Added verification guidance targeting the failing focus task."}),
                usage_metadata=UsageMetadata(prompt_tokens=15, completion_tokens=10, total_tokens=25),
            )

        # 4. Research subagent call
        if "You are a research subagent of a proposer" in sys_text:
            key = "researcher"
            step = self._turn_idx.get(key, 0)
            self._turn_idx[key] = step + 1
            if step == 0:
                return AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_sql_1",
                            type="function",
                            name="query_research_database",
                            arguments=json.dumps({"sql": "SELECT nodeID, status FROM Nodes ORDER BY nodeID;"}),
                        ),
                        ToolCall(
                            id="tc_harness_1",
                            type="function",
                            name="read_node_harness",
                            arguments=json.dumps({"node_id": "seed"}),
                        ),
                    ],
                    usage_metadata=UsageMetadata(prompt_tokens=30, completion_tokens=20, total_tokens=50),
                )
            return AssistantMessage(
                content="Research report: seed failed t1 with AssertionError; harness has only system prompt.",
                usage_metadata=UsageMetadata(prompt_tokens=30, completion_tokens=20, total_tokens=50),
            )

        # 5. Main proposer ReActAgent: dispatch per draw script (keyed by candidate script index)
        draw_key = self._scripts.get("_active_candidate", "default")
        steps = self._scripts.get(draw_key, [])
        idx = self._turn_idx.get(draw_key, 0)
        self._turn_idx[draw_key] = idx + 1
        if idx < len(steps):
            spec = steps[idx]
            tcalls = [
                ToolCall(
                    id=f"tc_{draw_key}_{idx}_{i}",
                    type="function",
                    name=tc["name"],
                    arguments=json.dumps(tc["arguments"]),
                )
                for i, tc in enumerate(spec.get("tool_calls", ()))
            ]
            return AssistantMessage(
                content=str(spec.get("content", "")),
                tool_calls=tcalls or None,
                usage_metadata=UsageMetadata(prompt_tokens=40, completion_tokens=20, total_tokens=60),
            )
        return AssistantMessage(
            content="Completed draw changes.",
            usage_metadata=UsageMetadata(prompt_tokens=20, completion_tokens=10, total_tokens=30),
        )


@dataclass
class _ManagedResult:
    key: str
    failed: bool = False
    value: Any = None


class _InProcessSearch:
    """In-process Co-RSI Search controller preserving managed keys, pending queue, and checkpointed state."""

    def __init__(
        self, runtime: _InProcessRuntime, initial: list[dict[str, Any]], *, restored_state: dict[str, Any] | None = None
    ) -> None:
        self._runtime = runtime
        self._queue: list[dict[str, Any]] = []
        self._managed_keys: dict[str, str] = {}
        self.state: dict[str, Any] | None = copy.deepcopy(restored_state) if restored_state is not None else None
        if restored_state is None:
            self._enqueue(initial)
        else:
            # On resume, re-queue any unfinished work recorded in restored state (just like Co-RSI search replay).
            self._queue.extend(self._runtime.resumed_requests)

    def _enqueue(self, requests: list[dict[str, Any]]) -> None:
        for req in requests:
            key = req["key"]
            self._managed_keys[key] = f"m:{key}"
            self._queue.append(req)

    @property
    def pending(self) -> bool:
        return bool(self._queue)

    def managed_key(self, key: str) -> str:
        return self._managed_keys[key]

    def wait_completed(self) -> list[_ManagedResult]:
        req = self._queue.pop(0)
        return [self._runtime.execute_request(req, self._managed_keys[req["key"]])]

    def commit(self, *, state: dict[str, Any], successors: list[dict[str, Any]]) -> None:
        self.state = copy.deepcopy(state)
        self._enqueue(successors)


class _InProcessRuntime:
    """In-process Co-RSI Runtime executing real WallaceDigester, WallaceAgentProposer, and WallacePackageGuard."""

    def __init__(
        self,
        *,
        tmp_path: Path,
        root_files: dict[str, bytes],
        train_tasks: tuple[str, ...],
        val_tasks: tuple[str, ...],
        score_fn,
        proposer_scripts: dict[str, list[dict[str, Any]]],
        max_attempts: int = 4,
        layout: str = "auto",
        interrupt_on_optimize: str | None = None,
        restored_state: dict[str, Any] | None = None,
        resumed_requests: list[dict[str, Any]] | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.root_snapshot_id = "snap-seed"
        self.max_attempts = max_attempts
        self.config = {"primary_metric": "correct", "evaluation_options": {"repetitions": 1}, "run_seed": 0}
        self.tasks = [
            *(SimpleNamespace(task_id=t, split="train") for t in train_tasks),
            *(SimpleNamespace(task_id=t, split="val") for t in val_tasks),
        ]
        self.snapshots: dict[str, dict[str, bytes]] = {self.root_snapshot_id: dict(root_files)}
        self.eval_reports: dict[str, dict[str, Any]] = {}
        self.artifacts: dict[tuple[str, str], Any] = {}
        self.records: dict[str, Any] = {}
        self.started_attempts: list[tuple[str, str]] = []
        self.committed_decisions: list[dict[str, Any]] = []
        self.finished_attempts: list[dict[str, Any]] = []
        self.checkpoints: list[tuple[str, int, Any]] = []
        self.eval_counts: dict[tuple[str, str], int] = {}
        self.digester_seen: list[str] = []
        self.proposer_scripts = proposer_scripts
        self.score_fn = score_fn
        self.interrupt_on_optimize = interrupt_on_optimize
        self.restored_state = restored_state
        self.resumed_requests = list(resumed_requests or ())
        self._snap_seq = 0
        self._stop_reason: str | None = None

        self.history_query = _InProcessHistoryQuery(self.snapshots)
        self.model = _ScriptedBoundModel(proposer_scripts, digester_seen=self.digester_seen)
        self.digester = WallaceDigester(layout=layout, digester_concurrency=4)
        self.proposer = WallaceAgentProposer(layout=layout, max_iterations=10, warning_turns=2, max_research_calls=4)
        self.guard = WallacePackageGuard(layout=layout)
        self.diagnose_state_dir = tmp_path / "component-state" / "diagnose" / "rev1"
        self.optimize_state_dir = tmp_path / "component-state" / "optimize" / "rev1"
        self.diagnose_state_dir.mkdir(parents=True, exist_ok=True)
        self.optimize_state_dir.mkdir(parents=True, exist_ok=True)
        self._results_by_key: dict[str, Any] = {}

    def stop_reason(self) -> str | None:
        return self._stop_reason

    def search(self, name: str, initial: list[dict[str, Any]], *, window_size: int = 1) -> _InProcessSearch:
        _ = (name, window_size)
        return _InProcessSearch(self, initial, restored_state=self.restored_state)

    def view(self, snapshot_id: str) -> SimpleNamespace:
        return SimpleNamespace(snapshot_id=snapshot_id, files=dict(self.snapshots[snapshot_id]))

    def evaluation_report(self, eval_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.eval_reports[eval_id])

    def context(self, attempt: str, *, baseline: dict[str, Any] | None = None) -> DiagnoseContext:
        _ = baseline
        return DiagnoseContext(call_id=attempt, config={}, inputs={})

    def start(self, attempt_id: str, *, parent: str) -> None:
        self.started_attempts.append((attempt_id, parent))

    def record_candidate(
        self,
        attempt_id: str,
        parent: str,
        mutation: dict[str, Any],
        report: dict[str, Any],
        *,
        reference_evaluations: list[str],
    ) -> None:
        _ = (attempt_id, parent, mutation, report, reference_evaluations)

    def commit_candidate_decision(
        self,
        attempt_id: str,
        *,
        candidate_id: str,
        status: str,
        reason: str,
        candidate_evaluations: list[str],
        attachments: dict[str, Any],
        reference_evaluations: list[str],
        optimize_key: str | None = None,
    ) -> None:
        # Enforce real Co-RSI archive.py:537-547 invariants!
        assert candidate_evaluations, "Co-RSI archive.py forbids empty candidate_evaluations"
        assert len(candidate_evaluations) == len(set(candidate_evaluations)), "duplicate candidate_evaluations"
        assert len(reference_evaluations) == len(set(reference_evaluations)), "duplicate reference_evaluations"
        self.committed_decisions.append(
            {
                "attempt_id": attempt_id,
                "candidate_id": candidate_id,
                "status": status,
                "reason": reason,
                "candidate_evaluations": list(candidate_evaluations),
                "attachments": dict(attachments),
                "reference_evaluations": list(reference_evaluations),
                "optimize_key": optimize_key,
            }
        )

    def finish_attempt(self, attempt_id: str, status: str, reason: str, **extra: Any) -> None:
        self.finished_attempts.append({"attempt_id": attempt_id, "status": status, "reason": reason, **extra})

    def commit_round(self, method: str, index: int, state: dict[str, Any], snapshots: list[str]) -> None:
        _ = snapshots
        saved = CHECKPOINT.dump(state, index=index)
        self.checkpoints.append((method, index, saved))

    def record(self, key: str, value: Any) -> None:
        self.records[key] = copy.deepcopy(value)

    def artifact(self, key: str, name: str, *, max_bytes: int | None = None) -> Any:
        _ = max_bytes
        if (key, name) not in self.artifacts:
            raise KeyError((key, name))
        return copy.deepcopy(self.artifacts[(key, name)])

    def result(self, key: str) -> Any:
        return self._results_by_key.get(key)

    def finish_selected(
        self, reason: str, retained: list[str], selected: str, *, selected_evaluation: str | None = None
    ) -> dict[str, Any]:
        return {
            "reason": reason,
            "retained": list(retained),
            "selected": selected,
            "selected_evaluation": selected_evaluation,
        }

    def finish_candidate_search(
        self, reason: str, *, retained_attempts: list[str], selected_attempt: str, evaluation_id: str | None = None
    ) -> dict[str, Any]:
        return {
            "reason": reason,
            "retained_attempts": list(retained_attempts),
            "selected_attempt": selected_attempt,
            "selected_snapshot": self._attempt_snapshot(selected_attempt),
            "evaluation_id": evaluation_id,
        }

    def _attempt_snapshot(self, attempt_id: str) -> str | None:
        for dec in self.committed_decisions:
            if dec["attempt_id"] == attempt_id:
                return dec["candidate_id"]
        return None

    def execute_request(self, req: dict[str, Any], managed_key: str) -> _ManagedResult:
        kind = req["kind"]
        key = req["key"]
        if kind == "evaluation":
            snap_id = req["snapshot_id"]
            split = req["split"]
            task_ids = tuple(req.get("task_ids") or tuple(t.task_id for t in self.tasks if t.split == split))
            if split == "train":
                (tid,) = task_ids
                self.eval_counts[(snap_id, tid)] = self.eval_counts.get((snap_id, tid), 0) + 1
                verdict, shell_out, ans = self.score_fn(snap_id, self.snapshots[snap_id], split, tid)
                report = _make_liteagent_eval_report(
                    managed_key, snap_id, split, tid, verdict, shell_output=shell_out, answer=ans
                )
            else:
                items = []
                for tid in task_ids:
                    self.eval_counts[(snap_id, tid)] = self.eval_counts.get((snap_id, tid), 0) + 1
                    verdict, shell_out, ans = self.score_fn(snap_id, self.snapshots[snap_id], split, tid)
                    single = _make_liteagent_eval_report(
                        managed_key, snap_id, split, tid, verdict, shell_output=shell_out, answer=ans
                    )
                    items.extend(single["items"])
                report = {
                    "evaluation_id": managed_key,
                    "snapshot_id": snap_id,
                    "split": split,
                    "complete": True,
                    "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
                    "items": items,
                }
            self.eval_reports[managed_key] = report
            return _ManagedResult(key=key, failed=False, value=report)

        op = req["operator"]
        stage_input = req["stage_input"]
        if op == "diagnose":
            # Verify train_only_context contract and operator_feedback compatibility.
            assert self.digester.train_only_context is True
            parent_snap = stage_input["parent"]
            base_ctx = stage_input["ctx"]
            diag_ctx = DiagnoseContext(
                call_id=base_ctx.call_id,
                config={"component_state_dir": str(self.diagnose_state_dir)},
                inputs=dict(base_ctx.inputs),
                model=self.model,
                record=lambda name, val: self.artifacts.__setitem__((managed_key, name), copy.deepcopy(val)),
            )
            diag_report = self.digester.diagnose(
                self.view(parent_snap),
                operator_feedback(stage_input["report"]),
                diag_ctx,
            )
            validate_diagnosis(diag_report, parent_id=parent_snap)
            return _ManagedResult(key=key, failed=False, value=diag_report)

        if op == "optimize":
            attempt_id = stage_input["attempt"]
            if self.interrupt_on_optimize and attempt_id == self.interrupt_on_optimize:
                raise BudgetExhausted(f"simulated interruption on {attempt_id}")
            parent_snap = stage_input["parent"]
            base_ctx = stage_input["ctx"]
            ws = _MemoryWorkspace(self.snapshots[parent_snap])
            self.proposer_scripts["_active_candidate"] = attempt_id
            opt_ctx = OptimizeContext(
                call_id=attempt_id,
                config={"component_state_dir": str(self.optimize_state_dir)},
                inputs=dict(base_ctx.inputs),
                model=self.model,
                history_query=self.history_query,
                record=lambda name, val: self.artifacts.__setitem__((managed_key, name), copy.deepcopy(val)),
            )
            self.proposer.optimize(ws, stage_input["diagnosis"], opt_ctx)
            after_files = ws.files
            if after_files == self.snapshots[parent_snap]:
                mutation = {"snapshot_id": None, "diff": ""}
            else:
                self._snap_seq += 1
                new_snap = f"snap-{self._snap_seq}"
                self.snapshots[new_snap] = after_files
                mutation = {"snapshot_id": new_snap, "diff": "changed"}
            self._results_by_key[managed_key] = mutation
            return _ManagedResult(key=key, failed=False, value=mutation)

        if op == "filter":
            parent_snap = stage_input["parent"]
            cand_snap = stage_input["mutation"]["snapshot_id"]
            decision = self.guard.check(
                self.view(parent_snap),
                self.view(cand_snap),
                stage_input["mutation"].get("diff", ""),
                operator_feedback(stage_input["report"]),
                SimpleNamespace(record=lambda name, val: self.artifacts.__setitem__((managed_key, name), val)),
            )
            return _ManagedResult(key=key, failed=False, value=decision)

        raise AssertionError(f"unexpected request {req}")


def test_wallace_e2e_liteagent_loop_with_digester_proposer_guard_and_val_selection(tmp_path: Path) -> None:
    """Drive full LiteAgent Wallace search: Digester -> Proposer (+ResearchSubagent) -> Guard -> Triage -> Val."""

    def _score(_snap_id: str, files: dict[str, bytes], split: str, task_id: str) -> tuple[bool | None, str, str]:
        sys_text = files.get("prompts/system.md", b"").decode("utf-8", errors="replace")
        if "INCONCLUSIVE_MARKER" in sys_text:
            return None, "sandbox crashed", ""
        if "GENERALIZE_FIX" in sys_text:
            return True, "1 passed in 0.01s", "42"
        if "OVERFIT_FIX" in sys_text:
            return (split == "train"), ("1 passed" if split == "train" else "AssertionError on val"), "42"
        # Seed behavior: fails t1 on train, passes t2; on val passes v1, fails v2.
        if task_id == "t1":
            return False, "FAILED test_t1 - AssertionError: expected 42 got 0", "0"
        if task_id == "t2":
            return True, "1 passed in 0.01s", "ok"
        if task_id == "v1":
            return True, "1 passed in 0.01s", "ok"
        return False, "FAILED test_v2 - AssertionError", "0"

    scripts: dict[str, list[dict[str, Any]]] = {
        # Draw 1: research DB + read_node_harness, then commit GENERALIZE_FIX prompt section.
        "attempt-00000001": [
            {
                "tool_calls": [
                    {
                        "name": "task_tool",
                        "arguments": {
                            "subagent_type": "task_researcher",
                            "task_description": "Check Nodes and seed harness for t1.",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "name": "write_draft",
                        "arguments": {
                            "surface": "prompt_section",
                            "name": "verification",
                            "text": "GENERALIZE_FIX: always verify final answer before responding.",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "name": "commit_draft",
                        "arguments": {
                            "draft": "d1",
                            "explanation": "Add verification guidance to fix t1.",
                            "target_task_ids": ["t1"],
                        },
                    }
                ]
            },
            {"content": "Added verification prompt section targeting t1."},
        ],
        # Draw 2: make NO edits -> no_candidate_change rejection.
        "attempt-00000002": [{"content": "No harness change needed."}],
        # Draw 3: write INCONCLUSIVE_MARKER -> all-inconclusive dead node via finish_attempt.
        "attempt-00000003": [
            {
                "tool_calls": [
                    {
                        "name": "write_draft",
                        "arguments": {
                            "surface": "prompt_section",
                            "name": "broken_hint",
                            "text": "INCONCLUSIVE_MARKER",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "name": "commit_draft",
                        "arguments": {
                            "draft": "d1",
                            "explanation": "Try broken hint.",
                            "target_task_ids": ["t1"],
                        },
                    }
                ]
            },
            {"content": "Committed broken hint."},
        ],
        # Draw 4: write OVERFIT_FIX -> passes Train, fails Val.
        "attempt-00000004": [
            {
                "tool_calls": [
                    {
                        "name": "write_draft",
                        "arguments": {
                            "surface": "prompt_section",
                            "name": "overfit_hint",
                            "text": "OVERFIT_FIX: memorize train tasks.",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "name": "commit_draft",
                        "arguments": {
                            "draft": "d1",
                            "explanation": "Overfit train tasks.",
                            "target_task_ids": ["t1"],
                        },
                    }
                ]
            },
            {"content": "Committed overfit hint."},
        ],
    }

    runtime = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1", "v2"),
        score_fn=_score,
        proposer_scripts=scripts,
        max_attempts=4,
        layout="liteagent",
    )
    ctx = SimpleNamespace(
        runtime=runtime,
        root=runtime.root_snapshot_id,
        config={
            "proposal_concurrency": 1,
            "window_size": 2,
            "digester_concurrency": 4,
            "held_out_episodes": 2,
            "held_out_top_k": 2,
            "gap": {"task_episodes": 4, "gain_gap": 2, "pass_threshold": 3},
        },
    )

    outcome = Orchestrator().run(ctx)

    # 1. Held-out Val picks attempt-00000001 (generalizing fix) over seed and overfitted attempt-00000004.
    assert outcome["selected_attempt"] == "attempt-00000001"
    assert runtime.records["wallace:selection"]["selected"] == "attempt-00000001"

    # 2. Draw 2 (no edits) rejected as failed / no_candidate_change; Draw 3 (all-inconclusive) finished via finish_attempt!
    reasons = {(item["attempt_id"], item["status"], item["reason"]) for item in runtime.finished_attempts}
    assert ("attempt-00000002", "failed", "no_candidate_change") in reasons
    assert ("attempt-00000003", "failed", "no_measured_episodes") in reasons

    # 3. Full LiteAgent trajectory from item["calls"] reached WallaceDigester and was persisted to proposer.db!
    assert any("AssertionError: expected 42 got 0" in seen for seen in runtime.digester_seen)
    db_file = runtime.diagnose_state_dir / "wallace_db" / "proposer.db"
    assert db_file.is_file()
    db = TaskDatabase(db_file, read_only=True)
    try:
        seed_digest = asyncio.run(db.get(SEED, "t1"))
        assert seed_digest is not None
        assert "AssertionError: expected 42 got 0" in seed_digest
        assert "pytest -k t1" in seed_digest
        nodes_sql = asyncio.run(db.query("SELECT nodeID, status FROM Nodes ORDER BY nodeID;"))
        assert "seed" in nodes_sql
        assert "attempt-00000001" in nodes_sql
        assert "attempt-00000003" in nodes_sql
        changes_sql = asyncio.run(db.query("SELECT nodeID, surface, name FROM Changes ORDER BY nodeID;"))
        assert "verification" in changes_sql
    finally:
        db.close()

    # 4. ResearchSubagent queried HistoryQuery snapshot_view for seed harness.
    assert any(
        q.get("kind") == "snapshot_view" and q.get("snapshot_id") == "snap-seed" for q in runtime.history_query.queries
    )

    # 5. Checkpoints were published cleanly via WallaceCheckpoint.
    assert len(runtime.checkpoints) >= 3
    for method, _, saved in runtime.checkpoints:
        assert method == "wallace"
        assert "snap-seed" in saved.snapshots


def test_wallace_e2e_deepagent_layout_and_mid_run_checkpoint_resume(tmp_path: Path) -> None:
    """Verify DeepAgent layout E2E plus mid-run BudgetExhausted interruption and WallaceCheckpoint resume."""

    def _score(_snap_id: str, files: dict[str, bytes], split: str, task_id: str) -> tuple[bool | None, str, str]:
        _ = split
        all_text = b"\n".join(files.values()).decode("utf-8", errors="replace")
        if "DEEP_FIX" in all_text:
            return True, "1 passed in 0.01s", "42"
        if task_id == "t1":
            return False, "FAILED test_t1 - wrong value", "0"
        return (task_id == "t2"), "1 passed in 0.01s", "ok"

    scripts: dict[str, list[dict[str, Any]]] = {
        "attempt-00000001": [
            {
                "tool_calls": [
                    {
                        "name": "write_draft",
                        "arguments": {
                            "surface": "prompt_section",
                            "name": "solver_tips",
                            "text": "DEEP_FIX: double check reasoning.",
                        },
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "name": "commit_draft",
                        "arguments": {
                            "draft": "d1",
                            "explanation": "Add solver_tips for t1.",
                            "target_task_ids": ["t1"],
                        },
                    }
                ]
            },
            {"content": "Added solver_tips section."},
        ],
    }

    # Phase 1: run until attempt-00000001 settles (checkpoint published), then interrupt on attempt-00000002 optimize.
    rt1 = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_deepagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1",),
        score_fn=_score,
        proposer_scripts=scripts,
        max_attempts=2,
        layout="deepagent",
        interrupt_on_optimize="attempt-00000002",
    )
    cfg = {
        "proposal_concurrency": 1,
        "window_size": 2,
        "digester_concurrency": 4,
        "held_out_episodes": 2,
        "held_out_top_k": 2,
        "gap": {"task_episodes": 4, "gain_gap": 2, "pass_threshold": 3},
    }
    first_outcome = Orchestrator().run(SimpleNamespace(runtime=rt1, root=rt1.root_snapshot_id, config=cfg))
    assert first_outcome["selected_attempt"] == "attempt-00000001"
    assert len(rt1.checkpoints) >= 2
    # Snapshot the checkpoint saved right after attempt-00000001 settled.
    _, _, saved_cp = rt1.checkpoints[-1]
    restored_state = CHECKPOINT.load(saved_cp.payload, CHECKPOINT.state_version)
    node_ids = {n["node_id"] for n in restored_state["tree"]["nodes"]}
    assert SEED in node_ids
    assert "attempt-00000001" in node_ids
    # Verify restored state has non-empty snapshots and evaluations declared.
    assert "snap-seed" in saved_cp.snapshots
    assert saved_cp.evaluations

    # Phase 2: resume from restored_state with attempt-00000001 already settled and max_attempts=1 -> runs held-out only,
    # NEVER re-measuring seed or attempt-00000001 on Train!
    rt2 = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_deepagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1",),
        score_fn=_score,
        proposer_scripts={},
        max_attempts=1,
        layout="deepagent",
        restored_state=dict(restored_state, phase="train", work={}),
        resumed_requests=[],
    )
    rt2.snapshots.update(rt1.snapshots)
    rt2.eval_reports.update(rt1.eval_reports)
    rt2.committed_decisions.extend(rt1.committed_decisions)

    # Trigger held-out phase on resumed state by queuing a single sync/finish cycle:
    # Since search.pending is empty when work={}, verify SearchTree.from_state + _finish picks attempt-00000001 cleanly
    # and never re-runs seed Train evaluations!
    resumed_outcome = Orchestrator().run(SimpleNamespace(runtime=rt2, root=rt2.root_snapshot_id, config=cfg))
    assert resumed_outcome["selected_attempt"] == "attempt-00000001"
    assert rt2.eval_counts == {}, "Resumed run must not duplicate already-completed Train episodes"
    # Verify DeepAgent manifest.json in winning snapshot includes the new prompt section.
    winner_files = rt1.snapshots[resumed_outcome["selected_snapshot"]]
    manifest = json.loads(winner_files["manifest.json"].decode("utf-8"))
    assert any(sec["file"] == "prompt_sections/solver_tips.md" for sec in manifest["prompt_sections"])
    assert BLANK_ROOT not in node_ids
