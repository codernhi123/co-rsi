# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed Co-RSI orchestrator for Wallace RSI tree search, batched digestion, and held-out selection.

Reference repository:
    URL: https://github.com/openJiuwen-ai/agent-core
    Version: branch ``feat/agent-proposer`` (commit ``943fcdf4dff49067aa3caa1c2a778ba2b96d9408``)
    Core reference files (under ``openjiuwen/rsi/harness_rsi/wallace_harness/``):
        - ``tree_engine.py``
        - ``ingredient/tree.py``
        - ``ingredient/wrs.py``
        - ``ingredient/episodes.py``
        - ``ingredient/placement.py``
        - ``ingredient/held_out.py``
        - ``ingredient/busy.py``
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from corsi.contracts.models import DiagnosisReport, VersionSummary
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_seed
from corsi.substrate.execution.supervisor import decode
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .checkpoint import collect_wallace_snapshots
from .config import normalize_config, prepare, validate_loop
from .digester.cleaner import find_wrapper
from .digester.trace_adapter import extract_task_prompt
from .lineage import compute_node_diff, lineage_payload, read_edits, read_notes
from .measurement import GapRules, Tally, measurement_step
from .sampling import SamplingRules
from .search_tree import draw_node_id, render_search_tree, tree_view
from .selection import finalists, rank_finalists
from .tree import BLANK_ROOT, SEED, Observation, PlacementRules, SearchTree

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop"]

logger = logging.getLogger(__name__)

configurable_operators = ("select", "diagnose", "optimize", "filter")
required_training_splits = frozenset({"train"})

_PASSED_DIGESTS_PER_TASK = 2
_MAX_DIGEST_RETRIES = 2
_MAX_HELD_OUT_RETRIES = 1
_DIGEST_KEY_SEP = "\x1f"


def _digest_key(node_id: str, task_id: str, passed_episode: str = "") -> str:
    return f"{node_id}{_DIGEST_KEY_SEP}{task_id}{_DIGEST_KEY_SEP}{passed_episode}"


