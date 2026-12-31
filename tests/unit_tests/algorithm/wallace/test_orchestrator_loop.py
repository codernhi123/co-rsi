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

from corsi.algorithm.wallace.checkpoint import CHECKPOINT
from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
from corsi.algorithm.wallace.operators.filter.wallace_package_guard import WallacePackageGuard
from corsi.algorithm.wallace.operators.optimize.wallace_proposer import WallaceAgentProposer
from corsi.algorithm.wallace.orchestrator import Orchestrator, _frontier_key, _unwrap_frontier_state
from corsi.algorithm.wallace.tree import BLANK_ROOT, SEED
from corsi.contracts.interfaces import CandidateWorkspace
from corsi.contracts.models import (
    DiagnoseInput,
    EditReceipt,
    EditTask,
    FilterInput,
    OperatorContext,
    ScopeView,
    UnifiedDiff,
)
from corsi.contracts.validation import InvalidOperatorOutput, validate_diagnosis
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.substrate.metering.llm_meter import BudgetExhausted
from tests.support.recipe_components import Benchmark as _BaseC2Benchmark
from tests.support.recipe_components import Target as _BaseC2Target

pytestmark = pytest.mark.unit


def _liteagent_seed_files() -> dict[str, bytes]:
    return {
        "agent.yaml": b"prompts:\n  system: prompts/system.md\n",
        "prompts/system.md": b"You are a concise solver. Answer the user carefully.\n",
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

    def __init__(self, files: dict[str, bytes], *, parent_id: str = "snap-seed") -> None:
        self._files = dict(files)
        self._parent_id = parent_id

    @property
    def parent_id(self) -> str:
        return self._parent_id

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
    """Business-stateless in-process Co-RSI WorkStream preserving managed keys, index, and pending queue."""

    def __init__(
        self,
        runtime: _InProcessRuntime,
        name: str,
        initial: list[dict[str, Any]],
        *,
        restored_state: dict[str, Any] | None = None,
    ) -> None:
        self._runtime = runtime
        self.name = name
        self._queue: list[dict[str, Any]] = []
        self._managed_keys: dict[str, str] = {}
        self.queued: tuple[str, ...] = ()
        if restored_state is None:
            self.index = 0
            self._enqueue(initial)
        else:
            self.index = 1
            runtime.record(_frontier_key(name, 0), copy.deepcopy(restored_state))
            self._enqueue(self._runtime.resumed_requests)

    def _enqueue(self, requests: list[dict[str, Any]]) -> None:
        for req in requests:
            key = req["key"]
            self._managed_keys[key] = f"m:{key}"
            self._queue.append(req)

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(req["key"] for req in self._queue)

    def managed_key(self, key: str) -> str:
        return self._managed_keys[key]

    def wait_completed(self) -> list[_ManagedResult]:
        req = self._queue.pop(0)
        return [self._runtime.execute_request(req, self._managed_keys[req["key"]])]

    def commit(self, *, successors: list[dict[str, Any]], cancel: list[str] = ()) -> None:
        if cancel:
            cancelled = set(cancel)
            self._queue = [req for req in self._queue if req["key"] not in cancelled]
        self.index += 1
        self._enqueue(successors)

    def cancel_pending(self) -> None:
        self._queue.clear()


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
        self.started_attempts: list[tuple[str, str | None]] = []
        self._attempt_parents: dict[str, str] = {}
        self.select_calls: list[str] = []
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
        self.state = SimpleNamespace(
            diff=lambda snap_id, against=None: UnifiedDiff(
                base_snapshot_id=str(against or ""), target_snapshot_id=str(snap_id), files=()
            ),
            view=self.view,
        )
        self.model = _ScriptedBoundModel(proposer_scripts, digester_seen=self.digester_seen)
        from corsi.algorithm.wallace.operators.select.wallace_wrs_selector import WallaceWRSSelector

        self.selector = WallaceWRSSelector()
        self.operators = SimpleNamespace(select=self.selector)
        self.digester = WallaceDigester(layout=layout, digester_concurrency=4)
        self.proposer = WallaceAgentProposer(layout=layout, max_iterations=10, warning_turns=2, max_research_calls=4)
        self.guard = WallacePackageGuard(layout=layout)
        self.diagnose_state_dir = tmp_path / "component-state" / "diagnose" / "rev1"
        self.optimize_state_dir = tmp_path / "component-state" / "optimize" / "rev1"
        self.diagnose_state_dir.mkdir(parents=True, exist_ok=True)
        self.optimize_state_dir.mkdir(parents=True, exist_ok=True)
        self._results_by_key: dict[str, Any] = {}
        self._recorded_generations: set[str] = set()
        self._terminals: dict[str, dict[str, Any]] = {}
        self.imported_population: set[str] = set()

    def stop_reason(self) -> str | None:
        return self._stop_reason

    def work_stream(
        self,
        name: str,
        initial: list[dict[str, Any]],
        *,
        window_size: int | None = 1,
        max_staleness: int | None = None,
    ) -> _InProcessSearch:
        _ = (window_size, max_staleness)
        streams = getattr(self, "_streams", None)
        if streams is None:
            streams = {}
            self._streams = streams
        if name in streams:
            return streams[name]
        restored = self.restored_state if name == "wallace" else None
        search_obj = _InProcessSearch(self, name, initial, restored_state=restored)
        streams[name] = search_obj
        return search_obj

    def compute(
        self,
        key: str,
        operator: Any,
        *,
        request: Any,
        target_snapshot_id: str | None = None,
        slot: str | None = None,
        role: str | None = None,
    ) -> Any:
        _ = (target_snapshot_id, slot, role)
        self.select_calls.append(key)
        ctx = OperatorContext(call_id=key, config={})
        if hasattr(operator, "run"):
            return operator.run(request, ctx)
        return operator(request, ctx)

    def load_record(self, key: str) -> Any:
        val = self.records.get(key)
        return copy.deepcopy(val) if val is not None else None

    def latest_frontier(self, name: str = "wallace") -> dict[str, Any]:
        streams = getattr(self, "_streams", None) or {}
        stream = streams.get(name)
        if stream is None or stream.index <= 0:
            return {}
        return _unwrap_frontier_state(self.load_record(_frontier_key(name, stream.index - 1))) or {}

    def view(self, snapshot_id: str) -> ScopeView:
        return ScopeView(snapshot_id=snapshot_id, files=dict(self.snapshots[snapshot_id]))

    def evaluation_report(self, eval_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.eval_reports[eval_id])

    def start(self, attempt_id: str, *, parent: str | None = None) -> None:
        self.started_attempts.append((attempt_id, parent))
        if parent is not None:
            self._attempt_parents[attempt_id] = parent

    def register_parent(self, attempt_id: str, parent: str) -> None:
        self._attempt_parents[attempt_id] = parent

    def parent(self, attempt_id: str) -> str | None:
        return self._attempt_parents.get(attempt_id)

    def record_candidate(
        self,
        attempt_id: str,
        parent: str,
        mutation: dict[str, Any],
        report: dict[str, Any],
        *,
        reference_evaluations: list[str],
    ) -> None:
        _ = (parent, mutation, report, reference_evaluations)
        self._recorded_generations.add(attempt_id)

    def terminal(self, attempt_id: str) -> dict[str, Any] | None:
        return self._terminals.get(attempt_id)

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
        # Enforce real Co-RSI archive.py:537-547 & runtime.py:690 invariants!
        assert candidate_evaluations, "Co-RSI archive.py forbids empty candidate_evaluations"
        assert len(candidate_evaluations) == len(set(candidate_evaluations)), "duplicate candidate_evaluations"
        assert len(reference_evaluations) == len(set(reference_evaluations)), "duplicate reference_evaluations"
        for source in attachments.values():
            if source not in self._recorded_generations:
                raise InvalidOperatorOutput("Source requires one recorded generation")
        self._terminals[attempt_id] = {
            "status": "search_decided",
            "candidate": {"snapshot_id": candidate_id},
        }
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
        if status not in ("no_change", "rejected_filter", "rejected_gate", "failed"):
            raise ValueError("Retained versions require a dedicated evidence check")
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
        allowed = {self.root_snapshot_id} | self.imported_population
        for snap_id in retained:
            if snap_id not in allowed:
                raise ValueError("Version must have a recorded retention decision")
        if selected is not None and selected not in retained:
            raise ValueError("Final selection must belong to the retained output versions")
        return {
            "reason": reason,
            "retained": list(retained),
            "selected": selected,
            "selected_evaluation": selected_evaluation,
        }

    def finish_candidate_search(
        self,
        reason: str,
        *,
        retained_attempts: list[str],
        selected_attempt: str,
        evaluation_id: str | None = None,
        selected_evaluation: str | None = None,
    ) -> dict[str, Any]:
        for attempt in retained_attempts:
            term = self.terminal(attempt)
            if term is None or term.get("status") != "search_decided":
                raise InvalidOperatorOutput("Search output requires committed candidate decisions")
        sel = self.terminal(selected_attempt)
        if sel is None or sel.get("status") != "search_decided":
            raise InvalidOperatorOutput("Selected attempt requires a committed search decision")
        if selected_attempt not in retained_attempts:
            raise InvalidOperatorOutput("Selected attempt must belong to the search output")
        return {
            "reason": reason,
            "retained_attempts": list(retained_attempts),
            "selected_attempt": selected_attempt,
            "selected_snapshot": self._attempt_snapshot(selected_attempt),
            "evaluation_id": evaluation_id,
            "selected_evaluation": selected_evaluation,
        }

    def _attempt_snapshot(self, attempt_id: str) -> str | None:
        for dec in self.committed_decisions:
            if dec["attempt_id"] == attempt_id:
                return dec["candidate_id"]
        return None

    def execute_request(self, req: dict[str, Any], managed_key: str) -> _ManagedResult:
        kind = req["kind"]
        key = req["key"]
        if kind == "evaluate":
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

        if kind == "compute":
            slot = req["slot"]
            op_req = req["request"]
            if slot == "diagnose":
                assert self.digester.train_only_context is True
                assert isinstance(op_req, DiagnoseInput)
                parent_snap = op_req.parent.snapshot_id
                assert op_req.rollout["snapshot_id"] == parent_snap, (
                    f"Report snapshot {op_req.rollout['snapshot_id']!r} != parent {parent_snap!r}"
                )
                diag_ctx = OperatorContext(
                    call_id=key,
                    config={"component_state_dir": str(self.diagnose_state_dir)},
                    llm=self.model,
                    record=lambda name, val: self.artifacts.__setitem__((managed_key, name), copy.deepcopy(val)),
                )
                safe_req = DiagnoseInput(
                    parent=op_req.parent,
                    rollout=operator_feedback(op_req.rollout),
                    stage_notes=dict(op_req.stage_notes),
                )
                diag_report = self.digester.run(safe_req, diag_ctx)
                validate_diagnosis(diag_report, parent_id=parent_snap)
                return _ManagedResult(key=key, failed=False, value=diag_report)

            if slot == "filter":
                assert isinstance(op_req, FilterInput)
                decision = self.guard.run(
                    FilterInput(
                        parent=op_req.parent,
                        candidate=op_req.candidate,
                        diff=op_req.diff,
                        rollout=operator_feedback(op_req.rollout),
                    ),
                    OperatorContext(
                        call_id=key,
                        config={},
                        record=lambda name, val: self.artifacts.__setitem__((managed_key, name), val),
                    ),
                )
                return _ManagedResult(key=key, failed=False, value=decision)

        if kind == "edit":
            attempt_id = key.split(":", 1)[0]
            if self.interrupt_on_optimize and attempt_id == self.interrupt_on_optimize:
                raise BudgetExhausted(f"simulated interruption on {attempt_id}")
            parent_snap = req["parent_id"]
            edit_task = req["task"]
            assert isinstance(edit_task, EditTask)
            ws = _MemoryWorkspace(self.snapshots[parent_snap], parent_id=parent_snap)
            self.proposer_scripts["_active_candidate"] = attempt_id
            opt_ctx = OperatorContext(
                call_id=attempt_id,
                config={"component_state_dir": str(self.optimize_state_dir)},
                llm=self.model,
                state=self.history_query,
                record=lambda name, val: self.artifacts.__setitem__((managed_key, name), copy.deepcopy(val)),
            )
            receipt = self.proposer.edit(ws, edit_task, opt_ctx)
            after_files = ws.files
            if after_files == self.snapshots[parent_snap]:
                new_snap_id = parent_snap
            else:
                self._snap_seq += 1
                new_snap_id = f"snap-{self._snap_seq}"
                self.snapshots[new_snap_id] = after_files
            value = (
                SimpleNamespace(snapshot_id=new_snap_id),
                receipt if isinstance(receipt, EditReceipt) else EditReceipt(),
            )
            self._results_by_key[managed_key] = value
            return _ManagedResult(key=key, failed=False, value=value)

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
            "gap": {"task_episodes": 4, "strictness": 0.8, "first_checkpoint": 0.25, "triage_tolerance": 0.5},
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

    # 3. Full LiteAgent trajectory from item["calls"] reached WallaceDigester and was archived (no proposer.db)!
    assert any("AssertionError: expected 42 got 0" in seen for seen in runtime.digester_seen)
    assert not list(tmp_path.rglob("proposer.db"))
    archived = [
        row
        for (_k, name), val in runtime.artifacts.items()
        if name == "wallace-digests"
        for row in val.get("digests", ())
    ]
    seed_digests = [row["digest"] for row in archived if row["node_id"] == SEED and row["task_id"] == "t1"]
    assert seed_digests
    assert "AssertionError: expected 42 got 0" in seed_digests[0]
    assert "pytest -k t1" in seed_digests[0]

    # 4. ResearchSubagent queried HistoryQuery snapshot_view for seed harness.
    assert any(
        q.get("kind") == "snapshot_view" and q.get("snapshot_id") == "snap-seed" for q in runtime.history_query.queries
    )

    # 5. Checkpoints were published cleanly via WallaceCheckpoint.
    assert len(runtime.checkpoints) >= 3
    for method, _, saved in runtime.checkpoints:
        assert method == "wallace"
        assert "snap-seed" in saved.snapshots


def test_wallace_e2e_liteagent_mid_run_checkpoint_resume(tmp_path: Path) -> None:
    """Verify LiteAgent E2E plus mid-run interruption and WallaceCheckpoint resume."""

    def _score(_snap_id: str, files: dict[str, bytes], split: str, task_id: str) -> tuple[bool | None, str, str]:
        _ = split
        all_text = b"\n".join(files.values()).decode("utf-8", errors="replace")
        if "LITE_FIX" in all_text:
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
                            "text": "LITE_FIX: double check reasoning.",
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
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1",),
        score_fn=_score,
        proposer_scripts=scripts,
        max_attempts=2,
        layout="liteagent",
        interrupt_on_optimize="attempt-00000002",
    )
    cfg = {
        "proposal_concurrency": 1,
        "window_size": 2,
        "digester_concurrency": 4,
        "held_out_episodes": 2,
        "held_out_top_k": 2,
        "gap": {"task_episodes": 4, "strictness": 0.8, "first_checkpoint": 0.25, "triage_tolerance": 0.5},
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
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1",),
        score_fn=_score,
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
        restored_state=dict(restored_state, phase="train", work={}),
        resumed_requests=[],
    )
    rt2.snapshots.update(rt1.snapshots)
    rt2.eval_reports.update(rt1.eval_reports)
    rt2.committed_decisions.extend(rt1.committed_decisions)
    rt2._terminals.update(rt1._terminals)
    rt2._recorded_generations.update(rt1._recorded_generations)

    # Trigger held-out phase on resumed state by queuing a single sync/finish cycle:
    # Since search.pending is empty when work={}, verify SearchTree.from_state + _finish picks attempt-00000001 cleanly
    # and never re-runs seed Train evaluations!
    resumed_outcome = Orchestrator().run(SimpleNamespace(runtime=rt2, root=rt2.root_snapshot_id, config=cfg))
    assert resumed_outcome["selected_attempt"] == "attempt-00000001"
    assert rt2.eval_counts == {}, "Resumed run must not duplicate already-completed Train episodes"
    # Verify LiteAgent prompts/sections.json & prompts/system.md include the new prompt section.
    winner_files = rt1.snapshots[resumed_outcome["selected_snapshot"]]
    assert "prompts/sections/solver_tips.md" in winner_files
    assert b"LITE_FIX: double check reasoning." in winner_files["prompts/system.md"]
    assert BLANK_ROOT not in node_ids


