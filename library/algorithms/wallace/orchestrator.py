# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed Co-RSI orchestrator for Wallace RSI tree search and held-out selection.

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

import hashlib
from dataclasses import asdict, replace
from typing import Any

from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.execution.supervisor import decode

from .config import normalize_config, prepare, validate_loop
from .lineage import compute_node_diff, lineage_payload, read_edits, read_notes
from .measurement import GapRules, Tally, measurement_step
from .sampling import SamplingRules
from .search_tree import draw_node_id, render_search_tree, tree_view
from .selection import finalists, rank_finalists
from .tree import BLANK_ROOT, SEED, Observation, PlacementRules, SearchTree

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop"]

configurable_operators = ("optimize", "filter")
required_training_splits = frozenset({"train"})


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

    def run(self, ctx):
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
        sampling_cfg = dict(random_seed=self.runtime.config.get("run_seed", 0))
        sampling_cfg.update(self.options.get("sampling", {}))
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
            episodes=0,
            stalled=0,
            admitted_hashes={root_hash: SEED} if root_hash else {},
            admitted_snapshots={self.root: SEED},
            held_out={},
            held_out_eval_ids={},
        )
        initial = self._start_measurement(SEED, self.root)
        self.search = self.runtime.search("wallace", initial, window_size=self.options.get("window_size"))
        if self.search.state is not None:
            self.state = self.search.state
            self.tree = SearchTree.from_state(self.state.get("tree"))

    def _snapshot_content_hash(self, snapshot_id: str) -> str:
        try:
            view = self.runtime.view(snapshot_id)
            return _content_hash(dict(view.files))
        except (KeyError, ValueError, OSError, AttributeError):
            return ""

    def run(self):
        while self.search.pending:
            successors = []
            for result in self.search.wait_completed():
                work_item = self.state.get("work").pop(result.key)
                stage, node_id, task, ordinal = work_item
                if stage == "episode":
                    successors.extend(self._episode_done(result, node_id, task, ordinal))
                elif stage == "held_out":
                    self._held_out_done(result, node_id)
                else:
                    successors.extend(self._operator_done(result, node_id, stage))
                if self.state.get("phase") == "train":
                    successors.extend(self._refill())
            if self._should_start_held_out(successors):
                successors.extend(self._start_held_out())
            self.state["tree"] = self.tree.to_state()
            self.search.commit(state=self.state, successors=successors)
            self.state = self.search.state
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

    def _start_held_out(self) -> list[dict[str, Any]]:
        self.state["phase"] = "held_out"
        seed = self.tree.node(SEED)
        entrants = finalists(seed, self.tree.live_nodes, self.options.get("top_k"))
        episodes = self.options.get("held_out_episodes")
        requests = []
        held_out_map = self.state.setdefault("held_out", {})
        held_out_evals = self.state.setdefault("held_out_eval_ids", {})
        for node in entrants:
            held_out_map.setdefault(node.node_id, {task: [] for task in self.val_tasks})
            held_out_evals.setdefault(node.node_id, [])
            for ordinal in range(1, episodes + 1):
                key = f"held-out:{node.node_id}:{ordinal}"
                request = dict(kind="evaluation", key=key, snapshot_id=node.snapshot_id, split="val")
                if node.node_id != SEED:
                    request["attempt"] = node.node_id
                requests.append(request)
                self.state.get("work")[key] = ("held_out", node.node_id, None, ordinal)
        return requests

    def _held_out_done(self, result, node_id: str) -> None:
        if result.failed or result.value is None:
            return
        report = result.value
        eval_id = report.get("evaluation_id")
        if eval_id and report.get("complete"):
            self.state.setdefault("held_out_eval_ids", {}).setdefault(node_id, []).append(eval_id)
        node_tasks = self.state.setdefault("held_out", {}).setdefault(node_id, {})
        for item in report.get("items") or ():
            task_id = item.get("task_id")
            if task_id not in self.val_tasks:
                continue
            verdict = None
            if (item.get("status") == "graded" or item.get("score_source") == "failure") and report.get("complete"):
                score = (item.get("scores") or {}).get(self.metric)
                if score in (0, 1):
                    verdict = bool(score)
            node_tasks.setdefault(task_id, []).append(verdict)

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
            return
        if not any(obs.tally.measured for obs in observations.values()):
            self._reject(node_id, "failed", "no_measured_episodes")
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

    def _build_db_sync(self) -> dict[str, Any]:
        """Build the snapshot of placed nodes, own counts, edits, and Train eval receipts for proposer.db."""
        attempts = self.state.get("attempts") or {}
        placements = self.state.get("placements") or {}
        nodes_payload = []
        for node in self.tree.nodes:
            attempt = attempts.get(node.node_id) or {}
            placement = placements.get(node.node_id) or {}
            optimize_key = str(attempt.get("optimize_key") or "")
            notes = read_notes(self.runtime, optimize_key)
            edits = read_edits(self.runtime, optimize_key)
            own_counts = {}
            own_eval_ids = {}
            for task in self.tasks:
                ev = node.evidence.get(task)
                if ev is None:
                    continue
                if ev.count_source == node.node_id and ev.observed.tally.measured > 0:
                    own_counts[task] = dict(
                        passes=ev.observed.tally.passes,
                        episodes=ev.observed.tally.measured,
                    )
                if ev.observed.evaluation_ids:
                    own_eval_ids[task] = list(ev.observed.evaluation_ids)
            nodes_payload.append(
                dict(
                    node_id=node.node_id,
                    snapshot_id=node.snapshot_id,
                    derived_from=None if node.derived_from == BLANK_ROOT else node.derived_from,
                    placed_under=node.placed_under,
                    dead=node.dead,
                    reason=str(placement.get("reason") or ""),
                    placed=node.placed,
                    focus_tasks=list(attempt.get("focus") or ()),
                    hypothesis=notes.get("hypothesis", ""),
                    explanation=notes.get("explanation", ""),
                    edits=edits,
                    own_counts=own_counts,
                    own_eval_ids=own_eval_ids,
                )
            )
        concurrency = self.options.get("proposal_concurrency")
        surface_history_nodes = self.options.get("surface_history_nodes") or (3 * concurrency)
        return dict(nodes=nodes_payload, surface_history_nodes=surface_history_nodes)

    def _refill(self) -> list[dict[str, Any]]:
        if SEED in self.state.get("batches") or self.runtime.stop_reason():
            return []
        attempts = self.state.get("attempts")
        active = len(attempts) - len(self.state.get("placements"))
        budget = self.options.get("episode_budget")
        stalled = self.options.get("stall_draw_limit")
        requests = []
        while active < self.options.get("proposal_concurrency") and len(attempts) < self.runtime.max_attempts:
            if budget and self.state.get("episodes") >= budget:
                break
            if stalled and self.state.get("stalled") >= stalled:
                break
            draw = self.tree.draw()
            if draw is None:
                break
            node_id = draw_node_id(draw.number)
            parent = self.tree.node(draw.derived_from)
            evidence = [receipt for item in parent.evidence.values() for receipt in item.observed.evaluation_ids]
            if not evidence:
                break
            self.runtime.start(node_id, parent=parent.snapshot_id)
            report = self.runtime.evaluation_report(evidence[0])
            context = self.runtime.context(node_id, baseline=report)
            parent_results = {
                task: dict(
                    passes=parent.evidence.get(task).effective.tally.passes,
                    episodes=parent.evidence.get(task).effective.tally.measured,
                )
                for task in self.tasks
                if task in parent.evidence
            }
            parent_eval_ids = {
                task: list(parent.evidence.get(task).observed.evaluation_ids)
                for task in draw.focus_tasks
                if task in parent.evidence and parent.evidence.get(task).observed.evaluation_ids
            }
            context = replace(
                context,
                inputs=dict(
                    context.inputs,
                    wallace_draw=draw.number,
                    wallace_candidate_id=node_id,
                    wallace_parent_node_id=parent.node_id,
                    wallace_parent_snapshot_id=parent.snapshot_id,
                    wallace_parent_results=parent_results,
                    wallace_parent_eval_ids=parent_eval_ids,
                    wallace_focus_tasks=list(draw.focus_tasks),
                    wallace_all_tasks=list(self.tasks),
                    wallace_placement_rules=self.tree.placement.prompt_summary(self.tree.gap),
                    wallace_search_tree=render_search_tree(
                        tree_view(self.tree, self.state.get("placements")),
                        derived_from_id=parent.node_id,
                        draw=draw.number,
                        max_chars=self.options.get("search_tree_chars"),
                    ),
                    wallace_lineage=lineage_payload(
                        self.tree,
                        parent.node_id,
                        self.tasks,
                        attempts=attempts,
                        runtime=self.runtime,
                    ),
                    wallace_db_sync=self._build_db_sync(),
                ),
            )
            diagnosis = DiagnosisReport(parent.snapshot_id, f"Improve the focus tasks: {', '.join(draw.focus_tasks)}")
            attempts[node_id] = dict(
                draw=draw.number,
                base=parent.node_id,
                focus=list(draw.focus_tasks),
                ref=evidence[0],
                snapshot=None,
            )
            requests.append(
                self._call("optimize", node_id, parent=parent.snapshot_id, ctx=context, diagnosis=diagnosis, history=())
            )
            active += 1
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
        # Early cross-parent duplicate check by normalized file content hash (before spending Filter).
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
        retained = []
        evidence: dict[str, str] = {}
        held_out_evals = self.state.get("held_out_eval_ids") or {}
        for node_id, placement in self.state.get("placements").items():
            if placement.get("rejected"):
                continue
            node = self.tree.node(node_id)
            own = [receipt for item in node.evidence.values() for receipt in item.observed.evaluation_ids]
            node_val_evals = list(held_out_evals.get(node_id) or ())
            candidate_evals = [*own, *node_val_evals]
            attempt = self.state.get("attempts").get(node_id)
            parent = placement.get("placed_under")
            attachments = {} if parent in (SEED, BLANK_ROOT) else dict(placed_under=parent)
            borrowed = self._inherited_sources(node)
            self.runtime.commit_candidate_decision(
                node_id,
                candidate_id=node.snapshot_id,
                status="dead" if node.dead else "live",
                reason=placement.get("reason"),
                candidate_evaluations=candidate_evals,
                attachments=attachments,
                reference_evaluations=[receipt for _, receipt in borrowed],
                optimize_key=attempt.get("optimize_key"),
            )
            diff_text = compute_node_diff(self.runtime, self.tree, node, str(attempt.get("optimize_key") or ""))
            self.runtime.record(
                f"wallace:{node_id}:provenance",
                dict(
                    derived_from=node.derived_from,
                    placed_under=parent,
                    dead=node.dead,
                    climbed=bool(placement.get("climbed")),
                    counts={task: item.count_source for task, item in node.evidence.items()},
                    inherited={task: receipt for task, receipt in borrowed},
                    has_diff=bool(diff_text),
                ),
            )
            if not node.dead:
                retained.append(node_id)
                evidence[node_id] = node_val_evals[0] if node_val_evals else own[0]
        seed = self.tree.node(SEED)
        entrants = finalists(seed, self.tree.live_nodes, self.options.get("top_k"))
        held_tallies = self._held_out_tallies()
        ranking = rank_finalists(
            seed,
            entrants[1:],
            held_tallies,
            training_weight=self.options.get("held_out_training_weight"),
        )
        winner = ranking[0]
        self.runtime.record(
            "wallace:selection",
            dict(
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
                "wallace_search_done",
                [self.root],
                self.root,
                selected_evaluation=seed_val[0] if seed_val else None,
            )
        return self.runtime.finish_candidate_search(
            "wallace_search_done",
            retained_attempts=retained,
            selected_attempt=winner.node_id,
            evaluation_id=evidence.get(winner.node_id),
        )