def _content_hash(files: dict[str, bytes]) -> str:
    """Deterministic SHA-256 over visible candidate files, independent of edit parent."""
    digest = hashlib.sha256()
    for path in sorted(files):
        raw = files.get(path, b"")
        digest.update(path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(raw)
        digest.update(b"\x00")
    return digest.hexdigest()


class Orchestrator:
    """Wallace RSI managed search orchestrator."""

    @staticmethod
    def run(ctx):
        return _Run(ctx).run()


class _Run:
    def __init__(self, ctx) -> None:
        self.runtime = ctx.runtime
        self.root = ctx.root
        self.metric = self.runtime.config.get("primary_metric")
        eval_options = decode(self.runtime.config.get("evaluation_options", {}))
        repetitions = eval_options.get("repetitions", 1) if isinstance(eval_options, dict) else 1
        if self.metric is None or repetitions != 1:
            raise InvalidEvaluationResult("Wallace RSI expects one binary observation per managed evaluation")
        self.tasks = tuple(sorted(task.task_id for task in self.runtime.tasks if task.split == "train"))
        if not self.tasks:
            raise InvalidEvaluationResult("Wallace RSI needs Train tasks to measure")
        self.val_tasks = tuple(sorted(task.task_id for task in self.runtime.tasks if task.split == "val"))
        self.options = normalize_config(dict(ctx.config))
        sampling_cfg = dict(self.options.get("sampling", {}))
        sampling_cfg["random_seed"] = runtime_seed(self.runtime)
        self.tree = SearchTree(
            self.tasks,
            gap=GapRules(**self.options.get("gap", {})),
            sampling=SamplingRules(**sampling_cfg),
            placement=PlacementRules(**self.options.get("placement", {})),
        )
        root_hash = self._snapshot_content_hash(self.root)
        self.state: dict[str, Any] = dict(
            phase="train",
            tree=self.tree.to_state(),
            work={},
            attempts={},
            batches={},
            placements={},
            committed_decisions=[],
            episodes=0,
            stalled=0,
            admitted_hashes={root_hash: SEED} if root_hash else {},
            admitted_snapshots={self.root: SEED},
            held_out={},
            held_out_eval_ids={},
            held_out_failures=[],
            held_out_retries={},
            held_out_recovery_round=0,
            digested=[],
            digest_queue=[],
            digest_in_flight={},
            digest_retries={},
            digest_seq=0,
            db_path="",
            db_synced_nodes=[],
            wrapper=None,
            checkpoint_index=0,
        )
        self._checkpoint_dirty = False
        self._stop_reason: str | None = None
        imported_state = None
        import_round = getattr(self.runtime, "import_round", None)
        if callable(import_round):
            start_idx, imported = import_round("wallace")
            if isinstance(imported, dict) and imported:
                imported_state = dict(imported)
                imported_state["checkpoint_index"] = max(
                    int(imported_state.get("checkpoint_index") or 0),
                    int(start_idx or 0),
                )
        if imported_state is not None:
            merged = dict(self.state)
            merged.update(imported_state)
            merged["work"] = {}
            merged["digest_in_flight"] = {}
            merged["digest_sync_failures"] = 0
            self.state = merged
            self.tree = SearchTree.from_state(self.state.get("tree"))
            initial = self._refill() if self.state.get("phase", "train") == "train" else []
        else:
            initial = self._start_measurement(SEED, self.root)
        self.search = self.runtime.search("wallace", initial, window_size=self.options.get("window_size"))
        if self.search.state is not None:
            self.state = self.search.state
            self.state["digest_sync_failures"] = 0
            self.tree = SearchTree.from_state(self.state.get("tree"))

    def _snapshot_content_hash(self, snapshot_id: str) -> str:
        try:
            view = self.runtime.view(snapshot_id)
            return _content_hash(dict(view.files))
        except (KeyError, ValueError, OSError, AttributeError):
            return ""

    @staticmethod
    def _drain_search(search) -> None:
        if search is None:
            return
        cancel_pending = getattr(search, "cancel_pending", None)
        if callable(cancel_pending):
            cancel_pending()
            return
        drain_cancelled = getattr(search, "drain_cancelled", None)
        if callable(drain_cancelled):
            drain_cancelled()

    def run(self):
        ran_work = False
        searches = [self.search]
        try:
            while self.search.pending:
                ran_work = True
                successors = []
                completed = self.search.wait_completed()
                delivered_keys = {result.key for result in completed}
                for result in completed:
                    work_item = self.state.get("work").pop(result.key)
                    stage, node_id, task, ordinal = work_item
                    if stage == "episode":
                        self.state["digest_sync_failures"] = 0
                        successors.extend(self._episode_done(result, node_id, task, ordinal))
                    elif stage == "held_out":
                        successors.extend(self._held_out_done(result, node_id, ordinal))
                    elif stage == "diagnose":
                        self._diagnose_done(result)
                    else:
                        self.state["digest_sync_failures"] = 0
                        successors.extend(self._operator_done(result, node_id, stage))
                    if self.state.get("phase") == "train":
                        successors.extend(self._refill())
                stop = self.runtime.stop_reason()
                if stop:
                    self._stop_reason = stop
                    remaining = (set(self.search.pending) | set(getattr(self.search, "queued", ()))) - delivered_keys
                    self.state["tree"] = self.tree.to_state()
                    self.search.commit(state=self.state, successors=[], cancel=sorted(remaining))
                    self.state = self.search.state
                    self._drain_search(self.search)
                    break
                if self._should_start_held_out(successors):
                    successors.extend(self._start_held_out())
                self.state["tree"] = self.tree.to_state()
                self.search.commit(state=self.state, successors=successors)
                self.state = self.search.state
                if self._checkpoint_dirty:
                    self._checkpoint_dirty = False
                    self._publish_checkpoint()
            while (
                self.state.get("phase") == "held_out"
                and self.state.get("held_out_failures")
                and not self.runtime.stop_reason()
            ):
                if ran_work:
                    break
                recovery_round = int(self.state.get("held_out_recovery_round") or 0) + 1
                rec_requests, rec_work = self._build_held_out_recovery_requests(
                    list(self.state.get("held_out_failures") or ()),
                    recovery_round,
                )
                if not rec_requests:
                    break
                rec_state = dict(self.state)
                rec_state["held_out_failures"] = []
                rec_state["held_out_recovery_round"] = recovery_round
                rec_state["work"] = rec_work
                rec_search = self.runtime.search(
                    f"wallace-held-out-recovery-{recovery_round}",
                    rec_requests,
                    window_size=self.options.get("window_size"),
                )
                searches.append(rec_search)
                if rec_search.state is not None:
                    self.state = rec_search.state
                    self.tree = SearchTree.from_state(self.state.get("tree"))
                else:
                    self.state = rec_state
                while rec_search.pending:
                    ran_work = True
                    successors = []
                    for result in rec_search.wait_completed():
                        work_item = self.state.get("work").pop(result.key)
                        _, node_id, _, ordinal = work_item
                        successors.extend(
                            self._held_out_done(result, node_id, ordinal, recovery_round=recovery_round)
                        )
                    self.state["tree"] = self.tree.to_state()
                    rec_search.commit(state=self.state, successors=successors)
                    self.state = rec_search.state
        except BudgetExhausted as exc:
            logger.info("[wallace] budget exhausted (%s); finalizing best candidate", exc)
            self._stop_reason = self.runtime.stop_reason() or "budget_exhausted"
            for search in searches:
                self._drain_search(search)
        for search in searches:
            self._drain_search(search)
        return self._finish()

    def _should_start_held_out(self, pending_successors: list) -> bool:
        if self.state.get("phase") != "train":
            return False
        if self.runtime.stop_reason():
            return False
        if not self.val_tasks or self.tree.node(SEED) is None:
            return False
        if pending_successors or self.state.get("work"):
            return False
        return True

    def _held_out_parallelism(self) -> int:
        desired = max(1, len(self.val_tasks))
        coord = getattr(getattr(self.runtime, "_kernel", None), "coordinator", None)
        if coord is not None:
            search_limit = getattr(coord, "search_limit", None)
            compute_limit = getattr(coord, "compute_limit", None)
            for limit in (search_limit, compute_limit):
                if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                    desired = min(desired, limit)
        else:
            config = getattr(self.runtime, "config", None)
            if isinstance(config, Mapping):
                for root in (config, config.get("loop")):
                    if not isinstance(root, Mapping):
                        continue
                    scheduling = root.get("scheduling")
                    quotas = scheduling.get("quotas") if isinstance(scheduling, Mapping) else None
                    if not isinstance(quotas, Mapping):
                        continue
                    search_q = quotas.get("search")
                    compute_q = quotas.get("compute")
                    frontier = search_q.get("frontier") if isinstance(search_q, Mapping) else None
                    slots = compute_q.get("slots") if isinstance(compute_q, Mapping) else None
                    for limit in (frontier, slots):
                        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                            desired = min(desired, limit)
        return max(1, desired)

    def _start_held_out(self) -> list[dict[str, Any]]:
        self.state["phase"] = "held_out"
        seed = self.tree.node(SEED)
        entrants = finalists(seed, self.tree.live_nodes, self.options.get("held_out_top_k"))
        episodes = self.options.get("held_out_episodes")
        requests = []
        held_out_map = self.state.setdefault("held_out", {})
        held_out_evals = self.state.setdefault("held_out_eval_ids", {})
        parallelism = self._held_out_parallelism()
        for node in entrants:
            held_out_map.setdefault(node.node_id, {task: [] for task in self.val_tasks})
            held_out_evals.setdefault(node.node_id, [])
            for ordinal in range(1, episodes + 1):
                key = f"held-out:{node.node_id}:{ordinal}"
                request = dict(
                    kind="evaluation",
                    key=key,
                    snapshot_id=node.snapshot_id,
                    split="val",
                    parallelism=parallelism,
                )
                if node.node_id != SEED:
                    request["attempt"] = node.node_id
                requests.append(request)
                self.state.get("work")[key] = ("held_out", node.node_id, None, ordinal)
        return requests

    def _build_held_out_recovery_requests(
        self,
        failures: Sequence[dict[str, Any]],
        recovery_round: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        requests: list[dict[str, Any]] = []
        work: dict[str, Any] = {}
        seen: set[tuple[str, int]] = set()
        parallelism = self._held_out_parallelism()
        for entry in failures:
            node_id = str(entry.get("node_id") or "")
            ordinal = int(entry.get("ordinal") or 1)
            if not node_id or (node_id, ordinal) in seen:
                continue
            node = self.tree.node(node_id)
            if node is None:
                continue
            seen.add((node_id, ordinal))
            key = f"held-out-rec-{recovery_round}:{node_id}:{ordinal}"
            request = dict(
                kind="evaluation",
                key=key,
                snapshot_id=node.snapshot_id,
                split="val",
                parallelism=parallelism,
            )
            if node_id != SEED:
                request["attempt"] = node_id
            requests.append(request)
            work[key] = ("held_out", node_id, None, ordinal)
        return requests, work

    def _held_out_done(
        self,
        result,
        node_id: str,
        ordinal: int = 1,
        *,
        recovery_round: int = 0,
    ) -> list[dict[str, Any]]:
        if result.failed or result.value is None or not result.value.get("complete"):
            if result.failed or result.value is None:
                reason = str(getattr(result, "error", None) or "failed_or_missing_report")
            else:
                reason = "incomplete_report"
            slot = f"{node_id}:{ordinal}:rr{recovery_round}" if recovery_round else f"{node_id}:{ordinal}"
            retries = self.state.setdefault("held_out_retries", {})
            count = int(retries.get(slot, 0)) + 1
            if count <= _MAX_HELD_OUT_RETRIES and not self.runtime.stop_reason():
                node = self.tree.node(node_id)
                if node is not None:
                    retries[slot] = count
                    suffix = f"rr{recovery_round}:r{count}" if recovery_round else f"r{count}"
                    key = f"held-out:{node_id}:{ordinal}:{suffix}"
                    request = dict(
                        kind="evaluation",
                        key=key,
                        snapshot_id=node.snapshot_id,
                        split="val",
                        parallelism=self._held_out_parallelism(),
                    )
                    if node_id != SEED:
                        request["attempt"] = node_id
                    self.state.setdefault("work", {})[key] = ("held_out", node_id, None, ordinal)
                    return [request]
            self.state.setdefault("held_out_failures", []).append(
                dict(key=result.key, node_id=node_id, ordinal=ordinal, reason=reason)
            )
            return []
        report = result.value
        eval_id = report.get("evaluation_id")
        if eval_id:
            self.state.setdefault("held_out_eval_ids", {}).setdefault(node_id, []).append(eval_id)
        node_tasks = self.state.setdefault("held_out", {}).setdefault(node_id, {})
        for item in report.get("items") or ():
            task_id = item.get("task_id")
            if task_id not in self.val_tasks:
                continue
            verdict = None
            if item.get("status") == "graded" or item.get("score_source") == "failure":
                score = (item.get("scores") or {}).get(self.metric)
                if score in (0, 1):
                    verdict = bool(score)
            node_tasks.setdefault(task_id, []).append(verdict)
        return []

    def _start_measurement(self, node_id: str, snapshot_id: str) -> list[dict[str, Any]]:
        tasks = {task: dict(checkpoint=0, pending=0, episodes=[]) for task in self.tasks}
        self.state.get("batches")[node_id] = dict(snapshot=snapshot_id, tasks=tasks)
        requests = []
        for position, task in enumerate(self.tasks):
            requests.extend(self._queue_task(node_id, task, position))
        return requests

    def _queue_task(self, node_id: str, task: str, position: int) -> list[dict[str, Any]]:
        job = self.state.get("batches").get(node_id)
        row = job.get("tasks").get(task)
        parent = None
        if node_id != SEED:
            attempt = self.state.get("attempts").get(node_id)
            if task not in attempt.get("focus"):
                base_node = self.tree.node(attempt.get("base"))
                parent = base_node.evidence.get(task).effective.tally
        episodes = row.get("episodes")
        counts = Tally.from_verdicts(verdict for _, _, verdict in episodes)
        step = measurement_step(self.tree.gap, counts, parent=parent, checkpoint=row.get("checkpoint"))
        row.update(checkpoint=step.checkpoint, pending=step.request, inherit=step.inherit)
        requests = []
        start_ord = len(episodes) + 1
        stop_ord = len(episodes) + step.request + 1
        for ordinal in range(start_ord, stop_ord):
            key = f"{node_id}:episode:{position}:{ordinal}"
            request = dict(kind="evaluation", key=key, snapshot_id=job.get("snapshot"), split="train", task_ids=(task,))
            if node_id != SEED:
                request["attempt"] = node_id
            requests.append(request)
            self.state.get("work")[key] = ("episode", node_id, task, ordinal)
        return requests

    def _episode_done(self, result, node_id: str, task: str, ordinal: int) -> list[dict[str, Any]]:
        receipt, verdict = (None, None) if result.failed else self._verdict(result, task)
        job = self.state.get("batches").get(node_id)
        row = job.get("tasks").get(task)
        row.get("episodes").append((ordinal, receipt, verdict))
        row["pending"] = row.get("pending") - 1
        self.state["episodes"] = self.state.get("episodes") + 1
        if row.get("pending"):
            return []
        successors = self._queue_task(node_id, task, self.tasks.index(task))
        if not any(entry.get("pending") for entry in job.get("tasks").values()):
            self._settle(node_id)
        return successors

    def _verdict(self, result, task: str) -> tuple[str | None, bool | None]:
        report = result.value
        if report is None or report.get("evaluation_id") != self.search.managed_key(result.key):
            raise InvalidEvaluationResult("Wallace RSI episode did not return its managed report")
        metric_cfg = (report.get("conditions") or {}).get("metrics", {}).get(self.metric, {})
        if metric_cfg.get("direction") != "maximize":
            raise InvalidEvaluationResult("Wallace RSI requires a maximized binary primary metric")
        (item,) = report.get("items")
        if item.get("task_id") != task:
            raise InvalidEvaluationResult("Wallace RSI episode was evaluated on a different task")
        if (item.get("status") != "graded" and item.get("score_source") != "failure") or not report.get("complete"):
            return None, None
        score = (item.get("scores") or {}).get(self.metric)
        if score not in (0, 1):
            raise InvalidEvaluationResult("Wallace RSI expects a binary verdict")
        return report.get("evaluation_id"), bool(score)

    def _compute_wrapper_from_seed(self) -> dict[str, list[str]]:
        seed = self.tree.node(SEED)
        if seed is None:
            return dict(prefix=[], suffix=[])
        prompts: list[str] = []
        for task in self.tasks:
            ev = seed.evidence.get(task)
            if ev is None or not ev.observed.evaluation_ids:
                continue
            try:
                report = operator_feedback(self.runtime.evaluation_report(ev.observed.evaluation_ids[0]))
            except (KeyError, ValueError, OSError, InvalidEvaluationResult):
                continue
            if not isinstance(report, dict):
                continue
            for item in report.get("items") or ():
                if item.get("task_id") == task:
                    text = extract_task_prompt(item)
                    if text:
                        prompts.append(text)
                    break
        wrapper = find_wrapper(prompts)
        return dict(prefix=list(wrapper.prefix), suffix=list(wrapper.suffix))

    def _settle(self, node_id: str) -> None:
        job = self.state.get("batches").pop(node_id)
        observations = {}
        inherited = []
        for task, row in job.get("tasks").items():
            episodes = sorted(row.get("episodes"))
            measured_receipts = tuple(receipt for _, receipt, verdict in episodes if verdict is not None and receipt)
            observations[task] = Observation(
                Tally.from_verdicts(verdict for _, _, verdict in episodes),
                measured_receipts,
            )
            if row.get("inherit"):
                inherited.append(task)
        if node_id == SEED:
            if not any(obs.tally.measured for obs in observations.values()):
                raise InvalidEvaluationResult("Wallace RSI seed produced no measured episodes")
            self.tree.plant_seed(job.get("snapshot"), observations)
            if self.state.get("wrapper") is None:
                self.state["wrapper"] = self._compute_wrapper_from_seed()
            self._checkpoint_dirty = True
            return
        attempt = self.state.get("attempts").get(node_id)
        outcome = self.tree.place(
            attempt.get("draw"),
            node_id,
            job.get("snapshot"),
            observations,
            inherited=inherited,
        )
        self.state.get("placements")[node_id] = dict(
            derived_from=outcome.node.derived_from,
            placed_under=outcome.node.placed_under,
            dead=outcome.node.dead,
            reason=outcome.reason,
            climbed=outcome.climbed,
        )
        self.state["stalled"] = self.state.get("stalled") + 1 if outcome.node.dead else 0
        self.state["digest_sync_failures"] = 0
        self._commit_decision(node_id)
        # Upstream Wallace hybrid digestion (42d8b996): eagerly digest each placed candidate's
        # own focus tasks (live or dead) at background priority 1.
        self._enqueue_node_digests(node_id, list(attempt.get("focus") or ()), priority=1)
        self._checkpoint_dirty = True

    def _commit_decision(self, node_id: str) -> None:
        committed = self.state.setdefault("committed_decisions", [])
        if node_id in committed:
            return
        placement = self.state.get("placements").get(node_id)
        if not placement or placement.get("rejected"):
            return
        node = self.tree.node(node_id)
        if node is None:
            return
        own = list(
            dict.fromkeys(receipt for item in node.evidence.values() for receipt in item.observed.evaluation_ids)
        )
        attempt = self.state.get("attempts").get(node_id) or {}
        parent = placement.get("placed_under")
        attachments = {} if parent in (SEED, BLANK_ROOT) else dict(placed_under=parent)
        borrowed = self._inherited_sources(node)
        ref_evals = list(dict.fromkeys(receipt for _, receipt in borrowed))
        if own:
            self.runtime.commit_candidate_decision(
                node_id,
                candidate_id=node.snapshot_id,
                status="dead" if node.dead else "live",
                reason=placement.get("reason"),
                candidate_evaluations=own,
                attachments=attachments,
                reference_evaluations=ref_evals,
                optimize_key=attempt.get("optimize_key"),
            )
        else:
            self.runtime.finish_attempt(
                node_id,
                "failed",
                "no_measured_episodes",
                candidate=node.snapshot_id,
                stage="evaluate",
            )
        diff_text = compute_node_diff(self.runtime, self.tree, node, str(attempt.get("optimize_key") or ""))
        self.runtime.record(
            f"wallace:{node_id}:provenance",
            dict(
                derived_from=node.derived_from,
                placed_under=parent,
                dead=node.dead,
                reason=placement.get("reason"),
                climbed=bool(placement.get("climbed")),
                counts={task: item.count_source for task, item in node.evidence.items()},
                inherited={task: receipt for task, receipt in borrowed},
                has_diff=bool(diff_text),
            ),
        )
        committed.append(node_id)

    def _publish_checkpoint(self) -> None:
        commit_fn = getattr(self.runtime, "commit_round", None)
        if not callable(commit_fn):
            return
        self.state["tree"] = self.tree.to_state()
        idx = int(self.state.get("checkpoint_index") or 0) + 1
        self.state["checkpoint_index"] = idx
        snapshots = list(collect_wallace_snapshots(self.state))
        commit_fn("wallace", idx, self.state, snapshots)

    def _node_episode_targets(self, node_id: str, task_ids: Sequence[str]) -> list[dict[str, Any]]:
        """Select first failed episode + up to 2 passed episodes per task for ``node_id``."""
        node = self.tree.node(node_id)
        if node is None:
            return []
        targets: list[dict[str, Any]] = []
        for task_id in task_ids:
            ev = node.evidence.get(task_id)
            if ev is None or not ev.observed.evaluation_ids:
                continue
            failed_eval: str | None = None
            passed_evals: list[tuple[str, str]] = []
            for idx, eval_id in enumerate(ev.observed.evaluation_ids, start=1):
                try:
                    report = self.runtime.evaluation_report(eval_id)
                except (KeyError, ValueError, OSError, InvalidEvaluationResult):
                    continue
                item = next((entry for entry in (report.get("items") or ()) if entry.get("task_id") == task_id), None)
                if item is None:
                    continue
                passed = self._item_passed(item)
                if passed is True:
                    if len(passed_evals) < _PASSED_DIGESTS_PER_TASK:
                        passed_evals.append((f"r{idx:03d}", eval_id))
                elif passed is False and failed_eval is None:
                    failed_eval = eval_id
            if failed_eval is not None:
                targets.append(
                    dict(
                        key=_digest_key(node_id, task_id, ""),
                        node_id=node_id,
                        task_id=task_id,
                        passed_episode="",
                        eval_id=failed_eval,
                    )
                )
            for ep_id, eval_id in passed_evals:
                targets.append(
                    dict(
                        key=_digest_key(node_id, task_id, ep_id),
                        node_id=node_id,
                        task_id=task_id,
                        passed_episode=ep_id,
                        eval_id=eval_id,
                    )
                )
        return targets

    def _item_passed(self, item: dict[str, Any]) -> bool | None:
        if item.get("status") != "graded" and item.get("score_source") != "failure":
            return None
        scores = item.get("scores") or {}
        score = scores.get(self.metric)
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            return float(score) >= 1.0
        return None

    def _enqueue_node_digests(self, node_id: str, task_ids: Sequence[str], *, priority: int) -> list[str]:
        """Enqueue missing digest items for ``(node_id, task_ids)`` and return all expected keys."""
        targets = self._node_episode_targets(node_id, task_ids)
        digested = set(self.state.get("digested") or ())
        in_flight = {
            entry.get("key") for batch in (self.state.get("digest_in_flight") or {}).values() for entry in batch
        }
        queue = self.state.setdefault("digest_queue", [])
        queued_by_key = {entry.get("key"): entry for entry in queue}
        retries = self.state.get("digest_retries") or {}
        required_keys: list[str] = []
        for target in targets:
            key = target["key"]
            required_keys.append(key)
            if key in digested or key in in_flight or int(retries.get(key, 0)) >= _MAX_DIGEST_RETRIES:
                continue
            existing = queued_by_key.get(key)
            if existing is not None:
                existing["priority"] = min(int(existing.get("priority", 1)), priority)
            else:
                entry = dict(target, priority=priority)
                queue.append(entry)
                queued_by_key[key] = entry
        return required_keys

    def _build_db_sync(self, node_ids: Sequence[str] | None = None) -> dict[str, Any]:
        """Build monotonic upsert payload of placed nodes, own counts, and edits for ``wallace_digester``."""
        attempts = self.state.get("attempts") or {}
        placements = self.state.get("placements") or {}
        wanted = None if node_ids is None else set(node_ids)
        nodes_payload = []
        for node in self.tree.nodes:
            if wanted is not None and node.node_id not in wanted:
                continue
            attempt = attempts.get(node.node_id) or {}
            placement = placements.get(node.node_id) or {}
            optimize_key = str(attempt.get("optimize_key") or "")
            notes = read_notes(self.runtime, optimize_key)
            edits = read_edits(self.runtime, optimize_key)
            own_counts = {}
            for task in self.tasks:
                ev = node.evidence.get(task)
                if ev is not None and ev.count_source == node.node_id and ev.observed.tally.measured > 0:
                    own_counts[task] = dict(
                        passes=ev.observed.tally.passes,
                        episodes=ev.observed.tally.measured,
                    )
            nodes_payload.append(
                dict(
                    node_id=node.node_id,
                    snapshot_id=node.snapshot_id,
                    derived_from=None if node.derived_from == BLANK_ROOT else node.derived_from,
                    placed_under=node.placed_under,
                    dead=node.dead,
                    reason=str(placement.get("reason") or ""),
                    placed=node.placed,
                    hypothesis=notes.get("hypothesis", ""),
                    explanation=notes.get("explanation", ""),
                    edits=edits,
                    own_counts=own_counts,
                )
            )
        return dict(nodes=nodes_payload)

    def _unsynced_node_ids(self) -> list[str]:
        synced = set(self.state.get("db_synced_nodes") or ())
        return [node.node_id for node in self.tree.nodes if node.node_id not in synced]

    def _digest_owner_attempt(self, dispatched_entries: Sequence[dict[str, Any]]) -> str | None:
        """Pick an already-started attempt ID to own a ``wallace_digester`` call."""
        attempts = self.state.get("attempts") or {}
        if not attempts:
            return None
        placements = self.state.get("placements") or {}
        for aid, att in sorted(attempts.items()):
            if att.get("waiting_digest"):
                return str(aid)
        for entry in dispatched_entries:
            nid = str(entry.get("node_id") or "")
            if nid in attempts and not (placements.get(nid) or {}).get("rejected"):
                return nid
        for aid in reversed(sorted(attempts)):
            if not (placements.get(aid) or {}).get("rejected"):
                return str(aid)
        return str(sorted(attempts)[-1])

    def _anchor_for_owner(self, owner_attempt: str):
        """Resolve ``(owner_attempt, anchor_node, anchor_eval_id)`` matching ``runtime.parent(owner_attempt)``."""
        parent_fn = getattr(self.runtime, "parent", None)
        attempts = self.state.get("attempts") or {}
        candidates = [owner_attempt]
        for aid in sorted(attempts):
            if aid != owner_attempt:
                candidates.append(str(aid))

        def _first_eval(node) -> str:
            if node is None:
                return ""
            for item_ev in node.evidence.values():
                if item_ev.observed.evaluation_ids:
                    return str(item_ev.observed.evaluation_ids[0])
            return ""

        by_snapshot = {node.snapshot_id: node for node in self.tree.nodes}
        for aid in candidates:
            recorded_snap = parent_fn(aid) if callable(parent_fn) else None
            if recorded_snap is not None:
                node = by_snapshot.get(recorded_snap)
            else:
                att = attempts.get(aid) or {}
                node = self.tree.node(str(att.get("base") or SEED))
            eval_id = _first_eval(node)
            if node is not None and eval_id:
                return aid, node, eval_id
        seed_node = self.tree.node(SEED)
        return owner_attempt, seed_node, _first_eval(seed_node)

    def _dispatch_digests(self) -> list[dict[str, Any]]:
        """Dispatch a ``wallace_digester`` batch respecting the global ``digester_concurrency`` cap."""
        if self.tree.node(SEED) is None or self.runtime.stop_reason() or not (self.state.get("attempts") or ()):
            return []
        in_flight_map = self.state.setdefault("digest_in_flight", {})
        slots_used = sum(len(items) for items in in_flight_map.values())
        cap = int(self.options.get("digester_concurrency") or 8)
        available = max(0, cap - slots_used)

        queue = self.state.setdefault("digest_queue", [])
        unsynced = self._unsynced_node_ids()
        sync_failed = int(self.state.get("digest_sync_failures") or 0) >= _MAX_DIGEST_RETRIES
        need_sync_only = (
            (not self.state.get("db_path") or bool(unsynced))
            and not in_flight_map
            and not sync_failed
        )

        if not queue and not need_sync_only:
            return []
        if queue and available <= 0:
            return []

        batch_entries: list[dict[str, Any]] = []
        if queue and available > 0:
            indexed = sorted(enumerate(queue), key=lambda pair: (int(pair[1].get("priority", 1)), pair[0]))
            take_indices = {idx for idx, _ in indexed[:available]}
            batch_entries = [entry for idx, entry in indexed[:available]]
            self.state["digest_queue"] = [entry for idx, entry in enumerate(queue) if idx not in take_indices]

        batch_payload: list[dict[str, Any]] = []
        dispatched_entries: list[dict[str, Any]] = []
        retries = self.state.setdefault("digest_retries", {})
        node_files: dict[str, dict[str, bytes]] = {}

        for entry in batch_entries:
            eval_id = entry.get("eval_id")
            node_id = entry.get("node_id")
            task_id = entry.get("task_id")
            entry_key = entry.get("key")
            try:
                raw_report = self.runtime.evaluation_report(eval_id)
                safe_report = operator_feedback(raw_report)
            except (KeyError, ValueError, OSError, InvalidEvaluationResult):
                if entry_key:
                    retries[entry_key] = _MAX_DIGEST_RETRIES
                continue
            if not isinstance(safe_report, dict):
                if entry_key:
                    retries[entry_key] = _MAX_DIGEST_RETRIES
                continue
            ep_item = next(
                (it for it in (safe_report.get("items") or ()) if it.get("task_id") == task_id),
                None,
            )
            if ep_item is None:
                if entry_key:
                    retries[entry_key] = _MAX_DIGEST_RETRIES
                continue
            dispatched_entries.append(entry)
            raw_artifacts = ep_item.get("artifacts")
            item_artifacts = (
                {str(k): str(v) for k, v in raw_artifacts.items() if isinstance(v, str)}
                if isinstance(raw_artifacts, Mapping)
                else {}
            )
            item_ref_answer = str(ep_item.get("reference_answer") or "")
            batch_payload.append(
                dict(
                    node_id=node_id,
                    task_id=task_id,
                    passed_episode=entry.get("passed_episode") or "",
                    item=ep_item,
                    artifacts=item_artifacts,
                    reference_answer=item_ref_answer,
                )
            )
            if node_id not in node_files:
                target_node = self.tree.node(node_id)
                if target_node is not None and hasattr(self.runtime, "view"):
                    try:
                        node_files[node_id] = dict(self.runtime.view(target_node.snapshot_id).files)
                    except (KeyError, ValueError, OSError, AttributeError):
                        node_files[node_id] = {}

        if not batch_payload and not need_sync_only:
            return []

        owner_attempt = self._digest_owner_attempt(dispatched_entries)
        if owner_attempt is None:
            return []
        owner_attempt, anchor_node, anchor_eval_id = self._anchor_for_owner(owner_attempt)
        if anchor_node is None or not anchor_eval_id:
            for entry in dispatched_entries:
                entry_key = entry.get("key")
                if entry_key:
                    retries[entry_key] = _MAX_DIGEST_RETRIES
            return []
        seq = int(self.state.get("digest_seq") or 0) + 1
        self.state["digest_seq"] = seq
        digest_call_id = f"digest-{seq:08d}"
        anchor_report = self.runtime.evaluation_report(anchor_eval_id)
        context = self.runtime.context(owner_attempt, baseline=anchor_report)
        sync_ids = unsynced if self.state.get("db_path") else None
        sync_payload = self._build_db_sync(sync_ids)
        extra_inputs: dict[str, Any] = dict(
            wallace_parent_snapshot_id=anchor_node.snapshot_id,
            wallace_db_sync=sync_payload,
            wallace_wrapper=self.state.get("wrapper") or dict(prefix=[], suffix=[]),
            wallace_primary_metric=str(self.metric or ""),
        )
        db_path = self.state.get("db_path")
        db_dir = Path(str(db_path)).parent if db_path else None
        if db_dir is not None:
            extra_inputs["wallace_db_dir"] = str(db_dir)
        batch_file: Path | None = None
        if batch_payload and db_dir is not None:
            try:
                pending_dir = db_dir / "pending_batches"
                pending_dir.mkdir(parents=True, exist_ok=True)
                target_file = pending_dir / f"{digest_call_id}.json"
                tmp_file = pending_dir / f"{digest_call_id}.json.tmp"
                encoded_files = {
                    str(nid): {
                        str(path): base64.b64encode(raw if isinstance(raw, bytes) else str(raw).encode("utf-8")).decode(
                            "ascii"
                        )
                        for path, raw in files.items()
                    }
                    for nid, files in node_files.items()
                }
                tmp_file.write_text(
                    json.dumps({"batch": batch_payload, "node_files": encoded_files}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(tmp_file, target_file)
                batch_file = target_file
            except OSError as exc:
                logger.warning("[wallace] failed to offload digest batch %s (%s); sending inline", digest_call_id, exc)
        if batch_file is not None:
            extra_inputs["wallace_batch_file"] = str(batch_file)
        else:
            extra_inputs["wallace_digest_batch"] = batch_payload
            extra_inputs["wallace_node_files"] = node_files
        context = replace(
            context,
            inputs=dict(context.inputs, **extra_inputs),
        )
        key = f"{digest_call_id}:diagnose"
        self.state.get("work")[key] = ("diagnose", digest_call_id, None, None)
        in_flight_map[key] = [
            dict(entry, synced_nodes=[n.get("node_id") for n in sync_payload.get("nodes") or ()])
            for entry in dispatched_entries
        ] or [dict(key="", synced_nodes=[n.get("node_id") for n in sync_payload.get("nodes") or ()])]
        return [
            dict(
                kind="call",
                key=key,
                operator="diagnose",
                stage_input=dict(
                    attempt=owner_attempt,
                    parent=anchor_node.snapshot_id,
                    report=anchor_report,
                    ctx=context,
                ),
            )
        ]

    def _diagnose_done(self, result) -> None:
        in_flight_entries = self.state.setdefault("digest_in_flight", {}).pop(result.key, [])
        real_entries = [entry for entry in in_flight_entries if entry.get("key")]
        retries = self.state.setdefault("digest_retries", {})
        queue = self.state.setdefault("digest_queue", [])

        if result.failed or result.value is None:
            self.state["digest_sync_failures"] = int(self.state.get("digest_sync_failures") or 0) + 1
            for entry in real_entries:
                key = entry["key"]
                count = int(retries.get(key, 0)) + 1
                retries[key] = count
                if count < _MAX_DIGEST_RETRIES:
                    queue.append({k: v for k, v in entry.items() if k != "synced_nodes"})
            return

        self.state["digest_sync_failures"] = 0

        payload: dict[str, Any] = {}
        plan_text = getattr(result.value, "plan", None)
        if isinstance(plan_text, str) and plan_text.strip():
            try:
                parsed = json.loads(plan_text)
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                payload = {}

        if payload.get("db_path"):
            self.state["db_path"] = str(payload["db_path"])
        synced = self.state.setdefault("db_synced_nodes", [])
        for entry in in_flight_entries:
            for nid in entry.get("synced_nodes") or ():
                if nid and nid not in synced:
                    synced.append(nid)

        digested = self.state.setdefault("digested", [])
        succeeded_keys = {
            _digest_key(
                str(item.get("node_id") or ""),
                str(item.get("task_id") or ""),
                str(item.get("passed_episode") or ""),
            )
            for item in (payload.get("succeeded") or ())
            if isinstance(item, dict)
        }
        for key in succeeded_keys:
            if key not in digested:
                digested.append(key)

        for entry in real_entries:
            key = entry["key"]
            if key in succeeded_keys:
                continue
            count = int(retries.get(key, 0)) + 1
            retries[key] = count
            if count < _MAX_DIGEST_RETRIES:
                queue.append({k: v for k, v in entry.items() if k != "synced_nodes"})

    def _draw_digests_ready(self, attempt: dict[str, Any]) -> bool:
        sync_failed = int(self.state.get("digest_sync_failures") or 0) >= _MAX_DIGEST_RETRIES
        if not sync_failed:
            if not self.state.get("db_path"):
                return False
            if self._unsynced_node_ids():
                return False
        digested = set(self.state.get("digested") or ())
        retries = self.state.get("digest_retries") or {}
        for key in attempt.get("required_digests") or ():
            if key not in digested and int(retries.get(key, 0)) < _MAX_DIGEST_RETRIES:
                return False
        return True

    def _build_optimize_request(self, node_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
        parent = self.tree.node(attempt.get("base"))
        report = self.runtime.evaluation_report(attempt.get("ref"))
        context = self.runtime.context(node_id, baseline=report)
        parent_results = {
            task: dict(
                passes=parent.evidence.get(task).effective.tally.passes,
                episodes=parent.evidence.get(task).effective.tally.measured,
            )
            for task in self.tasks
            if task in parent.evidence
        }
        concurrency = self.options.get("proposal_concurrency")
        surface_history_nodes = self.options.get("surface_history_nodes") or (3 * concurrency)
        node_snapshots = {node.node_id: node.snapshot_id for node in self.tree.nodes}
        focus = list(attempt.get("focus") or ())
        draw_num = int(attempt.get("draw"))
        context = replace(
            context,
            inputs=dict(
                context.inputs,
                wallace_draw=draw_num,
                wallace_candidate_id=node_id,
                wallace_parent_node_id=parent.node_id,
                wallace_parent_snapshot_id=parent.snapshot_id,
                wallace_parent_results=parent_results,
                wallace_focus_tasks=focus,
                wallace_all_tasks=list(self.tasks),
                wallace_placement_rules=self.tree.placement.prompt_summary(self.tree.gap),
                wallace_search_tree=render_search_tree(
                    tree_view(self.tree, self.state.get("placements")),
                    derived_from_id=parent.node_id,
                    draw=draw_num,
                    max_chars=self.options.get("search_tree_chars"),
                ),
                wallace_lineage=lineage_payload(
                    self.tree,
                    parent.node_id,
                    self.tasks,
                    attempts=self.state.get("attempts"),
                    runtime=self.runtime,
                ),
                wallace_db_path=str(self.state.get("db_path") or ""),
                wallace_node_snapshots=node_snapshots,
                wallace_wrapper=self.state.get("wrapper") or dict(prefix=[], suffix=[]),
                wallace_surface_history_nodes=int(surface_history_nodes),
                wallace_run_seed=int(self.runtime.config.get("run_seed") or 0),
            ),
        )
        diagnosis = DiagnosisReport(parent.snapshot_id, f"Improve the focus tasks: {', '.join(focus)}")
        return self._call("optimize", node_id, parent=parent.snapshot_id, ctx=context, diagnosis=diagnosis, history=())

    def _refill(self) -> list[dict[str, Any]]:
        if SEED in self.state.get("batches") or self.runtime.stop_reason():
            return []
        attempts = self.state.get("attempts")
        active = len(attempts) - len(self.state.get("placements"))
        budget = self.options.get("episode_budget")
        stalled = self.options.get("stall_draw_limit")
        requests: list[dict[str, Any]] = []

        while active < self.options.get("proposal_concurrency") and len(attempts) < self.runtime.max_attempts:
            if budget and self.state.get("episodes") >= budget:
                break
            if stalled and self.state.get("stalled") >= stalled:
                break
            standings, seed_rate, weights, drawable = self.tree.standings_and_weights()
            drawable = [
                n for n in drawable if any(item.observed.evaluation_ids for item in n.evidence.values())
            ]
            if not drawable:
                break
            draw_number = self.tree.next_draw_number
            node_id = draw_node_id(draw_number)
            operators = getattr(self.runtime, "operators", None)
            select_op = getattr(operators, "select", None)
            if select_op is not None and callable(getattr(self.search, "call_for_decision", None)):
                seed_node = self.tree.node(SEED)
                seed_eval_id = next(
                    (ev.observed.evaluation_ids[0] for ev in seed_node.evidence.values() if ev.observed.evaluation_ids),
                    None,
                )
                seed_report = self.runtime.evaluation_report(seed_eval_id) if seed_eval_id else None
                self.runtime.start(node_id)
                snapshot_nodes = {n.snapshot_id: n.node_id for n in drawable}
                versions = tuple(VersionSummary(n.snapshot_id) for n in drawable)
                base_ctx = self.runtime.context(node_id, baseline=seed_report)
                select_ctx = replace(
                    base_ctx,
                    inputs=dict(
                        base_ctx.inputs,
                        wallace_standings=[asdict(row) for row in standings],
                        wallace_seed_pass_rate=seed_rate,
                        wallace_sampling=asdict(self.tree.sampling),
                        wallace_draw_seed=f"{self.tree.sampling.random_seed}:{draw_number}",
                        wallace_snapshot_nodes=snapshot_nodes,
                    ),
                )
                selection = self.search.call_for_decision(
                    f"{node_id}:select",
                    select_op,
                    stage_input=dict(attempt=node_id, versions=versions, history=(), ctx=select_ctx),
                )
                self.runtime.register_parent(node_id, selection.parent_id)
                chosen_node_id = snapshot_nodes.get(selection.parent_id)
                if chosen_node_id is None:
                    raise ValueError(f"WallaceWRSSelector returned unknown snapshot {selection.parent_id!r}")
                draw = self.tree.record_draw(
                    chosen_node_id,
                    draw_number=draw_number,
                    priority=weights.get(chosen_node_id, 0.0),
                )
                parent = self.tree.node(draw.derived_from)
            else:
                draw = self.tree.draw()
                if draw is None:
                    break
                parent = self.tree.node(draw.derived_from)
                self.runtime.start(node_id, parent=parent.snapshot_id)
            evidence = [receipt for item in parent.evidence.values() for receipt in item.observed.evaluation_ids]
            if not evidence:
                self.tree.discard(draw.number)
                break
            self.state["digest_sync_failures"] = 0
            required_digests = self._enqueue_node_digests(parent.node_id, list(draw.focus_tasks), priority=0)
            attempts[node_id] = dict(
                draw=draw.number,
                base=parent.node_id,
                focus=list(draw.focus_tasks),
                ref=evidence[0],
                snapshot=None,
                waiting_digest=True,
                required_digests=required_digests,
            )
            active += 1

        # Dispatch optimize for any waiting draws whose parent focus digests & DB sync are ready.
        for node_id, attempt in sorted(attempts.items()):
            if not attempt.get("waiting_digest"):
                continue
            if self._draw_digests_ready(attempt):
                attempt["waiting_digest"] = False
                requests.append(self._build_optimize_request(node_id, attempt))

        # Dispatch queued digest batches (priority 0 draw_digests ahead of priority 1 digest_candidate).
        requests.extend(self._dispatch_digests())
        return requests

    def _call(self, stage: str, node_id: str, **inputs) -> dict[str, Any]:
        key = f"{node_id}:{stage}"
        self.state.get("work")[key] = (stage, node_id, None, None)
        return dict(kind="call", key=key, operator=stage, stage_input=dict(attempt=node_id, **inputs))

    def _operator_done(self, result, node_id: str, stage: str) -> list[dict[str, Any]]:
        attempt = self.state.get("attempts").get(node_id)
        if result.failed:
            self._reject(node_id, "failed", f"{stage}_failed", stage=stage)
            return []
        if stage == "filter":
            if not result.value.accepted:
                self._reject(node_id, "rejected_filter", result.value.reason)
                return []
            snapshot = attempt.get("snapshot")
            content_hash = attempt.get("content_hash") or self._snapshot_content_hash(snapshot)
            admitted_hashes = self.state.setdefault("admitted_hashes", {})
            admitted_snaps = self.state.setdefault("admitted_snapshots", {})
            if snapshot in admitted_snaps or (content_hash and content_hash in admitted_hashes):
                self._reject(node_id, "rejected_filter", "duplicate_snapshot")
                return []
            admitted_snaps[snapshot] = node_id
            if content_hash:
                admitted_hashes[content_hash] = node_id
            return self._start_measurement(node_id, snapshot)
        mutation = result.value
        snapshot = mutation.get("snapshot_id")
        if snapshot is None:
            self._reject(node_id, "failed", "no_candidate_change", stage="optimize")
            return []
        parent = self.tree.node(attempt.get("base")).snapshot_id
        report = self.runtime.evaluation_report(attempt.get("ref"))
        self.runtime.record_candidate(node_id, parent, mutation, report, reference_evaluations=[attempt.get("ref")])
        attempt["snapshot"] = snapshot
        attempt["optimize_key"] = self.search.managed_key(result.key)
        content_hash = self._snapshot_content_hash(snapshot)
        attempt["content_hash"] = content_hash
        admitted_hashes = self.state.setdefault("admitted_hashes", {})
        admitted_snaps = self.state.setdefault("admitted_snapshots", {})
        if snapshot in admitted_snaps or (content_hash and content_hash in admitted_hashes):
            self._reject(node_id, "rejected_filter", "duplicate_snapshot")
            return []
        context = self.runtime.context(node_id, baseline=report)
        return [self._call("filter", node_id, parent=parent, ctx=context, mutation=mutation, report=report, history=())]

    def _reject(self, node_id: str, status: str, reason: str, *, stage: str | None = None) -> None:
        attempt = self.state.get("attempts").get(node_id)
        self.tree.discard(attempt.get("draw"))
        self.state.get("placements")[node_id] = dict(rejected=True, reason=reason)
        self.state["stalled"] = self.state.get("stalled") + 1
        extra: dict[str, Any] = {}
        if attempt.get("snapshot") is not None:
            extra["candidate"] = attempt.get("snapshot")
        if stage is not None:
            extra["stage"] = stage
        self.runtime.finish_attempt(node_id, status, reason, **extra)

    @staticmethod
    def _inherited_sources(node) -> list[tuple[str, str]]:
        borrowed = []
        for task, item in node.evidence.items():
            if item.count_source == node.node_id or not item.effective.evaluation_ids:
                continue
            borrowed.append((task, item.effective.evaluation_ids[0]))
        return borrowed

    def _held_out_tallies(self) -> dict[str, dict[str, Tally]]:
        raw = self.state.get("held_out") or {}
        tallies: dict[str, dict[str, Tally]] = {}
        for node_id, task_map in raw.items():
            tallies[node_id] = {task: Tally.from_verdicts(verdicts) for task, verdicts in task_map.items()}
        return tallies

    def _finish(self):
        finish_reason = getattr(self, "_stop_reason", None) or self.runtime.stop_reason() or "wallace_search_done"
        placements = self.state.setdefault("placements", {})
        committed = set(self.state.get("committed_decisions") or ())
        for node_id, attempt in sorted((self.state.get("attempts") or {}).items()):
            if node_id in placements or node_id in committed:
                continue
            draw_num = attempt.get("draw")
            if draw_num is not None:
                with contextlib.suppress(KeyError):
                    self.tree.discard(draw_num)
            placements[node_id] = dict(rejected=True, reason=finish_reason)
            extra: dict[str, Any] = {}
            if attempt.get("snapshot") is not None:
                extra["candidate"] = attempt.get("snapshot")
            self.runtime.finish_attempt(node_id, "stopped", finish_reason, **extra)
        seed = self.tree.node(SEED)
        if seed is None:
            return self.runtime.finish_selected(finish_reason, [self.root], self.root)

        retained = []
        evidence: dict[str, str] = {}
        held_out_evals = self.state.get("held_out_eval_ids") or {}
        for node_id, placement in self.state.get("placements").items():
            if placement.get("rejected"):
                continue
            self._commit_decision(node_id)
            node = self.tree.node(node_id)
            own = [receipt for item in node.evidence.values() for receipt in item.observed.evaluation_ids]
            if not node.dead and own:
                retained.append(node_id)
                evidence[node_id] = own[0]

        held_out_failures = self.state.get("held_out_failures") or []
        if (
            self.state.get("phase") == "held_out"
            and held_out_failures
            and not self.runtime.stop_reason()
        ):
            raise RuntimeError(
                f"Wallace held-out check lost {len(held_out_failures)} evaluation(s); resume the run to finish it"
            )
        entrants = finalists(seed, self.tree.live_nodes, self.options.get("held_out_top_k"))
        held_tallies = self._held_out_tallies()
        ranking = rank_finalists(
            seed,
            entrants[1:],
            held_tallies,
            training_weight=self.options.get("held_out_training_weight"),
        )
        winner = ranking[0]
        expected_episodes = int(self.options.get("held_out_episodes") or 0)
        if not self.val_tasks:
            selection_status = "no_held_out_tasks"
        elif (
            self.state.get("phase") != "held_out"
            or held_out_failures
            or any(len(held_out_evals.get(node.node_id) or ()) < expected_episodes for node in entrants)
        ):
            selection_status = "incomplete_held_out"
        else:
            selection_status = "completed"
        self.runtime.record(
            "wallace:selection",
            dict(
                status=selection_status,
                selected=winner.node_id,
                selected_snapshot=winner.snapshot_id,
                held_out_tasks=list(self.val_tasks),
                training_weight=self.options.get("held_out_training_weight"),
                ranking=[asdict(row) for row in ranking],
            ),
        )
        if winner.node_id == SEED:
            seed_val = held_out_evals.get(SEED) or []
            return self.runtime.finish_selected(
                finish_reason,
                [self.root],
                self.root,
                selected_evaluation=seed_val[0] if seed_val else None,
            )
        return self.runtime.finish_candidate_search(
            finish_reason,
            retained_attempts=retained,
            selected_attempt=winner.node_id,
            evaluation_id=evidence.get(winner.node_id),
        )