def test_wallace_cross_lineage_diagnose_db_sync_latch_provenance_and_subagent_tool_ids(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression tests for NEW-001 (cross-lineage diagnose), NEW-002 (sync latch), NEW-003 (reason), NEW-004 (tools)."""
    import logging

    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    from corsi.algorithm.wallace.orchestrator import _MAX_DIGEST_RETRIES, _Run
    from corsi.algorithm.wallace.proposer.subagent import ResearchSubagentConfig, build_research_subagent
    from corsi.algorithm.wallace.tree import Observation, SearchTree, Tally

    # NEW-001 & NEW-002 & NEW-003: 2nd-gen non-seed branch owned by attempt-00000002 whose parent is snap-1.
    run = object.__new__(_Run)
    run.metric = "correct"
    run.tasks = ("t1", "t2")
    run.options = {"digester_concurrency": 4, "proposal_concurrency": 1}
    run.tree = SearchTree(("t1", "t2"))
    run.tree.plant_seed(
        "snap-seed",
        {
            "t1": Observation(Tally(4, 0), ("e-seed-t1",)),
            "t2": Observation(Tally(4, 0), ("e-seed-t2",)),
        },
    )
    draw1 = run.tree.draw()
    assert draw1 is not None
    p1 = run.tree.place(
        draw1.number,
        "attempt-00000001",
        "snap-1",
        {
            "t1": Observation(Tally(4, 4), ("e-a1-t1",)),
            "t2": Observation(Tally(4, 0), ("e-a1-t2",)),
        },
    )
    assert not p1.node.dead
    eval_reports = {
        "e-seed-t1": _make_liteagent_eval_report(
            "e-seed-t1", "snap-seed", "train", "t1", False, shell_output="f", answer="x"
        ),
        "e-seed-t2": _make_liteagent_eval_report(
            "e-seed-t2", "snap-seed", "train", "t2", False, shell_output="f", answer="x"
        ),
        "e-a1-t1": _make_liteagent_eval_report("e-a1-t1", "snap-1", "train", "t1", True, shell_output="ok", answer="y"),
        "e-a1-t2": _make_liteagent_eval_report("e-a1-t2", "snap-1", "train", "t2", False, shell_output="f", answer="x"),
    }
    recorded: dict[str, Any] = {}
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        parent=lambda aid: "snap-1" if aid == "attempt-00000002" else "snap-seed",
        evaluation_report=lambda eid: copy.deepcopy(eval_reports[eid]),
        view=lambda snap: SimpleNamespace(snapshot_id=snap, files=_liteagent_seed_files()),
        artifact=lambda k, n, max_bytes=None: {},
        commit_candidate_decision=lambda *a, **kw: None,
        record=lambda k, v: recorded.__setitem__(k, copy.deepcopy(v)),
    )
    run.state = {
        "attempts": {
            "attempt-00000001": {"draw": 1, "base": SEED, "focus": ["t1"], "optimize_key": "opt-1"},
            "attempt-00000002": {"draw": 2, "base": "attempt-00000001", "focus": ["t2"], "waiting_digest": True},
        },
        "placements": {
            "attempt-00000001": {
                "derived_from": SEED,
                "placed_under": SEED,
                "dead": False,
                "reason": p1.reason,
                "climbed": False,
            }
        },
        "committed_decisions": [],
        "work": {},
        "digest_queue": [
            {
                "key": "attempt-00000001|t2|",
                "node_id": "attempt-00000001",
                "task_id": "t2",
                "passed_episode": "",
                "eval_id": "e-a1-t2",
                "priority": 0,
            }
        ],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_records": {},
        "digest_sync_failures": _MAX_DIGEST_RETRIES,
    }

    # NEW-001: anchor matches runtime.parent("attempt-00000002") == "snap-1" and its Train report!
    reqs = run._dispatch_digests()
    assert len(reqs) == 1
    assert reqs[0]["kind"] == "compute"
    assert reqs[0]["slot"] == "diagnose"
    diag_req = reqs[0]["request"]
    assert reqs[0]["target_snapshot_id"] == "snap-1"
    assert diag_req.parent.snapshot_id == "snap-1"
    assert diag_req.rollout["snapshot_id"] == "snap-1"
    assert diag_req.stage_notes["wallace_parent_snapshot_id"] == "snap-1"

    # NEW-002: reset digest_sync_failures when completing a diagnose call.
    plan_json = json.dumps({"succeeded": []})
    run._diagnose_done(SimpleNamespace(key=reqs[0]["key"], failed=False, value=SimpleNamespace(plan=plan_json)))
    assert run.state["digest_sync_failures"] == 0

    # NEW-003: provenance artifact includes non-None placement reason.
    run._commit_decision("attempt-00000001")
    prov = recorded["wallace:attempt-00000001:provenance"]
    assert prov["reason"] == p1.reason and prov["reason"] is not None

    # NEW-004: repeated ResearchSubagent.spawn() with the same stateful tool emits no re-registration warning.
    card = ToolCard(id="wallace_test_stateful", name="wallace_test_stateful", description="d", stateless=False)
    shared_tool = LocalFunction(card=card, func=lambda: "ok")
    sub = build_research_subagent(
        ResearchSubagentConfig(max_iterations=4, warning_turns=1, max_report_chars=1000, max_briefing_chars=4000),
        node_id="seed",
        focus_task_ids=("t1",),
        tools=[shared_tool],
    )
    caplog.set_level(logging.WARNING)
    try:
        agent1 = asyncio.run(sub.spawn(_ScriptedBoundModel({}, digester_seen=[])))
        agent2 = asyncio.run(sub.spawn(_ScriptedBoundModel({}, digester_seen=[])))
        assert agent1 is not None and agent2 is not None
        dup_warns = [r.message for r in caplog.records if "already registered" in r.message.lower()]
        assert dup_warns == [], f"Unexpected duplicate tool registration warnings: {dup_warns}"
    finally:
        sub.release()


def test_sync_latch_recovers_without_new_draw_or_placement_and_held_out_resume_recovers(tmp_path: Path) -> None:
    """Verify held-out failure exhausts in-stream retry -> raises -> simulated --resume recovers."""
    # 1. Held-out failure exhausts in-stream retry -> raises RuntimeError -> simulated --resume opens recovery stream.
    fail_flag = {"fail_val": True}

    def _score(_snap_id: str, files: dict[str, bytes], split: str, task_id: str) -> tuple[bool | None, str, str]:
        if split == "val" and fail_flag["fail_val"]:
            raise RuntimeError("transient val outage")
        return False, "fail", "0"

    runtime = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=_score,
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    orig_exec = runtime.execute_request

    def _flaky_exec(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req["split"] == "val" and fail_flag["fail_val"]:
            return _ManagedResult(key=req["key"], failed=True, value=None)
        return orig_exec(req, managed_key)

    runtime.execute_request = _flaky_exec  # type: ignore[method-assign]
    ctx = SimpleNamespace(
        runtime=runtime,
        root=runtime.root_snapshot_id,
        config={"held_out_episodes": 1, "held_out_top_k": 2, "gap": {"task_episodes": 1}},
    )
    with pytest.raises(RuntimeError, match="held-out check lost"):
        Orchestrator().run(ctx)

    # Simulate --resume once val outage clears: main "wallace" stream has no pending work,
    # so Orchestrator opens wallace-held-out-recovery-1 and finishes with status="completed".
    fail_flag["fail_val"] = False
    runtime.restored_state = runtime.latest_frontier("wallace")
    outcome = Orchestrator().run(ctx)
    assert outcome["reason"] == "wallace_search_done"
    assert runtime.records["wallace:selection"]["status"] == "completed"
    assert "wallace-held-out-recovery-1" in runtime._streams


def test_digest_batch_passed_inline_without_pending_batches_sidecar(tmp_path: Path) -> None:
    """A1/C5: _dispatch_digests passes batch inline via ctx.inputs with zero pending_batches/ files."""
    from corsi.algorithm.wallace.orchestrator import _Run
    from corsi.algorithm.wallace.tree import Observation, SearchTree, Tally

    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = {"digester_concurrency": 4}
    run.tree = SearchTree(("t1",))
    run.tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-seed-t1",))})
    big_output = "x" * 25000
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        parent=lambda aid: "snap-seed",
        view=lambda snap_id: SimpleNamespace(snapshot_id=snap_id, files={"prompts/system.md": b"Base prompt.\n"}),
        evaluation_report=lambda eid: _make_liteagent_eval_report(
            eid, "snap-seed", "train", "t1", False, shell_output=big_output, answer="no"
        ),
    )
    run.state = {
        "attempts": {"attempt-00000001": {"draw": 1, "base": SEED, "focus": ["t1"], "waiting_digest": True}},
        "placements": {},
        "work": {},
        "digest_queue": [
            {"key": "seed:t1:failed", "node_id": SEED, "task_id": "t1", "eval_id": "e-seed-t1", "priority": 0}
        ],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_records": {},
        "digest_sync_failures": 0,
        "digest_seq": 0,
    }
    reqs = run._dispatch_digests()
    assert len(reqs) == 1
    ctx_inputs = reqs[0]["request"].stage_notes
    assert "wallace_batch_file" not in ctx_inputs
    assert "wallace_db_dir" not in ctx_inputs
    assert "wallace_digest_batch" in ctx_inputs
    assert not list(tmp_path.rglob("pending_batches"))

    seen_digests: list[str] = []
    recorded: dict[str, Any] = {}
    fake_model = _ScriptedBoundModel({}, digester_seen=seen_digests)

    digester = WallaceDigester(layout="liteagent", digester_concurrency=1)
    report = digester.run(
        DiagnoseInput(
            parent=SimpleNamespace(snapshot_id="snap-seed"),
            rollout={"snapshot_id": "snap-seed"},
            stage_notes=ctx_inputs,
        ),
        OperatorContext(
            call_id="digest-1",
            config={"component_state_dir": str(tmp_path)},
            llm=fake_model,
            record=lambda name, val: recorded.__setitem__(name, val),
        ),
    )
    payload = json.loads(report.plan)
    assert len(payload["succeeded"]) == 1
    assert payload["failed"] == []
    assert len(recorded["wallace-digests"]["digests"]) == 1
    assert seen_digests
    assert not list(tmp_path.rglob("proposer.db"))


def test_held_out_sets_parallelism_across_val_tasks_and_retries(tmp_path: Path) -> None:
    """Held-out validation stays whole-split with parallelism=len(val_tasks) and retries cleanly."""
    val_requests: list[dict[str, Any]] = []
    failed_once = {"done": False}

    def _score(_snap_id: str, _files: dict[str, bytes], split: str, task_id: str) -> tuple[bool, str, str]:
        return (split == "val" and task_id == "v1"), "ok", "1"

    runtime = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1", "v2"),
        score_fn=_score,
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    orig_exec = runtime.execute_request

    def _capture_exec(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req["split"] == "val":
            val_requests.append(dict(req))
            if not failed_once["done"] and req.get("key") == "held-out:seed:1":
                failed_once["done"] = True
                return _ManagedResult(key=req["key"], failed=True, value=None)
        return orig_exec(req, managed_key)

    runtime.execute_request = _capture_exec  # type: ignore[method-assign]
    ctx = SimpleNamespace(
        runtime=runtime,
        root=runtime.root_snapshot_id,
        config={"held_out_episodes": 2, "held_out_top_k": 2, "gap": {"task_episodes": 1}},
    )
    outcome = Orchestrator().run(ctx)
    assert outcome["reason"] == "wallace_search_done"
    assert failed_once["done"] is True
    # 1 entrant (seed) * 2 whole-split episodes + 1 retry.
    assert len(val_requests) == 3
    assert all("task_ids" not in req for req in val_requests)
    assert all(req.get("parallelism") == 2 for req in val_requests)
    retry_reqs = [req for req in val_requests if req["key"].endswith(":r1")]
    assert len(retry_reqs) == 1
    assert retry_reqs[0]["key"] == "held-out:seed:1:r1"
    assert retry_reqs[0]["parallelism"] == 2
    assert runtime.records["wallace:selection"]["status"] == "completed"


def test_held_out_parallelism_clamped_to_managed_capacity(tmp_path: Path) -> None:
    """Held-out validation clamps parallelism to min(len(val_tasks), search_limit, compute_limit)."""
    val_tasks = tuple(f"v{i}" for i in range(1, 17))
    val_requests: list[dict[str, Any]] = []
    failed_once = {"done": False}

    def _score(_snap_id: str, _files: dict[str, bytes], split: str, task_id: str) -> tuple[bool, str, str]:
        return (split == "val" and task_id == "v1"), "ok", "1"

    runtime = _InProcessRuntime(
        tmp_path=tmp_path,
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=val_tasks,
        score_fn=_score,
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    runtime._kernel = SimpleNamespace(coordinator=SimpleNamespace(search_limit=2, compute_limit=2))
    orig_exec = runtime.execute_request

    def _capture_exec(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req["split"] == "val":
            val_requests.append(dict(req))
            if not failed_once["done"] and req.get("key") == "held-out:seed:1":
                failed_once["done"] = True
                return _ManagedResult(key=req["key"], failed=True, value=None)
        return orig_exec(req, managed_key)

    runtime.execute_request = _capture_exec  # type: ignore[method-assign]
    ctx = SimpleNamespace(
        runtime=runtime,
        root=runtime.root_snapshot_id,
        config={"held_out_episodes": 2, "held_out_top_k": 2, "gap": {"task_episodes": 1}},
    )
    outcome = Orchestrator().run(ctx)
    assert outcome["reason"] == "wallace_search_done"
    assert len(val_requests) == 3
    assert all(req.get("parallelism") == 2 for req in val_requests)
    assert runtime.records["wallace:selection"]["status"] == "completed"


def test_budget_exhausted_uses_public_search_cancel_and_finalizes_attempts(tmp_path: Path) -> None:
    """_drain_search calls public cancel_pending/drain_cancelled, and BudgetExhausted finalizes dangling attempts."""
    from corsi.algorithm.wallace.orchestrator import _Run

    calls: list[str] = []
    search_with_cancel = SimpleNamespace(cancel_pending=lambda: calls.append("cancel_pending"))
    _Run._drain_search(search_with_cancel)
    search_with_drain = SimpleNamespace(drain_cancelled=lambda: calls.append("drain_cancelled"))
    _Run._drain_search(search_with_drain)
    # Must never mutate private _queued/_pending/_retiring attributes.
    private_only = SimpleNamespace(_queued={"q1": {}}, _pending={"p1": object()}, _retiring={object()})
    _Run._drain_search(private_only)
    assert calls == ["cancel_pending", "drain_cancelled"]
    assert private_only._queued == {"q1": {}}
    assert len(private_only._pending) == 1
    assert len(private_only._retiring) == 1

    # End-to-end orchestrator BudgetExhausted exits with reason='budget_exhausted' and finalizes open attempts.
    runtime = _InProcessRuntime(
        tmp_path=tmp_path / "budget",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    orig_exec = runtime.execute_request
    exhausted = {"done": False}

    def _exhaust_on_optimize(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "edit" and req.get("slot") == "optimize" and not exhausted["done"]:
            exhausted["done"] = True
            raise BudgetExhausted("token_limit")
        return orig_exec(req, managed_key)

    runtime.execute_request = _exhaust_on_optimize  # type: ignore[method-assign]
    finished_attempts: list[tuple[str, str, str]] = []
    orig_finish = runtime.finish_attempt

    def _track_finish(attempt_id: str, status: str, reason: str, **extra: Any) -> None:
        finished_attempts.append((attempt_id, status, reason))
        orig_finish(attempt_id, status, reason, **extra)

    runtime.finish_attempt = _track_finish  # type: ignore[method-assign]
    ctx = SimpleNamespace(runtime=runtime, root=runtime.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    outcome = Orchestrator().run(ctx)
    assert exhausted["done"] is True
    assert outcome["reason"] == "budget_exhausted"
    assert ("attempt-00000001", "failed", "budget_exhausted") in finished_attempts


def test_import_round_restores_tree_without_remeasuring_seed_and_publishes_after_commit(tmp_path: Path) -> None:
    """Branch import restores Wallace tree via import_round, and commit_round runs strictly after search.commit."""
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    # 1. Verify import_round restores seed tree and skips re-measuring SEED.
    runtime = _InProcessRuntime(
        tmp_path=tmp_path / "import",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    seeded = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    seeded.plant_seed(runtime.root_snapshot_id, {"t1": Observation(Tally(measured=1, passes=0), ("e-imp-1",))})
    imported_state = dict(
        phase="train",
        tree=seeded.to_state(),
        work={"stale": ("episode", "seed", "t1", 1)},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={runtime.root_snapshot_id: SEED},
        held_out={},
        held_out_eval_ids={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_queue=[],
        digest_in_flight={"stale": [{"key": "k"}]},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=3,
    )
    import_calls: list[str] = []
    runtime.import_round = lambda method: import_calls.append(method) or (4, imported_state)  # type: ignore[attr-defined]
    eval_keys: list[str] = []
    orig_exec = runtime.execute_request

    def _track_exec(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        eval_keys.append(str(req.get("key")))
        return orig_exec(req, managed_key)

    runtime.execute_request = _track_exec  # type: ignore[method-assign]
    ctx = SimpleNamespace(runtime=runtime, root=runtime.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    outcome = Orchestrator().run(ctx)
    assert import_calls == ["wallace"]
    assert not any(k.startswith("seed:") for k in eval_keys)
    assert outcome["reason"] == "wallace_search_done"

    # 2. Verify commit_round is called strictly after search.commit on fresh run.
    events: list[str] = []
    rt2 = _InProcessRuntime(
        tmp_path=tmp_path / "order",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    orig_search = rt2.work_stream

    def _wrapped_search(*args, **kwargs):
        s = orig_search(*args, **kwargs)
        orig_commit = s.commit

        def _commit(**ckw):
            events.append("search.commit")
            return orig_commit(**ckw)

        s.commit = _commit
        return s

    rt2.work_stream = _wrapped_search  # type: ignore[method-assign]
    rt2.commit_round = lambda method, idx, state, snaps: events.append(f"commit_round:{idx}")  # type: ignore[attr-defined]
    Orchestrator().run(SimpleNamespace(runtime=rt2, root=rt2.root_snapshot_id, config={"gap": {"task_episodes": 1}}))
    assert "commit_round:1" in events
    assert events.index("search.commit") < events.index("commit_round:1")


def test_import_round_select_op_prunes_missing_digests_and_persists_checkpoint_index(tmp_path: Path) -> None:
    """Branch import handles select_op before Search exists, prunes missing digests, drops orphaned attempts,
    and persists incremented checkpoint_index inside search.commit before commit_round."""
    from corsi.algorithm.wallace.digest_scheduler import _digest_key
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    runtime = _InProcessRuntime(
        tmp_path=tmp_path / "branch_restore",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    runtime.eval_reports["e-imp-1"] = _make_liteagent_eval_report(
        "e-imp-1",
        runtime.root_snapshot_id,
        "train",
        "t1",
        False,
        shell_output="AssertionError: expected 1 got 0",
        answer="0",
    )
    runtime.operators = SimpleNamespace(select=runtime.selector)  # type: ignore[attr-defined]
    seeded = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    seeded.plant_seed(runtime.root_snapshot_id, {"t1": Observation(Tally(measured=1, passes=0), ("e-imp-1",))})
    orphan_draw = seeded.draw()
    assert orphan_draw is not None
    missing_dkey = _digest_key(SEED, "t1", "")
    imported_state = dict(
        phase="train",
        tree=seeded.to_state(),
        work={"stale": ("episode", "seed", "t1", 1)},
        attempts={
            "attempt-00000001": dict(
                draw=orphan_draw.number,
                base=SEED,
                focus=["t1"],
                ref="e-imp-1",
                snapshot=None,
                waiting_digest=True,
                required_digests=[missing_dkey],
            )
        },
        batches={"attempt-00000001": {"snapshot": runtime.root_snapshot_id, "tasks": {}}},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={runtime.root_snapshot_id: SEED},
        held_out={},
        held_out_eval_ids={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[missing_dkey],
        digest_queue=[{"key": "orphan-q", "node_id": "attempt-00000001", "task_id": "t1", "eval_id": "e-imp-1"}],
        digest_in_flight={"stale": [{"key": "k"}]},
        digest_retries={missing_dkey: 1},
        digest_records={missing_dkey: "missing-call-key"},
        digest_seq=1,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=3,
    )
    runtime.import_round = lambda method: (4, imported_state)  # type: ignore[attr-defined]
    captured_search: list[Any] = []
    orig_branch_search = runtime.work_stream

    def _capture_branch_search(*args, **kwargs):
        s = orig_branch_search(*args, **kwargs)
        captured_search.append(s)
        return s

    runtime.work_stream = _capture_branch_search  # type: ignore[method-assign]
    ctx = SimpleNamespace(runtime=runtime, root=runtime.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    outcome = Orchestrator().run(ctx)
    assert outcome["reason"] == "wallace_search_done"
    assert captured_search
    final_state = runtime.latest_frontier("wallace")
    assert final_state.get("digest_records", {}).get(missing_dkey) != "missing-call-key"
    assert all(entry.get("key") != "orphan-q" for entry in final_state.get("digest_queue") or ())

    # Verify frontier record committed right before stream.commit has the already-incremented checkpoint_index.
    committed_indices: list[int] = []
    round_indices: list[int] = []
    rt2 = _InProcessRuntime(
        tmp_path=tmp_path / "idx_order",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    orig_search = rt2.work_stream

    def _wrapped_search(*args, **kwargs):
        s = orig_search(*args, **kwargs)
        orig_commit = s.commit

        def _commit(**ckw):
            st = _unwrap_frontier_state(rt2.load_record(_frontier_key("wallace", s.index))) or {}
            committed_indices.append(int(st.get("checkpoint_index") or 0))
            return orig_commit(**ckw)

        s.commit = _commit
        return s

    rt2.work_stream = _wrapped_search  # type: ignore[method-assign]
    rt2.commit_round = lambda method, idx, state, snaps: round_indices.append(idx)  # type: ignore[attr-defined]
    Orchestrator().run(SimpleNamespace(runtime=rt2, root=rt2.root_snapshot_id, config={"gap": {"task_episodes": 1}}))
    assert round_indices == [1]
    assert committed_indices[-1] == 1


def test_c2_c3_c5_held_out_branch_resume_pending_checkpoint_select_budget_and_legacy_digested(tmp_path: Path) -> None:
    """Verify: (1) held_out branch import resumes remaining val episodes; (2) pending_checkpoint_index
    replays unpublished checkpoint on resume; (3) BudgetExhausted during Select closes the started attempt;
    (4) legacy digested markers without digest_records are pruned on restore."""
    from corsi.algorithm.wallace.digest_scheduler import _digest_key
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    # 1. Held-out phase branch import resumes remaining val episodes (1 of 2 already done).
    rt_ho = _InProcessRuntime(
        tmp_path=tmp_path / "ho_branch",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    seeded = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    seeded.plant_seed(rt_ho.root_snapshot_id, {"t1": Observation(Tally(measured=1, passes=1), ("e-t1",))})
    legacy_dkey = _digest_key(SEED, "t1", "")
    ho_state = dict(
        phase="held_out",
        tree=seeded.to_state(),
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={rt_ho.root_snapshot_id: SEED},
        held_out={SEED: {"v1": [True]}},
        held_out_eval_ids={SEED: ["e-val-1"]},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[legacy_dkey],
        digest_queue=[],
        digest_in_flight={},
        digest_retries={legacy_dkey: 2},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=2,
        pending_checkpoint_index=None,
    )
    rt_ho.import_round = lambda method: (2, ho_state)  # type: ignore[attr-defined]
    seen_val_keys: list[str] = []
    orig_exec_ho = rt_ho.execute_request

    def _track_ho(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req.get("split") == "val":
            seen_val_keys.append(str(req["key"]))
        return orig_exec_ho(req, managed_key)

    rt_ho.execute_request = _track_ho  # type: ignore[method-assign]
    ho_searches: list[Any] = []
    orig_ho_search = rt_ho.work_stream

    def _cap_ho_search(*args, **kwargs):
        s = orig_ho_search(*args, **kwargs)
        ho_searches.append(s)
        return s

    rt_ho.work_stream = _cap_ho_search  # type: ignore[method-assign]
    Orchestrator().run(
        SimpleNamespace(
            runtime=rt_ho,
            root=rt_ho.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 2},
        )
    )
    # Only ordinal 2 was needed because ordinal 1 was already in held_out_eval_ids.
    assert seen_val_keys == ["held-out:seed:2"]
    # Legacy digested marker without digest_records was pruned on restore (C5).
    assert legacy_dkey not in (rt_ho.latest_frontier("wallace").get("digested") or [])

    # 2. Crash after stream.commit with pending_checkpoint_index replays commit_round on resume.
    rt_replay = _InProcessRuntime(
        tmp_path=tmp_path / "ckpt_replay",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    resumed_state = dict(ho_state, phase="train", pending_checkpoint_index=2, checkpoint_index=2)
    published_on_resume: list[tuple[int, Any]] = []
    rt_replay.commit_round = lambda m, idx, st, snaps: published_on_resume.append(
        (idx, st.get("pending_checkpoint_index"))
    )  # type: ignore[attr-defined]
    rt_replay.record(_frontier_key("wallace", 0), copy.deepcopy(resumed_state))
    rt_replay.work_stream = lambda name, initial, window_size=None: SimpleNamespace(  # type: ignore[method-assign]
        index=1,
        pending=(),
        queued=(),
        cancel_pending=lambda: None,
    )
    Orchestrator().run(
        SimpleNamespace(runtime=rt_replay, root=rt_replay.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert published_on_resume == [(2, None)]

    # 3. BudgetExhausted during Select closes the started attempt with status='failed' (C3).
    rt_sel = _InProcessRuntime(
        tmp_path=tmp_path / "select_budget",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    rt_sel.operators = SimpleNamespace(select=object())  # type: ignore[attr-defined]

    def _exhaust_select(*_a, **_kw):
        raise BudgetExhausted("token_limit")

    rt_sel.compute = _exhaust_select  # type: ignore[method-assign]
    sel_outcome = Orchestrator().run(
        SimpleNamespace(runtime=rt_sel, root=rt_sel.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert sel_outcome["reason"] == "budget_exhausted"
    assert any(
        entry["attempt_id"] == "attempt-00000001"
        and entry["status"] == "failed"
        and entry["reason"] == "budget_exhausted"
        and entry.get("stage") == "select"
        for entry in rt_sel.finished_attempts
    )


def test_c2_out_of_order_held_out_ordinals_end_of_train_branch_and_same_run_digest_prune(tmp_path: Path) -> None:
    """Verify: (1) held_out resume schedules missing ordinal 1 when ordinal 2 already finished;
    (2) branch imported at end of Train with no train work left still transitions to held_out Validation;
    (3) same-run resume also prunes unavailable/legacy digest markers."""
    from corsi.algorithm.wallace.digest_scheduler import _digest_key
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    # 1. Partial held_out checkpoint where ordinal 2 finished before ordinal 1 -> only schedules ordinal 1.
    rt_ooo = _InProcessRuntime(
        tmp_path=tmp_path / "ho_ooo",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    seeded = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    seeded.plant_seed(rt_ooo.root_snapshot_id, {"t1": Observation(Tally(measured=1, passes=1), ("e-t1",))})
    ooo_state = dict(
        phase="held_out",
        tree=seeded.to_state(),
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={rt_ooo.root_snapshot_id: SEED},
        held_out={SEED: {"v1": [True]}},
        held_out_eval_ids={SEED: ["e-val-2"]},
        held_out_done_ordinals={SEED: [2]},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=1,
        pending_checkpoint_index=None,
    )
    rt_ooo.import_round = lambda method: (1, ooo_state)  # type: ignore[attr-defined]
    ooo_keys: list[str] = []
    orig_exec_ooo = rt_ooo.execute_request

    def _track_ooo(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req.get("split") == "val":
            ooo_keys.append(str(req["key"]))
        return orig_exec_ooo(req, managed_key)

    rt_ooo.execute_request = _track_ooo  # type: ignore[method-assign]
    Orchestrator().run(
        SimpleNamespace(
            runtime=rt_ooo,
            root=rt_ooo.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 2},
        )
    )
    assert ooo_keys == ["held-out:seed:1"]

    # 2. Branch imported at end of Train (max_attempts=0, no train work left) transitions straight to held_out Val.
    rt_eot = _InProcessRuntime(
        tmp_path=tmp_path / "eot_branch",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    eot_state = dict(ooo_state, phase="train", held_out={}, held_out_eval_ids={}, held_out_done_ordinals={})
    rt_eot.import_round = lambda method: (1, eot_state)  # type: ignore[attr-defined]
    eot_val_keys: list[str] = []
    orig_exec_eot = rt_eot.execute_request

    def _track_eot(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req.get("split") == "val":
            eot_val_keys.append(str(req["key"]))
        return orig_exec_eot(req, managed_key)

    rt_eot.execute_request = _track_eot  # type: ignore[method-assign]
    Orchestrator().run(
        SimpleNamespace(
            runtime=rt_eot,
            root=rt_eot.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    assert eot_val_keys == ["held-out:seed:1"]

    # 3. Same-run resume also prunes legacy/unavailable digest markers (C5).
    legacy_key = _digest_key(SEED, "t1", "")
    rt_same = _InProcessRuntime(
        tmp_path=tmp_path / "same_resume",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    same_state = dict(
        ooo_state,
        phase="train",
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        digested=[legacy_key],
        digest_records={},
    )
    from corsi.algorithm.wallace.orchestrator import _Run

    rt_same.record(_frontier_key("wallace", 0), copy.deepcopy(same_state))
    rt_same.work_stream = lambda name, initial, window_size=None: SimpleNamespace(  # type: ignore[method-assign]
        index=1,
        pending=(),
        queued=(),
        cancel_pending=lambda: None,
    )
    same_runner = _Run(
        SimpleNamespace(runtime=rt_same, root=rt_same.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert legacy_key not in same_runner.state["digested"]
    same_runner.run()


def test_c2_branch_with_admitted_candidate_finalizes_imported_and_local_winners_cleanly(tmp_path: Path) -> None:
    """Branch importing a checkpoint with an already-admitted live candidate (no local terminal event):
    (1) when the imported candidate wins, finalizes via finish_selected using imported population;
    (2) when a new local candidate placed under the imported candidate wins, omits imported attachment
    and passes only local_retained to finish_candidate_search."""
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    def _build_imported_tree_state(rt: _InProcessRuntime) -> tuple[str, dict[str, Any]]:
        cand1_files = dict(
            _liteagent_seed_files(),
            **{"prompts/system.md": b"Improved candidate 1.\n"},
        )
        cand1_snap = "snap-imported-1"
        rt.snapshots[cand1_snap] = cand1_files
        rt.imported_population.add(cand1_snap)
        rt.eval_reports["e-seed-t1"] = _make_liteagent_eval_report(
            "e-seed-t1", rt.root_snapshot_id, "train", "t1", False, shell_output="fail", answer="0"
        )
        rt.eval_reports["e-seed-t2"] = _make_liteagent_eval_report(
            "e-seed-t2", rt.root_snapshot_id, "train", "t2", False, shell_output="fail", answer="0"
        )
        rt.eval_reports["e-c1-t1"] = _make_liteagent_eval_report(
            "e-c1-t1", cand1_snap, "train", "t1", True, shell_output="ok", answer="1"
        )
        rt.eval_reports["e-c1-t2"] = _make_liteagent_eval_report(
            "e-c1-t2", cand1_snap, "train", "t2", False, shell_output="fail", answer="0"
        )
        tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1), placement=PlacementRules())
        tree.plant_seed(
            rt.root_snapshot_id,
            {
                "t1": Observation(Tally(measured=1, passes=0), ("e-seed-t1",)),
                "t2": Observation(Tally(measured=1, passes=0), ("e-seed-t2",)),
            },
        )
        d1 = tree.draw()
        assert d1 is not None
        outcome1 = tree.place(
            d1.number,
            "attempt-00000001",
            cand1_snap,
            {
                "t1": Observation(Tally(measured=1, passes=1), ("e-c1-t1",)),
                "t2": Observation(Tally(measured=1, passes=0), ("e-c1-t2",)),
            },
        )
        assert not outcome1.node.dead
        state = dict(
            phase="train",
            tree=tree.to_state(),
            work={},
            attempts={
                "attempt-00000001": dict(
                    draw=d1.number,
                    base=SEED,
                    focus=["t1"],
                    ref="e-seed-t1",
                    snapshot=cand1_snap,
                    waiting_digest=False,
                    required_digests=[],
                    optimize_key="parent-opt-1",
                )
            },
            batches={},
            placements={
                "attempt-00000001": dict(
                    derived_from=SEED,
                    placed_under=SEED,
                    dead=False,
                    reason=outcome1.reason,
                    climbed=False,
                )
            },
            committed_decisions=["attempt-00000001"],
            episodes=4,
            stalled=0,
            admitted_snapshots={rt.root_snapshot_id: SEED, cand1_snap: "attempt-00000001"},
            held_out={},
            held_out_eval_ids={},
            held_out_done_ordinals={},
            held_out_failures=[],
            held_out_retries={},
            held_out_recovery_round=0,
            digested=[],
            digest_queue=[],
            digest_in_flight={},
            digest_retries={},
            digest_records={},
            digest_seq=0,
            wrapper=dict(prefix=[], suffix=[]),
            checkpoint_index=1,
            pending_checkpoint_index=None,
        )
        return cand1_snap, state

    # Case 1: Imported candidate wins (max_attempts=1 so no new draws; transitions straight to held-out Val).
    rt1 = _InProcessRuntime(
        tmp_path=tmp_path / "branch_imported_winner",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=("v1",),
        score_fn=lambda snap, _f, _sp, _t: (
            snap == "snap-imported-1",
            "ok" if snap == "snap-imported-1" else "fail",
            "1",
        ),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    cand1_snap, imp_state1 = _build_imported_tree_state(rt1)
    rt1.import_round = lambda method: (1, imp_state1)  # type: ignore[attr-defined]
    seen_ho_attempts: list[Any] = []
    orig_exec1 = rt1.execute_request

    def _track_ho1(req: dict[str, Any], managed_key: str) -> _ManagedResult:
        if req["kind"] == "evaluate" and req.get("split") == "val":
            seen_ho_attempts.append((req["snapshot_id"], req.get("attempt")))
        return orig_exec1(req, managed_key)

    rt1.execute_request = _track_ho1  # type: ignore[method-assign]
    out1 = Orchestrator().run(
        SimpleNamespace(
            runtime=rt1, root=rt1.root_snapshot_id, config={"gap": {"task_episodes": 1}, "held_out_episodes": 1}
        )
    )
    assert out1["selected"] == cand1_snap
    assert cand1_snap in out1["retained"]
    assert out1["selected_evaluation"] is not None
    # Imported candidate held-out request must NOT set attempt="attempt-00000001".
    assert (cand1_snap, None) in seen_ho_attempts

    # Case 2: New local candidate placed under the imported candidate wins -> commits cleanly without imported attachment.
    script_child = [
        {
            "tool_calls": [
                {
                    "id": "w1",
                    "name": "write_draft",
                    "arguments": {
                        "surface": "prompt_section",
                        "name": "system",
                        "text": "Child winner solving both t1 and t2.\n",
                    },
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "id": "c1",
                    "name": "commit_draft",
                    "arguments": {"draft": "d1", "explanation": "Solve t1 and t2"},
                }
            ]
        },
        {"content": "Done."},
    ]
    rt2 = _InProcessRuntime(
        tmp_path=tmp_path / "branch_local_winner",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=(),
        score_fn=lambda snap, files, _sp, tid: (
            b"Child winner" in files.get("prompts/system.md", b""),
            "ok",
            "1",
        ),
        proposer_scripts={"attempt-00000002": script_child},
        max_attempts=2,
        layout="liteagent",
    )
    _cand1_snap2, imp_state2 = _build_imported_tree_state(rt2)
    rt2.import_round = lambda method: (1, imp_state2)  # type: ignore[attr-defined]
    out2 = Orchestrator().run(
        SimpleNamespace(runtime=rt2, root=rt2.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert out2["selected_attempt"] == "attempt-00000002"
    assert out2["retained_attempts"] == ["attempt-00000002"]
    assert rt2.committed_decisions[-1]["attempt_id"] == "attempt-00000002"
    assert rt2.committed_decisions[-1]["attachments"] == {}


class _BranchC2Benchmark(_BaseC2Benchmark):
    """Offline binary benchmark for real branch.create Wallace C2 integration testing."""

    @classmethod
    def prepare(cls, config, context):
        _ = config
        from tests.support.benchmark import prepare_benchmark

        private = context.write_json("private/answer.json", {"answer": 1})
        tasks = [
            dict(task_id="train-1", content_id="c-t1", split="train", public_input={"prompt": "t1"}),
            dict(task_id="train-2", content_id="c-t2", split="train", public_input={"prompt": "t2"}),
            dict(task_id="val-1", content_id="c-v1", split="val", public_input={"prompt": "v1"}),
            dict(task_id="test-1", content_id="c-s1", split="test", public_input={"prompt": "s1"}),
        ]
        return prepare_benchmark(cls, tasks, private=[private], grading={"answer": private})

    def grade(self, task, output, *, timeout):
        _ = (task, timeout)
        payload = output.get("payload") if isinstance(output, dict) else output
        passed = int(payload.get("passed", 0)) if isinstance(payload, dict) else int(bool(payload))
        return dict(scores={"score": passed}, public_feedback={"passed": bool(passed)}, artifacts=[])


class _BranchC2Target(_BaseC2Target):
    """Deterministic target distinguishing seed, imported candidate, local overfit, and local winner."""

    def execute(self, snapshot_id, task, *, timeout):
        _ = timeout
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

        store = SnapshotStore(Path(self.runtime["directory"]), FileRules(lambda _: True, "branch-c2"))
        loaded = store.load(snapshot_id).files
        text = (
            loaded["prompts/system.md"].content.decode("utf-8", errors="replace")
            if "prompts/system.md" in loaded
            else ""
        )
        task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
        if "CAND_LOCAL_WINNER" in text:
            passed = 1
        elif "CAND_LOCAL_OVERFIT" in text:
            passed = 1 if task_id in ("train-1", "train-2") else 0
        elif "CAND_IMPORTED" in text:
            passed = 1 if task_id in ("train-1", "val-1", "test-1") else 0
        else:
            passed = 0
        return dict(
            status="completed",
            output={"passed": passed, "answer": "ok" if passed else "fail", "trace": []},
            elapsed=0.001,
        )


class _BranchC2Diagnoser:
    """Fast in-process DiagnoseOperator recording archive-backed wallace-digests."""

    permission = "readonly"
    execution_mode = "in_process"
    train_only_context = True
    retry_safe = True
    writes_insights = False
    required_capabilities = ()

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        return dict(config)

    def __init__(self, **_config):
        pass

    def run(self, request, ctx):
        from corsi.contracts.models import DiagnosisReport

        notes = getattr(request, "stage_notes", None) or {}
        batch = list(notes.get("wallace_digest_batch") or ())
        succeeded = [
            {
                "node_id": str(entry.get("node_id") or ""),
                "task_id": str(entry.get("task_id") or ""),
                "passed_episode": str(entry.get("passed_episode") or ""),
            }
            for entry in batch
        ]
        digests = [dict(row, digest="summary", digest_summary="summary") for row in succeeded]
        if getattr(ctx, "record", None) is not None:
            ctx.record("wallace-digests", {"digests": digests})
        parent_id = getattr(getattr(request, "parent", None), "snapshot_id", "wallace")
        return DiagnosisReport(
            parent_snapshot_id=str(parent_id),
            summary=f"digested {len(succeeded)}",
            findings=(),
            plan=json.dumps({"succeeded": succeeded, "failed": []}),
        )


class _BranchC2Optimizer:
    """Fast in-process EditOperator writing a configurable marker into prompts/system.md."""

    permission = "workspace_write"
    execution_mode = "in_process"
    retry_safe = True
    required_capabilities = ()

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        return {"marker": str(config.get("marker", "CAND_IMPORTED"))}

    def __init__(self, marker: str = "CAND_IMPORTED"):
        self.marker = marker

    def edit(self, workspace, request, ctx):
        _ = (request, ctx)
        workspace.write_bytes("prompts/system.md", f"{self.marker}: solve tasks carefully.\n".encode("utf-8"))
        return EditReceipt(summary=f"wrote {self.marker}")


@pytest.mark.usefixtures("local_component_checks")
def test_c2_real_branch_create_with_imported_and_local_live_candidates(recipe_config, tmp_path: Path) -> None:
    """Exercise Co-RSI's real create_run -> WallaceCheckpoint -> branch.create -> resume_run -> run.audit()
    with BOTH an imported live candidate and a newly admitted local live candidate in the child branch:
      - Branch A: imported candidate beats local live candidate on held-out Val (finish_selected + audit).
      - Branch B: local live candidate beats imported candidate on held-out Val (finish_candidate_search + audit)."""
    import yaml

    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.orchestration.runtime import OrchestrationRuntime
    from tests.support.paths import PROJECT
    from tests.support.recipe import resolve

    seed_dir = tmp_path / "seed"
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "agent.yaml").write_text(
        yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}),
        encoding="utf-8",
    )
    (seed_dir / "prompts/system.md").write_text("SEED_SOLVER: baseline.\n", encoding="utf-8")

    cfg = copy.deepcopy(recipe_config)
    cfg["target"]["source"] = str(seed_dir)
    cfg["target"]["include"] = ["agent.yaml", "prompts/**"]
    cfg["target"]["adapter"] = dict(module=__name__, name="_BranchC2Target", config={})
    cfg["scope"] = dict(editable=["agent.yaml", "prompts/**"], readonly=[], no_access=[])
    cfg["evaluation"]["repetitions"] = 1
    cfg["evaluation"]["benchmark"] = dict(module=__name__, name="_BranchC2Benchmark", config={})
    cfg["loop"].update(max_attempts=1, max_retries=0, stage_timeout=60, total_timeout=300)
    cfg["loop"].setdefault("budget", {})["price_file"] = str(
        PROJECT / "corsi/substrate/model/model_prices.example.yaml"
    )
    cfg["orchestrator"] = {
        "use": "wallace",
        "config": {
            "gap": {"task_episodes": 1, "strictness": 0.8, "first_checkpoint": 0.25, "triage_tolerance": 0.5},
            "sampling": {"focus_split": 2.0, "max_focus_tasks": 2},
            "placement": {"require_gain": False, "blank_root_net_passes": 1, "blank_root_loss_budget": None},
            "proposal_concurrency": 1,
            "window_size": 4,
            "held_out_top_k": 3,
            "held_out_episodes": 1,
            "held_out_training_weight": 0.25,
            "digester_concurrency": 2,
            "stall_draw_limit": 4,
        },
        "operators": {
            "select": {"use": "wallace_wrs_selector", "config": {}},
            "diagnose": {"module": __name__, "name": "_BranchC2Diagnoser", "config": {}},
            "optimize": {"module": __name__, "name": "_BranchC2Optimizer", "config": {"marker": "CAND_IMPORTED"}},
            "filter": {
                "use": "wallace_package_guard",
                "config": {"layout": "liteagent", "resource_policy": "declarative"},
            },
        },
    }

    # 1. Parent run admits attempt-00000001 (CAND_IMPORTED) as a live candidate and commits Wallace checkpoints.
    parent_dir = tmp_path / "parent_run"
    with create_run(resolve(cfg, tmp_path), run_dir=parent_dir) as parent_run:
        parent_result = parent_run.run()
        assert parent_result["status"] == "stopped"
        imported_snap = parent_result["selected_version"]
        assert imported_snap != parent_run.root_id

    listed = catalog.history(parent_dir)
    assert listed["checkpoints"], "Parent Wallace run must publish at least one checkpoint"
    latest_cp = listed["checkpoints"][-1]
    selection = dict(source_run_id=listed["source_run_id"], checkpoint_id=latest_cp["checkpoint_id"])

    # 2. Branch A: child imports CAND_IMPORTED, admits local live candidate CAND_LOCAL_OVERFIT,
    #    and CAND_IMPORTED wins held-out Val -> finish_selected succeeds & run.audit(CAND_IMPORTED) passes.
    child_a_dir = tmp_path / "child_imported_wins"
    branch.create(
        parent_dir,
        child_a_dir,
        selection=selection,
        overrides={
            "loop": {"max_attempts": 2},
            "orchestrator": {
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_BranchC2Optimizer",
                        "config": {"marker": "CAND_LOCAL_OVERFIT"},
                    }
                }
            },
        },
    )
    with resume_run(child_a_dir) as child_a:
        res_a = child_a.run()
        assert res_a["status"] == "stopped"
        assert res_a["selected_version"] == imported_snap
        assert imported_snap in res_a["versions"]
        # Verify child run actually admitted a local live attempt-00000002 alongside the imported candidate.
        term_a2 = OrchestrationRuntime(child_a._kernel).terminal("attempt-00000002")
        assert term_a2 is not None and term_a2["status"] == "search_decided"
        audit_a = child_a.audit(imported_snap)
        assert audit_a["complete"] is True
        assert audit_a["metrics"]["score"] == 1.0

    # 3. Branch B: child imports CAND_IMPORTED, admits local live candidate CAND_LOCAL_WINNER,
    #    and CAND_LOCAL_WINNER beats CAND_IMPORTED on held-out Val -> finish_candidate_search & audit pass.
    child_b_dir = tmp_path / "child_local_wins"
    branch.create(
        parent_dir,
        child_b_dir,
        selection=selection,
        overrides={
            "loop": {"max_attempts": 2},
            "orchestrator": {
                "operators": {
                    "optimize": {
                        "module": __name__,
                        "name": "_BranchC2Optimizer",
                        "config": {"marker": "CAND_LOCAL_WINNER"},
                    }
                }
            },
        },
    )
    with resume_run(child_b_dir) as child_b:
        res_b = child_b.run()
        assert res_b["status"] == "stopped"
        local_winner_snap = res_b["selected_version"]
        assert local_winner_snap not in (child_b.root_id, imported_snap)
        assert local_winner_snap in res_b["versions"]
        assert "selected_evaluation" in res_b
        assert isinstance(res_b["selected_evaluation"], dict)
        sel_ev_id = res_b["selected_evaluation"]["evaluation_id"]
        assert res_b["selected_search"]["evaluation"]["evaluation_id"] == sel_ev_id
        assert OrchestrationRuntime(child_b._kernel).evaluation_report(sel_ev_id)["split"] == "val"
        term_b2 = OrchestrationRuntime(child_b._kernel).terminal("attempt-00000002")
        assert term_b2 is not None and term_b2["status"] == "search_decided"
        assert term_b2["candidate"]["snapshot_id"] == local_winner_snap
        audit_b = child_b.audit(local_winner_snap)
        assert audit_b["complete"] is True
        assert audit_b["metrics"]["score"] == 1.0


def test_workstream_feedback_isolation_branch_startup_budget_and_frontier_replay(tmp_path: Path) -> None:
    """Verify WorkStream audit regressions stay closed:
    (1) DiagnoseInput.rollout and FilterInput.rollout are sanitized via operator_feedback();
    (2) BudgetExhausted in Select during branch startup closes the attempt and finalizes cleanly;
    (3) Crash between frontier write-ahead record and stream.commit replays the exact saved decision
        even if runtime.stop_reason() changes before resume."""
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.orchestrator import _Run
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    # 1. Train feedback isolation on DiagnoseInput.rollout and FilterInput.rollout.
    private_train_report = {
        "evaluation_id": "e-priv-t1",
        "snapshot_id": "snap-seed",
        "split": "train",
        "complete": True,
        "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "failed_stage": "grade",
                "reason": "PRIVATE_GOLD_DIAGNOSTIC_LEAK",
                "scores": {"correct": 0},
                "public_feedback": {
                    "summary": "wrong",
                    "execution_artifacts": {"secret.txt": "PRIVATE_ARTIFACT_LEAK"},
                },
                "calls": [
                    {"stage": "execute", "result": {"output": {"answer": "wrong", "trace": []}}},
                    {"stage": "grade", "result": {"output": {"gold": "PRIVATE_GOLD_ANSWER"}}},
                ],
            }
        ],
    }

    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.metric = "correct"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.options = {"digester_concurrency": 2, "proposal_concurrency": 1}
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    run.tree.plant_seed("snap-seed", {"t1": Observation(Tally(measured=1, passes=0), ("e-priv-t1",))})
    seed_files = _liteagent_seed_files()
    cand_files = dict(seed_files, **{"prompts/system.md": b"Improved prompt.\n"})
    snapshots = {"snap-seed": seed_files, "snap-1": cand_files}
    recorded_candidates: list[dict[str, Any]] = []
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        parent=lambda _aid: "snap-seed",
        evaluation_report=lambda _eid: copy.deepcopy(private_train_report),
        view=lambda sid: ScopeView(sid, dict(snapshots[sid])),
        state=SimpleNamespace(
            diff=lambda sid, against=None: UnifiedDiff(
                base_snapshot_id=str(against or ""), target_snapshot_id=str(sid), files=()
            )
        ),
        record_candidate=lambda *a, **kw: recorded_candidates.append({"args": a, "kw": kw}),
        finish_attempt=lambda *a, **kw: None,
    )
    run.search = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    run.state = {
        "attempts": {
            "attempt-00000001": {
                "draw": 1,
                "base": SEED,
                "focus": ["t1"],
                "ref": "e-priv-t1",
                "waiting_digest": True,
            }
        },
        "placements": {},
        "work": {},
        "admitted_hashes": {},
        "admitted_snapshots": {"snap-seed": SEED},
        "digest_queue": [
            {"key": "seed\x1ft1\x1f", "node_id": SEED, "task_id": "t1", "eval_id": "e-priv-t1", "priority": 0}
        ],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_records": {},
        "digest_seq": 0,
        "wrapper": {"prefix": [], "suffix": []},
    }

    diag_reqs = run._dispatch_digests()
    assert len(diag_reqs) == 1
    diag_rollout = diag_reqs[0]["request"].rollout
    diag_item = diag_rollout["items"][0]
    assert [c["stage"] for c in diag_item["calls"]] == ["execute"]
    assert "PRIVATE_GOLD_DIAGNOSTIC_LEAK" not in diag_item.get("reason", "")
    assert "PRIVATE_GOLD_ANSWER" not in json.dumps(diag_rollout)
    assert "execution_artifacts" not in (diag_item.get("public_feedback") or {})

    filter_reqs = run._operator_done(
        _ManagedResult(
            key="attempt-00000001:optimize", failed=False, value=(SimpleNamespace(snapshot_id="snap-1"), EditReceipt())
        ),
        "attempt-00000001",
        "optimize",
    )
    assert len(filter_reqs) == 1
    filter_rollout = filter_reqs[0]["request"].rollout
    filter_item = filter_rollout["items"][0]
    assert [c["stage"] for c in filter_item["calls"]] == ["execute"]
    assert "PRIVATE_GOLD_DIAGNOSTIC_LEAK" not in filter_item.get("reason", "")
    assert "PRIVATE_GOLD_ANSWER" not in json.dumps(filter_rollout)
    assert "execution_artifacts" not in (filter_item.get("public_feedback") or {})

    # 2. C3: BudgetExhausted in Select during branch startup (_Run.__init__) closes attempt and finalizes cleanly.
    rt_branch = _InProcessRuntime(
        tmp_path=tmp_path / "branch_startup_budget",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1", "t2"),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=2,
        layout="liteagent",
    )
    imp_snap = "snap-imp-1"
    rt_branch.snapshots[imp_snap] = dict(_liteagent_seed_files(), **{"prompts/system.md": b"Imported.\n"})
    rt_branch.imported_population.add(imp_snap)
    rt_branch.eval_reports["e-s-t1"] = _make_liteagent_eval_report(
        "e-s-t1", rt_branch.root_snapshot_id, "train", "t1", False, shell_output="f", answer="0"
    )
    rt_branch.eval_reports["e-s-t2"] = _make_liteagent_eval_report(
        "e-s-t2", rt_branch.root_snapshot_id, "train", "t2", False, shell_output="f", answer="0"
    )
    rt_branch.eval_reports["e-i-t1"] = _make_liteagent_eval_report(
        "e-i-t1", imp_snap, "train", "t1", True, shell_output="ok", answer="1"
    )
    rt_branch.eval_reports["e-i-t2"] = _make_liteagent_eval_report(
        "e-i-t2", imp_snap, "train", "t2", False, shell_output="f", answer="0"
    )
    imp_tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1), placement=PlacementRules())
    imp_tree.plant_seed(
        rt_branch.root_snapshot_id,
        {
            "t1": Observation(Tally(1, 0), ("e-s-t1",)),
            "t2": Observation(Tally(1, 0), ("e-s-t2",)),
        },
    )
    d_imp = imp_tree.draw()
    assert d_imp is not None
    p_imp = imp_tree.place(
        d_imp.number,
        "attempt-00000001",
        imp_snap,
        {
            "t1": Observation(Tally(1, 1), ("e-i-t1",)),
            "t2": Observation(Tally(1, 0), ("e-i-t2",)),
        },
    )
    imp_state = dict(
        phase="train",
        tree=imp_tree.to_state(),
        work={},
        attempts={
            "attempt-00000001": dict(
                draw=d_imp.number,
                base=SEED,
                focus=["t1"],
                ref="e-s-t1",
                snapshot=imp_snap,
                waiting_digest=False,
                required_digests=[],
            )
        },
        batches={},
        placements={
            "attempt-00000001": dict(
                derived_from=SEED, placed_under=SEED, dead=False, reason=p_imp.reason, climbed=False
            )
        },
        committed_decisions=["attempt-00000001"],
        episodes=4,
        stalled=0,
        admitted_snapshots={rt_branch.root_snapshot_id: SEED, imp_snap: "attempt-00000001"},
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=1,
        pending_checkpoint_index=None,
    )
    rt_branch.import_round = lambda _m: (1, imp_state)  # type: ignore[attr-defined]

    def _boom_select(*_a, **_kw):
        raise BudgetExhausted("token_limit")

    rt_branch.compute = _boom_select  # type: ignore[method-assign]
    branch_outcome = Orchestrator().run(
        SimpleNamespace(runtime=rt_branch, root=rt_branch.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert branch_outcome["reason"] == "budget_exhausted"
    assert branch_outcome["selected"] == imp_snap
    assert any(
        entry["attempt_id"] == "attempt-00000002"
        and entry["status"] == "failed"
        and entry["reason"] == "budget_exhausted"
        and entry.get("stage") == "select"
        for entry in rt_branch.finished_attempts
    )

    # 3. C2: Crash after frontier write-ahead record and before stream.commit replays exact saved decision
    #    even when runtime.stop_reason() changes before resume.
    rt_crash = _InProcessRuntime(
        tmp_path=tmp_path / "frontier_crash_replay",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    crashed_once = {"done": False}
    orig_ws = rt_crash.work_stream

    def _crashing_ws(name, initial, **kw):
        stream = orig_ws(name, initial, **kw)
        orig_commit = stream.commit

        def _crash_before_commit(**ckw):
            if name == "wallace" and stream.index == 0 and not crashed_once["done"]:
                crashed_once["done"] = True
                raise RuntimeError("simulated crash after frontier write before stream.commit")
            return orig_commit(**ckw)

        stream.commit = _crash_before_commit
        return stream

    rt_crash.work_stream = _crashing_ws  # type: ignore[method-assign]
    crash_ctx = SimpleNamespace(
        runtime=rt_crash,
        root=rt_crash.root_snapshot_id,
        config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
    )
    with pytest.raises(RuntimeError, match="simulated crash after frontier write"):
        Orchestrator().run(crash_ctx)

    # Frontier bundle at index 0 was durably persisted with the held-out successor, while stream.index stayed 0.
    from corsi.substrate.execution.supervisor import decode

    saved_bundle = rt_crash.load_record(_frontier_key("wallace", 0))
    assert isinstance(saved_bundle, dict) and saved_bundle.get("successors")
    expected_keys = [req["key"] for req in decode(saved_bundle["successors"])]
    assert expected_keys == ["held-out:seed:1"]

    # Simulate resume where stop_reason() is NOW active ("time_limit") BEFORE step 0 replays!
    replayed_commits: list[tuple[int, list[str], list[str]]] = []
    rt_resume = _InProcessRuntime(
        tmp_path=tmp_path / "frontier_crash_resume",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    rt_resume.records.update(copy.deepcopy(rt_crash.records))
    rt_resume._stop_reason = "time_limit"
    orig_ws_res = rt_resume.work_stream

    def _recording_ws(name, initial, **kw):
        stream = orig_ws_res(name, initial, **kw)
        orig_commit = stream.commit

        def _rec_commit(**ckw):
            replayed_commits.append(
                (
                    stream.index,
                    [r["key"] for r in (ckw.get("successors") or ())],
                    list(ckw.get("cancel") or ()),
                )
            )
            return orig_commit(**ckw)

        stream.commit = _rec_commit
        return stream

    rt_resume.work_stream = _recording_ws  # type: ignore[method-assign]
    resume_out = Orchestrator().run(
        SimpleNamespace(
            runtime=rt_resume,
            root=rt_resume.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    # Step 0 replayed the EXACT saved decision (["held-out:seed:1"], cancel=[]) matching frontier:0,
    # then step 1 cleanly observed stop_reason="time_limit" and finalized!
    assert replayed_commits[0] == (0, ["held-out:seed:1"], [])
    assert resume_out["reason"] == "time_limit"


class _BranchTriageTarget(_BaseC2Target):
    """Target where SEED already solves train-1 (so train-1 is never a focus task and always triggers
    fractional-halving triage inheritance from imported SEED evaluations in a branched child run)."""

    def execute(self, snapshot_id, task, *, timeout):
        _ = timeout
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

        store = SnapshotStore(Path(self.runtime["directory"]), FileRules(lambda _: True, "branch-triage"))
        loaded = store.load(snapshot_id).files
        text = (
            loaded["prompts/system.md"].content.decode("utf-8", errors="replace")
            if "prompts/system.md" in loaded
            else ""
        )
        task_id = task.task_id if hasattr(task, "task_id") else task["task_id"]
        if "CAND_LOCAL_WINNER" in text:
            passed = 1
        else:
            passed = 1 if task_id == "train-1" else 0
        return dict(
            status="completed",
            output={"passed": passed, "answer": "ok" if passed else "fail", "trace": []},
            elapsed=0.001,
        )


@pytest.mark.usefixtures("local_component_checks")
def test_real_branch_create_triage_inheritance_excludes_imported_reference_evaluations(
    recipe_config, tmp_path: Path
) -> None:
    """Bug #1 regression: in a real branch.create child run with task_episodes=2 / first_checkpoint=0.5,
    a local candidate inherits a non-focus task's imported evaluations via fractional-halving triage
    without failing Archive._validate_search_decision (imported evaluations only carry report, not plan)."""
    import yaml

    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.orchestration.runtime import OrchestrationRuntime
    from tests.support.paths import PROJECT
    from tests.support.recipe import resolve

    seed_dir = tmp_path / "seed_triage"
    (seed_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (seed_dir / "agent.yaml").write_text(
        yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}),
        encoding="utf-8",
    )
    (seed_dir / "prompts/system.md").write_text("SEED_SOLVER: baseline.\n", encoding="utf-8")

    cfg = copy.deepcopy(recipe_config)
    cfg["target"]["source"] = str(seed_dir)
    cfg["target"]["include"] = ["agent.yaml", "prompts/**"]
    cfg["target"]["adapter"] = dict(module=__name__, name="_BranchTriageTarget", config={})
    cfg["scope"] = dict(editable=["agent.yaml", "prompts/**"], readonly=[], no_access=[])
    cfg["evaluation"]["repetitions"] = 1
    cfg["evaluation"]["benchmark"] = dict(module=__name__, name="_BranchC2Benchmark", config={})
    cfg["loop"].update(max_attempts=1, max_retries=0, stage_timeout=60, total_timeout=300)
    cfg["loop"].setdefault("budget", {})["price_file"] = str(
        PROJECT / "corsi/substrate/model/model_prices.example.yaml"
    )
    cfg["orchestrator"] = {
        "use": "wallace",
        "config": {
            "gap": {"task_episodes": 2, "strictness": 0.8, "first_checkpoint": 0.5, "triage_tolerance": 0.5},
            "sampling": {"focus_split": 2.0, "max_focus_tasks": 1},
            "placement": {"require_gain": False, "blank_root_net_passes": 1, "blank_root_loss_budget": None},
            "proposal_concurrency": 1,
            "window_size": 4,
            "held_out_top_k": 3,
            "held_out_episodes": 1,
            "held_out_training_weight": 0.25,
            "digester_concurrency": 2,
            "stall_draw_limit": 4,
        },
        "operators": {
            "select": {"use": "wallace_wrs_selector", "config": {}},
            "diagnose": {"module": __name__, "name": "_BranchC2Diagnoser", "config": {}},
            "optimize": {"module": __name__, "name": "_BranchC2Optimizer", "config": {"marker": "CAND_LOCAL_WINNER"}},
            "filter": {
                "use": "wallace_package_guard",
                "config": {"layout": "liteagent", "resource_policy": "declarative"},
            },
        },
    }

    parent_dir = tmp_path / "parent_triage"
    with create_run(resolve(cfg, tmp_path), run_dir=parent_dir) as parent_run:
        parent_result = parent_run.run()
        assert parent_result["status"] == "stopped"

    listed = catalog.history(parent_dir)
    # Checkpoint 0 is published right after SEED settles while phase == "train".
    seed_cp = listed["checkpoints"][0]
    selection = dict(source_run_id=listed["source_run_id"], checkpoint_id=seed_cp["checkpoint_id"])

    child_dir = tmp_path / "child_triage"
    branch.create(
        parent_dir,
        child_dir,
        selection=selection,
        overrides={"loop": {"max_attempts": 1}},
    )
    with resume_run(child_dir) as child_run:
        res = child_run.run()
        assert res["status"] == "stopped"
        local_winner = res["selected_version"]
        assert local_winner != child_run.root_id
        rt = OrchestrationRuntime(child_run._kernel)
        term = rt.terminal("attempt-00000002")
        assert term is not None and term["status"] == "search_decided"
        # Provenance must confirm triage inheritance from imported SEED evaluations actually occurred!
        prov = rt.load_record("wallace:attempt-00000002:provenance")
        assert isinstance(prov, dict) and "train-1" in (prov.get("inherited") or {}), (
            f"Expected triage inheritance on train-1 from imported SEED, got provenance={prov}"
        )
        # Imported evaluation IDs must not be passed as local reference_evaluations.
        init_rec = rt.load_record("wallace:initial:wallace")
        assert isinstance(init_rec, dict)
        imported_evals = set((init_rec.get("state") or {}).get("imported_evaluations") or ())
        assert imported_evals
        decision_refs = (term.get("search_decision") or {}).get("reference_evaluations") or ()
        ref_eval_ids = {row["evaluation_id"] if isinstance(row, dict) else str(row) for row in decision_refs}
        assert not (ref_eval_ids & imported_evals)
        audit = child_run.audit(local_winner)
        assert audit["complete"] is True
        assert audit["metrics"]["score"] == 1.0


def test_resume_branch_initial_stop_reason_finish_idempotency_recovery_and_digest_dispatch(tmp_path: Path) -> None:
    """Regression suite for adversarial review bugs #2-#7:
    - Bug #2: Resuming a branched run after stop_reason reuses persisted wallace:initial:wallace
      without re-running _rebuild_imported_work() or causing an initial identity conflict.
    - Bug #3 & #5: Stop reason persisted in frontier state survives resume even when runtime.stop_reason()
      is None, preventing held-out recovery launch and held_out_failures RuntimeError.
    - Bug #4: _finish() skips already-terminated attempts, supplies explicit deterministic stage,
      and does not rewrite wallace:selection if already recorded.
    - Bug #6: Completed wallace-held-out-recovery-1 state is restored even when runtime.stop_reason()
      is truthy on resume, and write-ahead recovery bundles replay before breaking on stop_reason.
    - Bug #7: _dispatch_digests() tolerates missing anchor evaluation_report and _refill() immediately
      promotes waiting draws in the same pass."""
    from corsi.algorithm.wallace.config import normalize_config
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.orchestrator import _initial_key, _Run
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    # --- Bug #2: Branch resume reuses saved wallace:initial:wallace even when stop_reason() is active ---
    rt_b2 = _InProcessRuntime(
        tmp_path=tmp_path / "bug2_branch_resume",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    seeded_b2 = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    seeded_b2.plant_seed(rt_b2.root_snapshot_id, {"t1": Observation(Tally(measured=1, passes=1), ("e-t1",))})
    imp_state_b2 = dict(
        phase="held_out",
        tree=seeded_b2.to_state(),
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={rt_b2.root_snapshot_id: SEED},
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        checkpoint_index=1,
        pending_checkpoint_index=None,
    )
    rt_b2.import_round = lambda _m: (1, copy.deepcopy(imp_state_b2))  # type: ignore[attr-defined]
    saved_req = dict(kind="evaluate", key="held-out:seed:1", snapshot_id=rt_b2.root_snapshot_id, split="val")
    saved_init_state = dict(imp_state_b2, work={"held-out:seed:1": ["held_out", SEED, None, 1]})
    from corsi.kernel.dispatch.worker import encode

    rt_b2.record(
        _initial_key("wallace"),
        {"requests": encode([saved_req]), "state": copy.deepcopy(saved_init_state), "stop_reason": None},
    )
    rt_b2._stop_reason = "budget_exhausted"
    seen_initial_keys: list[list[str]] = []

    def _capture_ws_b2(name, initial, window_size=None):
        seen_initial_keys.append([r["key"] for r in initial])
        return SimpleNamespace(index=0, pending=(), queued=(), cancel_pending=lambda: None)

    rt_b2.work_stream = _capture_ws_b2  # type: ignore[method-assign]
    runner_b2 = _Run(
        SimpleNamespace(
            runtime=rt_b2,
            root=rt_b2.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    assert seen_initial_keys == [["held-out:seed:1"]]
    out_b2 = runner_b2.run()
    assert out_b2["reason"] == "budget_exhausted"

    # --- Bug #3 & #5: Persisted stop_reason in frontier state survives resume when runtime.stop_reason() is None ---
    rt_b3 = _InProcessRuntime(
        tmp_path=tmp_path / "bug3_stop_reason",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    stopped_state = dict(
        imp_state_b2,
        phase="held_out",
        held_out_failures=[(SEED, 1)],
        stop_reason="cancelled",
    )
    rt_b3.record(
        _frontier_key("wallace", 0),
        {
            "__wallace_frontier_bundle__": 1,
            "state": copy.deepcopy(stopped_state),
            "successors": encode([]),
            "cancel": ["held-out:seed:1"],
            "stop_reason": "cancelled",
            "publish_idx": None,
        },
    )
    opened_streams_b3: list[str] = []

    def _ws_b3(name, initial, window_size=None):
        opened_streams_b3.append(name)
        return SimpleNamespace(index=1, pending=(), queued=(), cancel_pending=lambda: None)

    rt_b3.work_stream = _ws_b3  # type: ignore[method-assign]
    # runtime.stop_reason() is None on resume, yet persisted "cancelled" must prevent recovery & RuntimeError!
    out_b3 = Orchestrator().run(
        SimpleNamespace(
            runtime=rt_b3,
            root=rt_b3.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    assert out_b3["reason"] == "cancelled"
    assert opened_streams_b3 == ["wallace"]

    # --- Bug #4: _finish() skips already-terminated attempts, supplies explicit stage, preserves wallace:selection ---
    rt_b4 = _InProcessRuntime(
        tmp_path=tmp_path / "bug4_finish_idempotent",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    rt_b4.record("wallace:selection", {"status": "already_recorded"})
    pre_terminated = {"attempt-00000001": {"status": "failed", "reason": "budget_exhausted"}}
    rt_b4.terminal = lambda aid: pre_terminated.get(aid)  # type: ignore[method-assign]
    runner_b4 = object.__new__(_Run)
    runner_b4.runtime = rt_b4
    runner_b4.root = rt_b4.root_snapshot_id
    runner_b4.metric = "correct"
    runner_b4.tasks = ("t1",)
    runner_b4.val_tasks = ()
    runner_b4.options = {"held_out_top_k": 3, "held_out_episodes": 0, "held_out_training_weight": 0.25}
    runner_b4.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    runner_b4.tree.plant_seed(rt_b4.root_snapshot_id, {"t1": Observation(Tally(1, 0), ("e-t1",))})
    runner_b4._stop_reason = "budget_exhausted"
    runner_b4.state = dict(
        phase="train",
        tree=runner_b4.tree.to_state(),
        attempts={
            "attempt-00000001": {"draw": None, "waiting_digest": True},
            "attempt-00000002": {"draw": None, "waiting_digest": True},
            "attempt-00000003": {"draw": None, "waiting_digest": False},
            "attempt-00000004": {"draw": None, "waiting_digest": False, "snapshot": "snap-4"},
        },
        placements={},
        committed_decisions=[],
        episodes=2,
        stalled=0,
        imported_nodes=[],
        held_out={},
        held_out_eval_ids={},
        held_out_failures=[],
        stop_reason="budget_exhausted",
    )
    runner_b4._finish()
    finished_by_id = {entry["attempt_id"]: entry for entry in rt_b4.finished_attempts}
    assert "attempt-00000001" not in finished_by_id
    assert finished_by_id["attempt-00000002"]["stage"] == "diagnose"
    assert finished_by_id["attempt-00000003"]["stage"] == "optimize"
    assert finished_by_id["attempt-00000004"]["stage"] == "evaluate"
    assert rt_b4.load_record("wallace:selection") == {"status": "already_recorded"}

    # --- Bug #6: Completed recovery stream state is restored even if runtime.stop_reason() is active ---
    rt_b6 = _InProcessRuntime(
        tmp_path=tmp_path / "bug6_recovery_restore",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=0,
        layout="liteagent",
    )
    main_done_state = dict(imp_state_b2, phase="held_out", held_out_failures=[(SEED, 1)], held_out_recovery_round=0)
    rec_done_state = dict(
        imp_state_b2,
        phase="held_out",
        held_out={SEED: {"v1": [True]}},
        held_out_eval_ids={SEED: ["e-rec-val-1"]},
        held_out_done_ordinals={SEED: [1]},
        held_out_failures=[],
        held_out_recovery_round=1,
    )
    rt_b6.record(_frontier_key("wallace", 0), copy.deepcopy(main_done_state))
    rt_b6.record(
        _initial_key("wallace-held-out-recovery-1"),
        {"requests": encode([saved_req]), "state": copy.deepcopy(main_done_state)},
    )
    rt_b6.record(_frontier_key("wallace-held-out-recovery-1", 0), copy.deepcopy(rec_done_state))
    rt_b6._stop_reason = "budget_exhausted"
    opened_b6: list[str] = []

    def _ws_b6(name, initial, window_size=None):
        opened_b6.append(name)
        return SimpleNamespace(index=1, pending=(), queued=(), cancel_pending=lambda: None)

    rt_b6.work_stream = _ws_b6  # type: ignore[method-assign]
    out_b6 = Orchestrator().run(
        SimpleNamespace(
            runtime=rt_b6,
            root=rt_b6.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    assert opened_b6 == ["wallace", "wallace-held-out-recovery-1"]
    assert out_b6["selected_evaluation"] == "e-rec-val-1"
    sel_b6 = rt_b6.load_record("wallace:selection")
    assert sel_b6["status"] == "completed"

    # --- Bug #7: Missing anchor evaluation_report fails closed and _refill() promotes waiting draw in same pass ---
    runner_b7 = object.__new__(_Run)
    runner_b7.root = "snap-seed"
    runner_b7.metric = "correct"
    runner_b7.tasks = ("t1",)
    runner_b7.val_tasks = ()
    runner_b7.options = normalize_config({"digester_concurrency": 2, "proposal_concurrency": 1})
    runner_b7.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    runner_b7.tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-missing-anchor",))})
    good_report = _make_liteagent_eval_report(
        "e-item", "snap-seed", "train", "t1", False, shell_output="fail", answer="0"
    )

    def _eval_report_b7(eid: str) -> dict[str, Any]:
        if eid == "e-missing-anchor":
            raise KeyError("anchor report missing")
        return copy.deepcopy(good_report)

    runner_b7.runtime = SimpleNamespace(
        config={"run_seed": 0},
        stop_reason=lambda: None,
        evaluation_report=_eval_report_b7,
        view=lambda sid: ScopeView(sid, dict(_liteagent_seed_files())),
        state=SimpleNamespace(diff=lambda sid, against=None: UnifiedDiff(str(against or ""), str(sid), ())),
        max_attempts=1,
    )
    runner_b7.search = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    runner_b7.state = dict(
        phase="train",
        tree=runner_b7.tree.to_state(),
        work={},
        attempts={
            "attempt-00000001": dict(
                draw=1,
                base=SEED,
                focus=["t1"],
                ref="e-item",
                waiting_digest=True,
                required_digests=["seed\x1ft1\x1f"],
            )
        },
        batches={},
        placements={},
        committed_decisions=[],
        admitted_snapshots={"snap-seed": SEED},
        digested=[],
        digest_queue=[{"key": "seed\x1ft1\x1f", "node_id": SEED, "task_id": "t1", "eval_id": "e-item", "priority": 0}],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
    )
    promoted = runner_b7._refill()
    assert len(promoted) == 1
    assert promoted[0]["slot"] == "optimize"
    assert promoted[0]["key"] == "attempt-00000001:optimize"
    assert runner_b7.state["attempts"]["attempt-00000001"]["waiting_digest"] is False


def test_adversarial_round2_pending_frontier_stop_persistence_branch_stop_digest_loop_and_ghost_parent(
    tmp_path: Path,
) -> None:
    """Regression suite for adversarial round-2 findings (#2-#6 + SEED stop handling):
    - Round2 #2: Crash between record(frontier) and stream.commit() preserves committed live winner
      when wait_completed() raises BudgetExhausted on resume.
    - Round2 #3: BudgetExhausted persists wallace:stop before finish_attempt(), so resume with
      runtime.stop_reason() is None skips re-running in-flight attempts and preserves stop reason.
    - Round2 #4: Branch startup with active runtime.stop_reason() persists stop reason into
      wallace:initial:wallace and wallace:stop instead of falsely finishing as wallace_search_done.
    - Round2 #5: _dispatch_digests() with digester_concurrency=1 loops past unreadable slice entries
      to dispatch remaining valid digest_queue entries in the same call.
    - Round2 #6: _rebuild_imported_work() marks parent-rejected placements in imported_nodes so
      branched runs do not dispatch ghost digester calls.
    - Minor #2: _settle(SEED) with 0 measured episodes under active stop_reason() returns cleanly."""
    from corsi.algorithm.wallace.config import normalize_config
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.orchestrator import _MAX_DIGEST_RETRIES, _initial_key, _Run
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree
    from corsi.kernel.dispatch.worker import encode

    # --- Round2 #2: Uncommitted write-ahead frontier bundle survives BudgetExhausted inside wait_completed() ---
    rt_r2 = _InProcessRuntime(
        tmp_path=tmp_path / "r2_pending_frontier",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    cand_snap = "snap-committed-winner"
    rt_r2.snapshots[cand_snap] = dict(_liteagent_seed_files(), **{"prompts/system.md": b"Winner.\n"})
    tree_pre = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    tree_pre.plant_seed(rt_r2.root_snapshot_id, {"t1": Observation(Tally(1, 0), ("e-seed",))})
    draw1 = tree_pre.draw()
    assert draw1 is not None
    tree_post = SearchTree.from_state(tree_pre.to_state())
    outcome1 = tree_post.place(draw1.number, "attempt-00000001", cand_snap, {"t1": Observation(Tally(1, 1), ("e-c1",))})
    assert not outcome1.node.dead
    rt_r2.terminal = lambda aid: (  # type: ignore[method-assign]
        {"status": "search_decided"} if aid == "attempt-00000001" else None
    )
    pre_state = dict(
        phase="train",
        tree=tree_pre.to_state(),
        work={"attempt-00000001:episode:0:1": ["episode", "attempt-00000001", "t1", 1]},
        attempts={
            "attempt-00000001": dict(draw=draw1.number, base=SEED, focus=["t1"], ref="e-seed", snapshot=cand_snap)
        },
        batches={},
        placements={},
        committed_decisions=[],
        episodes=2,
        stalled=0,
        imported_nodes=[],
        imported_evaluations=[],
        admitted_snapshots={rt_r2.root_snapshot_id: SEED},
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        stop_reason=None,
        checkpoint_index=1,
        pending_checkpoint_index=None,
    )
    post_state = dict(
        pre_state,
        tree=tree_post.to_state(),
        work={},
        placements={
            "attempt-00000001": dict(
                derived_from=SEED, placed_under=SEED, dead=False, reason=outcome1.reason, climbed=False
            )
        },
        committed_decisions=["attempt-00000001"],
        admitted_snapshots={rt_r2.root_snapshot_id: SEED, cand_snap: "attempt-00000001"},
    )
    # Stream is still at index 1 (pre_state came from index 0), while write-ahead bundle at index 1 already saved post_state.
    rt_r2.record(_frontier_key("wallace", 0), copy.deepcopy(pre_state))
    rt_r2.record(
        _frontier_key("wallace", 1),
        {
            "__wallace_frontier_bundle__": 1,
            "state": copy.deepcopy(post_state),
            "successors": encode([]),
            "cancel": [],
            "stop_reason": None,
            "publish_idx": None,
        },
    )
    rt_r2._stop_reason = "deadline"

    def _ws_r2(name, initial, window_size=None):
        def _boom_wait():
            raise BudgetExhausted("deadline")

        return SimpleNamespace(
            index=1,
            pending=("attempt-00000001:episode:0:1",),
            queued=(),
            wait_completed=_boom_wait,
            cancel_pending=lambda: None,
        )

    rt_r2.work_stream = _ws_r2  # type: ignore[method-assign]
    out_r2 = Orchestrator().run(
        SimpleNamespace(runtime=rt_r2, root=rt_r2.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert out_r2["reason"] == "deadline"
    assert out_r2["selected_attempt"] == "attempt-00000001"
    stop_r2 = rt_r2.load_record("wallace:stop")
    assert isinstance(stop_r2, dict) and stop_r2["reason"] == "deadline" and isinstance(stop_r2.get("state"), dict)

    # --- Round2 #3: Persisted wallace:stop prevents re-executing pending attempt on resume with stop_reason=None ---
    rt_r3 = _InProcessRuntime(
        tmp_path=tmp_path / "r2_wallace_stop_resume",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    rt_r3.record(_frontier_key("wallace", 0), copy.deepcopy(pre_state))
    rt_r3.record("wallace:stop", {"reason": "cancelled"})
    rt_r3.terminal = lambda aid: {"status": "failed", "reason": "cancelled"} if aid == "attempt-00000001" else None  # type: ignore[method-assign]
    wait_called = {"count": 0}

    def _ws_r3(name, initial, window_size=None):
        def _never_call():
            wait_called["count"] += 1
            raise AssertionError("Must not execute pending stream work after wallace:stop")

        return SimpleNamespace(
            index=1,
            pending=("attempt-00000001:episode:0:1",),
            queued=(),
            wait_completed=_never_call,
            cancel_pending=lambda: None,
        )

    rt_r3.work_stream = _ws_r3  # type: ignore[method-assign]
    out_r3 = Orchestrator().run(
        SimpleNamespace(runtime=rt_r3, root=rt_r3.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert wait_called["count"] == 0
    assert out_r3["reason"] == "cancelled"
    assert rt_r3.finished_attempts == []

    # --- Round2 #4: Branch startup with active runtime.stop_reason() persists stop reason ---
    rt_r4 = _InProcessRuntime(
        tmp_path=tmp_path / "r2_branch_startup_stop",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=("v1",),
        score_fn=lambda _s, _f, _sp, _t: (True, "ok", "1"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    rt_r4.import_round = lambda _m: (1, copy.deepcopy(dict(pre_state, work={}, attempts={})))  # type: ignore[attr-defined]
    rt_r4._stop_reason = "cancelled"
    _Run(
        SimpleNamespace(
            runtime=rt_r4,
            root=rt_r4.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    stop_r4 = rt_r4.load_record("wallace:stop")
    assert isinstance(stop_r4, dict) and stop_r4["reason"] == "cancelled" and isinstance(stop_r4.get("state"), dict)
    init_r4 = rt_r4.load_record(_initial_key("wallace"))
    assert init_r4["stop_reason"] == "cancelled"
    # Resume with runtime.stop_reason() cleared must still finalize as "cancelled", not "wallace_search_done".
    rt_r4._stop_reason = None
    out_r4 = Orchestrator().run(
        SimpleNamespace(
            runtime=rt_r4,
            root=rt_r4.root_snapshot_id,
            config={"gap": {"task_episodes": 1}, "held_out_episodes": 1},
        )
    )
    assert out_r4["reason"] == "cancelled"

    # --- Round2 #5: _dispatch_digests() with digester_concurrency=1 loops past failed slice to dispatch valid entry ---
    runner_r5 = object.__new__(_Run)
    runner_r5.root = "snap-seed"
    runner_r5.metric = "correct"
    runner_r5.tasks = ("t1", "t2")
    runner_r5.val_tasks = ()
    runner_r5.options = normalize_config({"digester_concurrency": 1, "proposal_concurrency": 1})
    runner_r5.tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1), placement=PlacementRules())
    runner_r5.tree.plant_seed(
        "snap-seed",
        {
            "t1": Observation(Tally(1, 0), ("e-bad",)),
            "t2": Observation(Tally(1, 0), ("e-good",)),
        },
    )
    good_rep_r5 = _make_liteagent_eval_report(
        "e-good", "snap-seed", "train", "t2", False, shell_output="fail", answer="0"
    )

    def _eval_r5(eid: str) -> dict[str, Any]:
        if eid == "e-bad":
            raise KeyError("missing report")
        return copy.deepcopy(good_rep_r5)

    runner_r5.runtime = SimpleNamespace(
        config={"run_seed": 0},
        stop_reason=lambda: None,
        evaluation_report=_eval_r5,
        view=lambda sid: ScopeView(sid, dict(_liteagent_seed_files())),
    )
    runner_r5.state = dict(
        attempts={"attempt-00000001": dict(draw=1, base=SEED, focus=["t1", "t2"], ref="e-good", waiting_digest=True)},
        placements={},
        work={},
        imported_nodes=[],
        digested=[],
        digest_queue=[
            {"key": "seed\x1ft1\x1f", "node_id": SEED, "task_id": "t1", "eval_id": "e-bad", "priority": 0},
            {"key": "seed\x1ft2\x1f", "node_id": SEED, "task_id": "t2", "eval_id": "e-good", "priority": 0},
        ],
        digest_in_flight={},
        digest_retries={},
        digest_records={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
    )
    dispatched_r5 = runner_r5._dispatch_digests()
    assert len(dispatched_r5) == 1
    assert dispatched_r5[0]["slot"] == "diagnose"
    assert [e["task_id"] for e in dispatched_r5[0]["request"].stage_notes["wallace_digest_batch"]] == ["t2"]
    assert runner_r5.state["digest_retries"]["seed\x1ft1\x1f"] == _MAX_DIGEST_RETRIES

    # --- Round2 #6: Parent-rejected placements are added to imported_nodes so no ghost digester runs ---
    rt_r6 = _InProcessRuntime(
        tmp_path=tmp_path / "r2_ghost_parent_rejected",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=1,
        layout="liteagent",
    )
    rt_r6.eval_reports["e-seed"] = _make_liteagent_eval_report(
        "e-seed", rt_r6.root_snapshot_id, "train", "t1", False, shell_output="fail", answer="0"
    )
    rejected_parent_state = dict(
        pre_state,
        work={},
        attempts={"attempt-00000001": dict(draw=1, base=SEED, focus=["t1"], ref="e-seed", snapshot=None)},
        placements={"attempt-00000001": dict(rejected=True, reason="package_guard_rejected")},
        digest_queue=[{"key": "seed\x1ft1\x1f", "node_id": SEED, "task_id": "t1", "eval_id": "e-seed", "priority": 1}],
    )
    rt_r6.import_round = lambda _m: (1, copy.deepcopy(rejected_parent_state))  # type: ignore[attr-defined]
    runner_r6 = _Run(SimpleNamespace(runtime=rt_r6, root=rt_r6.root_snapshot_id, config={"gap": {"task_episodes": 1}}))
    assert "attempt-00000001" in runner_r6.state["imported_nodes"]
    assert runner_r6._dispatch_digests() == []

    # --- Minor #2: _settle(SEED) with 0 measured episodes under active stop_reason() returns cleanly ---
    runner_m2 = object.__new__(_Run)
    runner_m2.runtime = SimpleNamespace(stop_reason=lambda: "deadline")
    runner_m2.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules())
    runner_m2.state = dict(
        batches={
            SEED: dict(snapshot="snap-seed", tasks={"t1": dict(checkpoint=1, pending=0, episodes=[(1, "e1", None)])})
        }
    )
    runner_m2._settle(SEED)
    assert runner_m2.tree.node(SEED) is None

    # --- Round3 #1: Mid-step _refill() BudgetExhausted persists wallace:stop WITH in-memory settled winner ---
    rt_mid = _InProcessRuntime(
        tmp_path=tmp_path / "r3_midstep_refill_stop",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=2,
        layout="liteagent",
    )
    rt_mid.snapshots[cand_snap] = dict(_liteagent_seed_files(), **{"prompts/system.md": b"Winner.\n"})
    rt_mid.terminal = lambda aid: {"status": "search_decided"} if aid == "attempt-00000001" else None  # type: ignore[method-assign]
    rt_mid.record(_frontier_key("wallace", 0), copy.deepcopy(pre_state))
    # Simulate _refill() after attempt-00000001 was already settled in-memory (post_state) hitting BudgetExhausted on draw 2.
    mid_runner = object.__new__(_Run)
    mid_runner.runtime = rt_mid
    mid_runner.root = rt_mid.root_snapshot_id
    mid_runner.metric = "correct"
    mid_runner.tasks = ("t1",)
    mid_runner.val_tasks = ()
    mid_runner.options = normalize_config({"proposal_concurrency": 2, "digester_concurrency": 1})
    mid_runner.state = copy.deepcopy(post_state)
    mid_runner.tree = SearchTree.from_state(post_state["tree"])
    mid_runner._stop_reason = None

    def _boom_select_mid(*_a, **_kw):
        rt_mid._stop_reason = "cancelled"
        raise BudgetExhausted("cancelled")

    rt_mid.compute = _boom_select_mid  # type: ignore[method-assign]
    with pytest.raises(BudgetExhausted):
        mid_runner._refill()
    # Crash happened BEFORE frontier:1 or run:finished was written; resume with runtime.stop_reason()=None!
    rt_mid._stop_reason = None
    rt_mid.work_stream = lambda name, initial, window_size=None: SimpleNamespace(  # type: ignore[method-assign]
        index=1,
        pending=("attempt-00000001:episode:0:1",),
        queued=(),
        wait_completed=lambda: (_ for _ in ()).throw(AssertionError("Must not re-run pending work")),
        cancel_pending=lambda: None,
    )
    out_mid = Orchestrator().run(
        SimpleNamespace(runtime=rt_mid, root=rt_mid.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert out_mid["reason"] == "cancelled"
    assert out_mid["selected_attempt"] == "attempt-00000001"

    # --- Round3 #2: Branch startup crash between wallace:stop and wallace:initial:wallace does not re-run rebuild ---
    rt_bs = _InProcessRuntime(
        tmp_path=tmp_path / "r3_branch_stop_before_initial",
        root_files=_liteagent_seed_files(),
        train_tasks=("t1",),
        val_tasks=(),
        score_fn=lambda _s, _f, _sp, _t: (False, "fail", "0"),
        proposer_scripts={},
        max_attempts=2,
        layout="liteagent",
    )
    rt_bs.import_round = lambda _m: (1, copy.deepcopy(dict(pre_state, work={}, attempts={})))  # type: ignore[attr-defined]
    rt_bs.record("wallace:stop", {"reason": "cancelled", "state": copy.deepcopy(dict(pre_state, work={}, attempts={}))})
    select_calls_bs = {"count": 0}
    orig_compute_bs = rt_bs.compute

    def _forbid_select_bs(*a, **kw):
        select_calls_bs["count"] += 1
        return orig_compute_bs(*a, **kw)

    rt_bs.compute = _forbid_select_bs  # type: ignore[method-assign]
    out_bs = Orchestrator().run(
        SimpleNamespace(runtime=rt_bs, root=rt_bs.root_snapshot_id, config={"gap": {"task_episodes": 1}})
    )
    assert select_calls_bs["count"] == 0
    assert out_bs["reason"] == "cancelled"
