# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Held-out Validation scheduling, recovery, and final candidate selection for Wallace RSI."""

from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from corsi.contracts.validation import InvalidEvaluationResult

from .measurement import Tally, is_settled_failure_item
from .selection import finalists, rank_finalists
from .tree import SEED

_MAX_HELD_OUT_RETRIES = 1


class _HeldOutMixin:
    """Mixin managing Wallace RSI's held-out Validation phase and final run settlement."""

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
        return self._resume_held_out()

    def _resume_held_out(self) -> list[dict[str, Any]]:
        if not self.val_tasks or self.tree.node(SEED) is None or self.runtime.stop_reason():
            return []
        seed = self.tree.node(SEED)
        entrants = finalists(seed, self.tree.live_nodes, self.options.get("held_out_top_k"))
        episodes = self.options.get("held_out_episodes")
        requests = []
        held_out_map = self.state.setdefault("held_out", {})
        held_out_evals = self.state.setdefault("held_out_eval_ids", {})
        held_out_done = self.state.setdefault("held_out_done_ordinals", {})
        imported_nodes = set(self.state.get("imported_nodes") or ())
        parallelism = self._held_out_parallelism()
        for node in entrants:
            held_out_map.setdefault(node.node_id, {task: [] for task in self.val_tasks})
            existing_evals = held_out_evals.setdefault(node.node_id, [])
            raw_done = held_out_done.get(node.node_id)
            if isinstance(raw_done, (list, tuple, set)):
                done_ordinals = {int(x) for x in raw_done if isinstance(x, int) and not isinstance(x, bool)}
                missing_ordinals = [ord_num for ord_num in range(1, episodes + 1) if ord_num not in done_ordinals]
            else:
                done_count = len(existing_evals)
                missing_ordinals = list(range(done_count + 1, episodes + 1))
            for ordinal in missing_ordinals:
                key = f"held-out:{node.node_id}:{ordinal}"
                request = dict(
                    kind="evaluate",
                    key=key,
                    snapshot_id=node.snapshot_id,
                    split="val",
                    parallelism=parallelism,
                    accept_completed_on_stop=True,
                )
                if node.node_id != SEED and node.node_id not in imported_nodes:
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
        imported_nodes = set(self.state.get("imported_nodes") or ())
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
                kind="evaluate",
                key=key,
                snapshot_id=node.snapshot_id,
                split="val",
                parallelism=parallelism,
                accept_completed_on_stop=True,
            )
            if node_id != SEED and node_id not in imported_nodes:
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
        allow_retry: bool = True,
    ) -> list[dict[str, Any]]:
        if result.failed or result.value is None or not result.value.get("complete"):
            if result.failed or result.value is None:
                reason = str(getattr(result, "error", None) or "failed_or_missing_report")
            else:
                reason = "incomplete_report"
            slot = f"{node_id}:{ordinal}:rr{recovery_round}" if recovery_round else f"{node_id}:{ordinal}"
            retries = self.state.setdefault("held_out_retries", {})
            count = int(retries.get(slot, 0)) + 1
            if allow_retry and count <= _MAX_HELD_OUT_RETRIES and not self.runtime.stop_reason():
                node = self.tree.node(node_id)
                if node is not None:
                    retries[slot] = count
                    suffix = f"rr{recovery_round}:r{count}" if recovery_round else f"r{count}"
                    key = f"held-out:{node_id}:{ordinal}:{suffix}"
                    request = dict(
                        kind="evaluate",
                        key=key,
                        snapshot_id=node.snapshot_id,
                        split="val",
                        parallelism=self._held_out_parallelism(),
                        accept_completed_on_stop=True,
                    )
                    if node_id != SEED and node_id not in set(self.state.get("imported_nodes") or ()):
                        request["attempt"] = node_id
                    self.state.setdefault("work", {})[key] = ("held_out", node_id, None, ordinal)
                    return [request]
            self.state.setdefault("held_out_failures", []).append(
                dict(key=result.key, node_id=node_id, ordinal=ordinal, reason=reason)
            )
            return []
        report = result.value
        conditions = report.get("conditions") or {}
        metric_cfg = (conditions.get("metrics") or {}).get(self.metric) or {}
        if metric_cfg.get("direction") != "maximize":
            raise InvalidEvaluationResult("Wallace RSI requires a maximized binary primary metric")
        parsed_verdicts: list[tuple[str, bool | None]] = []
        seen_tasks: set[str] = set()
        for item in report.get("items") or ():
            task_id = item.get("task_id")
            if task_id not in self.val_tasks:
                continue
            if task_id in seen_tasks:
                raise InvalidEvaluationResult(f"Wallace RSI held-out report duplicated task {task_id!r}")
            seen_tasks.add(task_id)
            verdict = None
            if item.get("status") == "graded" or is_settled_failure_item(conditions, item):
                score = (item.get("scores") or {}).get(self.metric)
                if score not in (0, 1):
                    raise InvalidEvaluationResult("Wallace RSI expects a binary verdict")
                verdict = bool(score)
            parsed_verdicts.append((task_id, verdict))
        if not any(v is not None for _, v in parsed_verdicts):
            slot = f"{node_id}:{ordinal}:rr{recovery_round}" if recovery_round else f"{node_id}:{ordinal}"
            retries = self.state.setdefault("held_out_retries", {})
            count = int(retries.get(slot, 0)) + 1
            if allow_retry and count <= _MAX_HELD_OUT_RETRIES and not self.runtime.stop_reason():
                node = self.tree.node(node_id)
                if node is not None:
                    retries[slot] = count
                    suffix = f"rr{recovery_round}:r{count}" if recovery_round else f"r{count}"
                    key = f"held-out:{node_id}:{ordinal}:{suffix}"
                    request = dict(
                        kind="evaluate",
                        key=key,
                        snapshot_id=node.snapshot_id,
                        split="val",
                        parallelism=self._held_out_parallelism(),
                        accept_completed_on_stop=True,
                    )
                    if node_id != SEED and node_id not in set(self.state.get("imported_nodes") or ()):
                        request["attempt"] = node_id
                    self.state.setdefault("work", {})[key] = ("held_out", node_id, None, ordinal)
                    return [request]
            self.state.setdefault("held_out_failures", []).append(
                dict(key=result.key, node_id=node_id, ordinal=ordinal, reason="no_usable_verdicts")
            )
            return []
        eval_id = report.get("evaluation_id")
        if eval_id:
            self.state.setdefault("held_out_eval_ids", {}).setdefault(node_id, []).append(eval_id)
        done_list = self.state.setdefault("held_out_done_ordinals", {}).setdefault(node_id, [])
        if ordinal not in done_list:
            done_list.append(ordinal)
        node_tasks = self.state.setdefault("held_out", {}).setdefault(node_id, {})
        for task_id, verdict in parsed_verdicts:
            node_tasks.setdefault(task_id, []).append(verdict)
        return []

    def _held_out_tallies(self) -> dict[str, dict[str, Tally]]:
        raw = self.state.get("held_out") or {}
        tallies: dict[str, dict[str, Tally]] = {}
        for node_id, task_map in raw.items():
            tallies[node_id] = {task: Tally.from_verdicts(verdicts) for task, verdicts in task_map.items()}
        return tallies

    def _finish(self):
        active_stop = getattr(self, "_stop_reason", None) or self.state.get("stop_reason") or self.runtime.stop_reason()
        if active_stop:
            persist_stop = getattr(self, "_persist_stop_reason", None)
            if callable(persist_stop):
                persist_stop(active_stop)
        finish_reason = active_stop or "wallace_search_done"
        placements = self.state.setdefault("placements", {})
        committed = set(self.state.get("committed_decisions") or ())
        terminal_fn = getattr(self.runtime, "terminal", None)
        closed_now: set[str] = set()
        for node_id, attempt in sorted((self.state.get("attempts") or {}).items()):
            if node_id in placements or node_id in committed:
                continue
            draw_num = attempt.get("draw")
            if draw_num is not None:
                with contextlib.suppress(KeyError):
                    self.tree.discard(draw_num)
            placements[node_id] = dict(rejected=True, reason=finish_reason)
            if callable(terminal_fn) and terminal_fn(node_id) is not None:
                continue
            extra: dict[str, Any] = {}
            if attempt.get("snapshot") is not None:
                extra["candidate"] = attempt.get("snapshot")
                extra["stage"] = "filter" if attempt.get("filtering") else "evaluate"
            elif attempt.get("waiting_digest"):
                extra["stage"] = "diagnose"
            else:
                extra["stage"] = "optimize"
            self.runtime.finish_attempt(node_id, "failed", finish_reason, **extra)
            closed_now.add(node_id)
        imported_nodes = set(self.state.get("imported_nodes") or ())
        for node_id, placement in sorted(placements.items()):
            if node_id in imported_nodes or node_id in closed_now:
                continue
            if not isinstance(placement, Mapping) or not placement.get("rejected"):
                continue
            if callable(terminal_fn) and terminal_fn(node_id) is not None:
                continue
            self.runtime.finish_attempt(
                node_id,
                "failed",
                placement.get("reason") or finish_reason,
                stage="select",
            )
            closed_now.add(node_id)
        archive = getattr(getattr(self.runtime, "_kernel", None), "archive", None)
        if archive is not None and callable(getattr(archive, "query", None)):
            for row in archive.query(kind="attempt_started"):
                aid = (row.get("event") or {}).get("attempt_id")
                if not aid or aid in imported_nodes:
                    continue
                if aid in closed_now or aid in committed:
                    continue
                placed = placements.get(aid)
                if isinstance(placed, Mapping) and not placed.get("rejected"):
                    continue
                if callable(terminal_fn) and terminal_fn(aid) is not None:
                    continue
                self.runtime.finish_attempt(aid, "failed", finish_reason, stage="select")
                closed_now.add(aid)
        seed = self.tree.node(SEED)
        if seed is None:
            return self.runtime.finish_selected(finish_reason, [self.root], self.root)

        local_retained: list[str] = []
        imported_live_snapshots: list[str] = []
        evidence: dict[str, str] = {}
        held_out_evals = self.state.get("held_out_eval_ids") or {}
        for node_id, placement in self.state.get("placements").items():
            if placement.get("rejected"):
                continue
            if node_id not in imported_nodes:
                self._commit_decision(node_id)
            node = self.tree.node(node_id)
            if node is None:
                continue
            own = [receipt for item in node.evidence.values() for receipt in item.observed.evaluation_ids]
            if not node.dead and own:
                has_local_terminal = node_id not in imported_nodes
                if has_local_terminal and callable(terminal_fn):
                    term = terminal_fn(node_id)
                    has_local_terminal = isinstance(term, Mapping) and term.get("status") == "search_decided"
                if has_local_terminal:
                    local_retained.append(node_id)
                    evidence[node_id] = own[0]
                else:
                    imported_live_snapshots.append(node.snapshot_id)

        held_out_failures = self.state.get("held_out_failures") or []
        if self.state.get("phase") == "held_out" and held_out_failures and not active_stop:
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
        has_all_val_receipts = all(
            len(held_out_evals.get(node.node_id) or ()) >= expected_episodes for node in entrants
        )
        has_all_val_measured = all(
            any(t.measured > 0 for t in held_tallies.get(node.node_id, {}).values()) for node in entrants
        )
        if not self.val_tasks:
            selection_status = "no_held_out_tasks"
        elif self.state.get("phase") != "held_out" or held_out_failures:
            selection_status = "incomplete_held_out"
        elif not has_all_val_receipts or not has_all_val_measured:
            selection_status = "incomplete_held_out"
        else:
            selection_status = "completed"
        load_record = getattr(self.runtime, "load_record", None)
        if not callable(load_record) or load_record("wallace:selection") is None:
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
                list(dict.fromkeys([self.root, *imported_live_snapshots])),
                self.root,
                selected_evaluation=seed_val[0] if seed_val else None,
            )
        if winner.node_id in local_retained:
            winner_val = held_out_evals.get(winner.node_id) or []
            return self.runtime.finish_candidate_search(
                finish_reason,
                retained_attempts=local_retained,
                selected_attempt=winner.node_id,
                evaluation_id=winner_val[0] if winner_val else evidence.get(winner.node_id),
                selected_evaluation=winner_val[0] if winner_val else None,
            )
        # Winner is an imported live candidate from a parent checkpoint: its snapshot belongs
        # to the child run's checkpoint_imported population rather than a local search_decided attempt.
        winner_val = held_out_evals.get(winner.node_id) or []
        retained_snapshots = list(dict.fromkeys([self.root, *imported_live_snapshots, winner.snapshot_id]))
        return self.runtime.finish_selected(
            finish_reason,
            retained_snapshots,
            winner.snapshot_id,
            selected_evaluation=winner_val[0] if winner_val else None,
        )
