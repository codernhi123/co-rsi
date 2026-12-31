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

import contextlib
import copy
import hashlib
import logging
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from corsi.contracts.models import (
    EditTask,
    FilterInput,
    SelectInput,
    VersionSummary,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_seed
from corsi.substrate.execution.supervisor import decode
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .checkpoint import collect_wallace_snapshots
from .config import normalize_config, prepare, validate_loop
from .digest_scheduler import (
    _DIGEST_KEY_SEP,
    _MAX_DIGEST_RETRIES,
    _PASSED_DIGESTS_PER_TASK,
    _digest_key,
    _DigestSchedulerMixin,
)
from .digester.cleaner import find_wrapper
from .digester.trace_adapter import extract_task_prompt
from .held_out import _MAX_HELD_OUT_RETRIES, _HeldOutMixin
from .lineage import EDITS_ARTIFACT, NOTES_ARTIFACT, compute_node_diff, lineage_payload, read_edits, read_notes
from .measurement import GapRules, Tally, is_settled_failure_item, measurement_step
from .sampling import SamplingRules
from .search_tree import draw_node_id, render_search_tree, tree_view
from .tree import BLANK_ROOT, SEED, Observation, PlacementRules, SearchTree

__all__ = [
    "Orchestrator",
    "_DIGEST_KEY_SEP",
    "_MAX_DIGEST_RETRIES",
    "_MAX_HELD_OUT_RETRIES",
    "_PASSED_DIGESTS_PER_TASK",
    "_digest_key",
    "normalize_config",
    "prepare",
    "validate_loop",
]

logger = logging.getLogger(__name__)

configurable_operators = ("select", "diagnose", "optimize", "filter")
required_training_splits = frozenset({"train"})


def _frontier_key(stream_name: str, index: int) -> str:
    return f"wallace:frontier:{stream_name}:{index}"


def _initial_key(stream_name: str) -> str:
    return f"wallace:initial:{stream_name}"


_FRONTIER_BUNDLE_MARKER = "__wallace_frontier_bundle__"


def _unwrap_frontier_state(saved: Any) -> dict[str, Any] | None:
    if not isinstance(saved, dict):
        return None
    if saved.get(_FRONTIER_BUNDLE_MARKER) and isinstance(saved.get("state"), dict):
        return copy.deepcopy(saved["state"])
    return copy.deepcopy(saved)


def _unwrap_frontier_stop(saved: Any) -> str | None:
    if not isinstance(saved, dict):
        return None
    top = saved.get("stop_reason")
    if isinstance(top, str) and top:
        return top
    inner = saved.get("state")
    if isinstance(inner, dict):
        nested = inner.get("stop_reason")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _content_hash(files: dict[str, bytes]) -> str:
    """Deterministic length-prefixed SHA-256 over visible candidate files, independent of edit parent."""
    digest = hashlib.sha256()
    for path in sorted(files):
        raw_path = path.encode("utf-8")
        raw = files.get(path, b"")
        digest.update(f"{len(raw_path)}:".encode("ascii"))
        digest.update(raw_path)
        digest.update(f":{len(raw)}:".encode("ascii"))
        digest.update(raw)
    return digest.hexdigest()


class Orchestrator:
    """Wallace RSI managed search orchestrator."""

    @staticmethod
    def run(ctx):
        return _Run(ctx).run()


class _Run(_DigestSchedulerMixin, _HeldOutMixin):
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
            imported_nodes=[],
            imported_evaluations=[],
            held_out={},
            held_out_eval_ids={},
            held_out_done_ordinals={},
            held_out_failures=[],
            held_out_retries={},
            held_out_recovery_round=0,
            digested=[],
            digest_records={},
            digest_queue=[],
            digest_in_flight={},
            digest_retries={},
            digest_seq=0,
            wrapper=None,
            stop_reason=None,
            checkpoint_index=0,
            pending_checkpoint_index=None,
        )
        self._checkpoint_dirty = False
        self._stop_reason: str | None = None
        self.search: Any = None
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
        load_record = getattr(self.runtime, "load_record", None)
        record_fn = getattr(self.runtime, "record", None)
        saved_initial = load_record(_initial_key("wallace")) if callable(load_record) else None
        saved_stop = load_record("wallace:stop") if callable(load_record) else None
        has_saved_stop = (
            isinstance(saved_stop, dict) and isinstance(saved_stop.get("reason"), str) and bool(saved_stop["reason"])
        )
        saved_select_stop = load_record("wallace:select-stop") if callable(load_record) else None
        has_saved_select_stop = (
            isinstance(saved_select_stop, dict)
            and isinstance(saved_select_stop.get("state"), dict)
            and isinstance(saved_select_stop.get("reason"), str)
            and bool(saved_select_stop["reason"])
        )
        self._restored_stop_state = False
        if imported_state is not None:
            if isinstance(saved_initial, dict) and "requests" in saved_initial:
                initial = decode(saved_initial.get("requests") or [])
                if isinstance(saved_initial.get("state"), dict):
                    self._apply_restored_state(saved_initial["state"], stop_reason=saved_initial.get("stop_reason"))
                    self._prune_unavailable_digests()
                else:
                    merged = dict(self.state)
                    merged.update(imported_state)
                    self.state = merged
                    self.tree = SearchTree.from_state(self.state.get("tree"))
            elif has_saved_stop:
                if isinstance(saved_stop.get("state"), dict):
                    self._apply_restored_state(saved_stop["state"], stop_reason=saved_stop["reason"])
                    self._restored_stop_state = True
                else:
                    merged = dict(self.state)
                    merged.update(imported_state)
                    self.state = merged
                    self.tree = SearchTree.from_state(self.state.get("tree"))
                    self._set_stop_reason(saved_stop["reason"])
                initial = []
                if callable(record_fn) and (not callable(load_record) or load_record(_initial_key("wallace")) is None):
                    record_fn(
                        _initial_key("wallace"),
                        {
                            "requests": encode(initial),
                            "state": copy.deepcopy(self.state),
                            "stop_reason": self._stop_reason,
                        },
                    )
            elif has_saved_select_stop:
                self._apply_restored_state(saved_select_stop["state"], stop_reason=saved_select_stop["reason"])
                initial = []
                if callable(record_fn) and (not callable(load_record) or load_record(_initial_key("wallace")) is None):
                    record_fn(
                        _initial_key("wallace"),
                        {
                            "requests": encode(initial),
                            "state": copy.deepcopy(self.state),
                            "stop_reason": self._stop_reason,
                        },
                    )
            else:
                merged = dict(self.state)
                merged.update(imported_state)
                self.state = merged
                self.tree = SearchTree.from_state(self.state.get("tree"))
                try:
                    initial = self._rebuild_imported_work()
                except BudgetExhausted as exc:
                    logger.info("[wallace] budget exhausted during branch startup (%s); finalizing best candidate", exc)
                    self._persist_stop_reason(
                        self.runtime.stop_reason() or getattr(self, "_stop_reason", None) or "budget_exhausted"
                    )
                    initial = []
                if not initial and self.runtime.stop_reason():
                    self._persist_stop_reason(self.runtime.stop_reason())
                self.state["tree"] = self.tree.to_state()
                if callable(record_fn) and (not callable(load_record) or load_record(_initial_key("wallace")) is None):
                    record_fn(
                        _initial_key("wallace"),
                        {
                            "requests": encode(initial),
                            "state": copy.deepcopy(self.state),
                            "stop_reason": self._stop_reason,
                        },
                    )
        else:
            initial = self._start_measurement(SEED, self.root)
        restored_authoritative_stop = has_saved_stop and isinstance(saved_stop.get("state"), dict)
        if restored_authoritative_stop:
            self.search = None
            self._apply_restored_state(saved_stop["state"], stop_reason=saved_stop["reason"])
            self._restored_stop_state = True
        else:
            self.search = self._open_stream("wallace", initial)
            restored, restored_stop = self._load_stream_state("wallace", self.search)
            if restored is not None:
                self._apply_restored_state(restored, stop_reason=restored_stop)
                self._prune_unavailable_digests()
            if has_saved_select_stop:
                self._apply_restored_state(saved_select_stop["state"], stop_reason=saved_select_stop["reason"])
            if has_saved_stop:
                self._set_stop_reason(saved_stop["reason"])

    def _set_stop_reason(self, reason: str | None) -> None:
        if reason:
            self._stop_reason = str(reason)
            self.state["stop_reason"] = self._stop_reason

    def _persist_stop_reason(self, reason: str | None) -> None:
        if not reason:
            return
        self._set_stop_reason(reason)
        self.state["tree"] = self.tree.to_state()
        load_record = getattr(self.runtime, "load_record", None)
        record_fn = getattr(self.runtime, "record", None)
        if callable(record_fn) and (not callable(load_record) or load_record("wallace:stop") is None):
            record_fn("wallace:stop", {"reason": str(reason), "state": copy.deepcopy(self.state)})

    def _persist_select_stop(self, reason: str | None) -> None:
        if not reason:
            return
        self._set_stop_reason(reason)
        self.state["tree"] = self.tree.to_state()
        load_record = getattr(self.runtime, "load_record", None)
        record_fn = getattr(self.runtime, "record", None)
        if callable(record_fn) and (not callable(load_record) or load_record("wallace:select-stop") is None):
            record_fn("wallace:select-stop", {"reason": str(reason), "state": copy.deepcopy(self.state)})

    def _apply_restored_state(self, state: dict[str, Any], *, stop_reason: str | None = None) -> None:
        self.state = copy.deepcopy(state)
        self.state["digest_sync_failures"] = 0
        self.tree = SearchTree.from_state(self.state.get("tree"))
        eff_stop = stop_reason or self.state.get("stop_reason") or getattr(self, "_stop_reason", None)
        if isinstance(eff_stop, str) and eff_stop:
            self._set_stop_reason(eff_stop)

    def _apply_pending_frontier_bundle(self, name: str, stream) -> bool:
        """Restore an uncommitted write-ahead frontier bundle if step ``stream.index`` crashed before commit."""
        if stream is None:
            return False
        stream_index = int(getattr(stream, "index", 0) or 0)
        existing = self._load_frontier_bundle(name, stream_index)
        if existing is None:
            return False
        self._apply_restored_state(existing["state"], stop_reason=_unwrap_frontier_stop(existing))
        return True

    def _open_stream(self, name: str, initial: list[dict[str, Any]]):
        return self.runtime.work_stream(name, initial, window_size=self.options.get("window_size"))

    def _load_frontier_bundle(self, name: str, stream_index: int) -> dict[str, Any] | None:
        load_record = getattr(self.runtime, "load_record", None)
        if not callable(load_record):
            return None
        saved = load_record(_frontier_key(name, stream_index))
        if isinstance(saved, dict) and saved.get(_FRONTIER_BUNDLE_MARKER) and isinstance(saved.get("state"), dict):
            return copy.deepcopy(saved)
        return None

    def _load_stream_state(self, name: str, stream) -> tuple[dict[str, Any] | None, str | None]:
        stream_state = getattr(stream, "state", None)
        if isinstance(stream_state, dict):
            return copy.deepcopy(stream_state), _unwrap_frontier_stop(stream_state)
        stream_index = int(getattr(stream, "index", 0) or 0)
        if stream_index > 0:
            load_record = getattr(self.runtime, "load_record", None)
            if callable(load_record):
                raw = load_record(_frontier_key(name, stream_index - 1))
                return _unwrap_frontier_state(raw), _unwrap_frontier_stop(raw)
        return None, None

    def _replay_saved_decision(self, name: str, stream) -> tuple[bool, bool, int | None]:
        """If step ``stream.index`` already persisted a write-ahead bundle before crashing, replay it verbatim."""
        stream_index = int(getattr(stream, "index", 0) or 0)
        existing = self._load_frontier_bundle(name, stream_index)
        if existing is None:
            return False, False, None
        saved_stop = _unwrap_frontier_stop(existing)
        self._apply_restored_state(existing["state"], stop_reason=saved_stop)
        saved_successors = decode(existing.get("successors") or [])
        saved_cancel = list(existing.get("cancel") or ())
        kwargs: dict[str, Any] = dict(successors=saved_successors)
        if saved_cancel:
            kwargs["cancel"] = saved_cancel
        stream.commit(**kwargs)
        publish_idx = existing.get("publish_idx")
        return True, bool(saved_stop), publish_idx if isinstance(publish_idx, int) else None

    def _commit_stream(
        self,
        name: str,
        stream,
        *,
        successors: list[dict[str, Any]],
        cancel: list[str] = (),
        stop_reason: str | None = None,
        publish_idx: int | None = None,
    ) -> None:
        if stop_reason:
            self._set_stop_reason(stop_reason)
        self.state["tree"] = self.tree.to_state()
        stream_index = int(getattr(stream, "index", 0) or 0)
        frontier_key = _frontier_key(name, stream_index)
        bundle = {
            _FRONTIER_BUNDLE_MARKER: 1,
            "state": copy.deepcopy(self.state),
            "successors": encode(successors),
            "cancel": list(cancel),
            "stop_reason": stop_reason or self.state.get("stop_reason"),
            "publish_idx": publish_idx,
        }
        load_record = getattr(self.runtime, "load_record", None)
        if not callable(load_record) or load_record(frontier_key) is None:
            self.runtime.record(frontier_key, bundle)
        kwargs: dict[str, Any] = dict(successors=successors)
        if cancel:
            kwargs["cancel"] = list(cancel)
        stream.commit(**kwargs)
        stream_state = getattr(stream, "state", None)
        if isinstance(stream_state, dict):
            self.state = stream_state

    def _rebuild_imported_work(self) -> list[dict[str, Any]]:
        """Reconcile imported checkpoint state before opening the child run's Search stream."""
        self.state.pop("evidence", None)
        self.state["work"] = {}
        digested = set(self.state.get("digested") or ())
        queue = self.state.setdefault("digest_queue", [])
        queued_keys = {entry.get("key") for entry in queue if isinstance(entry, Mapping)}
        for batch in (self.state.get("digest_in_flight") or {}).values():
            for entry in batch if isinstance(batch, list) else ():
                if not isinstance(entry, Mapping):
                    continue
                ekey = entry.get("key")
                if ekey and (ekey in digested or ekey in queued_keys):
                    continue
                queue.append(copy.deepcopy(dict(entry)))
                if ekey:
                    queued_keys.add(ekey)
        self.state["digest_in_flight"] = {}
        self.state["digest_sync_failures"] = 0
        self.state["pending_checkpoint_index"] = None
        self.state["pending_checkpoint_train_only"] = False
        self.state["stop_reason"] = None
        # Apply the child branch's run_seed, sampling, and placement rules onto the restored tree.
        sampling_cfg = dict(self.options.get("sampling", {}))
        sampling_cfg["random_seed"] = runtime_seed(self.runtime)
        self.tree.sampling = SamplingRules(**sampling_cfg)
        self.tree.placement = PlacementRules(**self.options.get("placement", {}))
        imported_nodes = set(self.state.get("imported_nodes") or ())
        imported_evals = set(self.state.get("imported_evaluations") or ())
        for node in self.tree.nodes:
            if node.node_id != SEED:
                imported_nodes.add(node.node_id)
            for ev in node.evidence.values():
                for eid in ev.observed.evaluation_ids:
                    imported_evals.add(str(eid))
                for eid in ev.effective.evaluation_ids:
                    imported_evals.add(str(eid))
        for nid in self.state.get("committed_decisions") or ():
            if nid != SEED:
                imported_nodes.add(str(nid))
        for nid in self.state.get("placements") or ():
            if nid != SEED:
                imported_nodes.add(str(nid))
        for batch in (self.state.get("batches") or {}).values():
            if isinstance(batch, dict):
                for row in (batch.get("tasks") or {}).values():
                    if isinstance(row, dict):
                        for ep in row.get("episodes") or ():
                            if isinstance(ep, (list, tuple)) and len(ep) >= 2 and ep[1]:
                                imported_evals.add(str(ep[1]))
        self.state["imported_nodes"] = sorted(imported_nodes)
        self.state["imported_evaluations"] = sorted(imported_evals)
        self._prune_unavailable_digests()

        batches = self.state.setdefault("batches", {})
        attempts = self.state.setdefault("attempts", {})
        placements = self.state.setdefault("placements", {})
        committed = set(self.state.get("committed_decisions") or ())
        requests: list[dict[str, Any]] = []

        if SEED in batches and SEED not in placements and self.tree.node(SEED) is None:
            seed_job = batches.get(SEED) or {}
            seed_tasks = seed_job.get("tasks") or {}
            for row in seed_tasks.values():
                if isinstance(row, dict):
                    row["pending"] = 0
            for pos, task in enumerate(self.tasks):
                if task in seed_tasks:
                    requests.extend(self._queue_task(SEED, task, pos))
            if not any(isinstance(entry, dict) and entry.get("pending") for entry in seed_tasks.values()):
                self._settle(SEED)

        dropped_nodes: set[str] = set()
        for node_id in list(attempts):
            if node_id in placements or node_id in committed:
                continue
            attempt = attempts.pop(node_id, {}) or {}
            draw_num = attempt.get("draw")
            if draw_num is not None:
                with contextlib.suppress(KeyError):
                    self.tree.discard(draw_num)
            batches.pop(node_id, None)
            dropped_nodes.add(node_id)
        if dropped_nodes:
            queue = self.state.get("digest_queue")
            if isinstance(queue, list):
                self.state["digest_queue"] = [entry for entry in queue if entry.get("node_id") not in dropped_nodes]
            admitted_snaps = self.state.get("admitted_snapshots")
            if isinstance(admitted_snaps, dict):
                self.state["admitted_snapshots"] = {
                    snap: owner for snap, owner in admitted_snaps.items() if owner not in dropped_nodes
                }
            admitted_hashes = self.state.get("admitted_hashes")
            if isinstance(admitted_hashes, dict):
                self.state["admitted_hashes"] = {
                    digest: owner for digest, owner in admitted_hashes.items() if owner not in dropped_nodes
                }
        for node_id in list(batches):
            if node_id in placements:
                batches.pop(node_id, None)

        phase = self.state.get("phase", "train")
        if phase == "train":
            requests.extend(self._refill())
            if self._should_start_held_out(requests):
                requests.extend(self._start_held_out())
        elif phase == "held_out" and not requests:
            requests.extend(self._resume_held_out())
        return requests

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

    def _flush_pending_checkpoint(self, *, flush_dirty: bool = False) -> None:
        pending_idx = self.state.get("pending_checkpoint_index")
        if isinstance(pending_idx, int) and not isinstance(pending_idx, bool) and pending_idx > 0:
            self._checkpoint_dirty = False
            self._publish_checkpoint(pending_idx)
            self.state["pending_checkpoint_index"] = None
            self.state["pending_checkpoint_train_only"] = False
            return
        if flush_dirty and getattr(self, "_checkpoint_dirty", False):
            self._checkpoint_dirty = False
            publish_idx = int(self.state.get("checkpoint_index") or 0) + 1
            self.state["checkpoint_index"] = publish_idx
            self.state["pending_checkpoint_index"] = None
            self.state["pending_checkpoint_train_only"] = False
            self._publish_checkpoint(publish_idx)

    def _recover_archived_on_stop(self, stream: Any, *, recovery_round: int = 0) -> None:
        if stream is None:
            return
        self._flush_pending_checkpoint()
        eval_report = getattr(self.runtime, "evaluation_report", None)
        managed_key_fn = getattr(stream, "managed_key", None)
        if callable(eval_report) and callable(managed_key_fn):
            work_map = self.state.get("work") or {}
            for key in sorted(list(work_map)):
                work_item = work_map.get(key)
                if not work_item:
                    continue
                stage, node_id, task, ordinal = work_item
                if stage not in ("episode", "held_out"):
                    continue
                try:
                    report = eval_report(managed_key_fn(key))
                except (KeyError, InvalidEvaluationResult, ValueError, OSError):
                    continue
                if not isinstance(report, dict) or not report.get("complete"):
                    continue
                work_map.pop(key, None)
                recovered = type(
                    "_RecoveredResult", (), {"key": key, "failed": False, "value": report, "error": None}
                )()
                if stage == "episode":
                    self._episode_done(recovered, node_id, task, ordinal)
                else:
                    self._held_out_done(recovered, node_id, ordinal, recovery_round=recovery_round, allow_retry=False)
        self._flush_pending_checkpoint(flush_dirty=True)

    def run(self):
        ran_work = False
        searches = [self.search] if self.search is not None else []
        current_stream: list[Any] = ["wallace", self.search, 0]
        try:
            if getattr(self, "_restored_stop_state", False):
                return self._finish()
            if getattr(self, "_stop_reason", None):
                if self.search is not None:
                    self._apply_pending_frontier_bundle("wallace", self.search)
                    self._recover_archived_on_stop(self.search)
                self._flush_pending_checkpoint(flush_dirty=True)
                self._persist_stop_reason(self._stop_reason)
                if self.search is not None:
                    self._drain_search(self.search)
            else:
                ran_work = self._run_main_stream()
            self._run_held_out_recovery_streams(ran_work, searches, current_stream)
        except BudgetExhausted as exc:
            logger.info("[wallace] budget exhausted (%s); finalizing best candidate", exc)
            if current_stream[1] is not None:
                self._apply_pending_frontier_bundle(current_stream[0], current_stream[1])
                self._recover_archived_on_stop(current_stream[1], recovery_round=current_stream[2])
            self._flush_pending_checkpoint(flush_dirty=True)
            self._persist_stop_reason(
                self.runtime.stop_reason() or getattr(self, "_stop_reason", None) or "budget_exhausted"
            )
            for search in searches:
                self._drain_search(search)
        for search in searches:
            self._drain_search(search)
        return self._finish()

    def _run_main_stream(self) -> bool:
        ran_work = False
        self._flush_pending_checkpoint()
        while self.search.pending:
            ran_work = True
            successors = []
            completed = self.search.wait_completed()
            replayed, saved_stopped, saved_pub_idx = self._replay_saved_decision("wallace", self.search)
            if replayed:
                if saved_pub_idx is not None:
                    self._publish_checkpoint(saved_pub_idx)
                    self.state["pending_checkpoint_index"] = None
                    self.state["pending_checkpoint_train_only"] = False
                if saved_stopped:
                    self._persist_stop_reason(getattr(self, "_stop_reason", None))
                    self._drain_search(self.search)
                    break
                continue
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
                self._set_stop_reason(stop)
                publish_idx: int | None = None
                if self._checkpoint_dirty:
                    self._checkpoint_dirty = False
                    publish_idx = int(self.state.get("checkpoint_index") or 0) + 1
                    self.state["checkpoint_index"] = publish_idx
                    self.state["pending_checkpoint_index"] = publish_idx
                    self.state["pending_checkpoint_train_only"] = False
                remaining = (set(self.search.pending) | set(getattr(self.search, "queued", ()))) - delivered_keys
                self._commit_stream(
                    "wallace",
                    self.search,
                    successors=[],
                    cancel=sorted(remaining),
                    stop_reason=stop,
                    publish_idx=publish_idx,
                )
                if publish_idx is not None:
                    self._publish_checkpoint(publish_idx)
                    self.state["pending_checkpoint_index"] = None
                    self.state["pending_checkpoint_train_only"] = False
                self._persist_stop_reason(stop)
                self._drain_search(self.search)
                break
            train_only_cp = False
            if self._should_start_held_out(successors):
                train_only_cp = bool(self._checkpoint_dirty)
                successors.extend(self._start_held_out())
            publish_idx: int | None = None
            if self._checkpoint_dirty:
                self._checkpoint_dirty = False
                publish_idx = int(self.state.get("checkpoint_index") or 0) + 1
                self.state["checkpoint_index"] = publish_idx
                self.state["pending_checkpoint_index"] = publish_idx
                self.state["pending_checkpoint_train_only"] = train_only_cp
            self._commit_stream("wallace", self.search, successors=successors, publish_idx=publish_idx)
            if publish_idx is not None:
                self._publish_checkpoint(publish_idx)
                self.state["pending_checkpoint_index"] = None
                self.state["pending_checkpoint_train_only"] = False
        return ran_work

    def _run_held_out_recovery_streams(
        self,
        ran_work: bool,
        searches: list[Any],
        current_stream: list[Any],
    ) -> None:
        while True:
            load_record = getattr(self.runtime, "load_record", None)
            record_fn = getattr(self.runtime, "record", None)
            recovery_round = int(self.state.get("held_out_recovery_round") or 0) + 1
            rec_name = f"wallace-held-out-recovery-{recovery_round}"
            saved_rec_init = load_record(_initial_key(rec_name)) if callable(load_record) else None
            has_saved_rec = isinstance(saved_rec_init, dict) and "requests" in saved_rec_init
            if has_saved_rec:
                rec_requests = decode(saved_rec_init.get("requests") or [])
                rec_state = (
                    copy.deepcopy(saved_rec_init["state"])
                    if isinstance(saved_rec_init.get("state"), dict)
                    else dict(self.state)
                )
            else:
                can_recover = (
                    not ran_work and self.state.get("phase") == "held_out" and bool(self.state.get("held_out_failures"))
                )
                stopped = bool(getattr(self, "_stop_reason", None) or self.runtime.stop_reason())
                if not can_recover or stopped:
                    break
                rec_requests, rec_work = self._build_held_out_recovery_requests(
                    list(self.state.get("held_out_failures") or ()),
                    recovery_round,
                )
                if not rec_requests:
                    break
                rec_state = copy.deepcopy(self.state)
                rec_state["held_out_failures"] = []
                rec_state["held_out_recovery_round"] = recovery_round
                rec_state["work"] = rec_work
                rec_state["tree"] = self.tree.to_state()
                if callable(record_fn):
                    record_fn(
                        _initial_key(rec_name),
                        {"requests": encode(rec_requests), "state": copy.deepcopy(rec_state)},
                    )
            rec_search = self._open_stream(rec_name, rec_requests)
            searches.append(rec_search)
            current_stream[0], current_stream[1], current_stream[2] = rec_name, rec_search, recovery_round
            rec_restored, rec_stop = self._load_stream_state(rec_name, rec_search)
            if rec_restored is not None:
                self._apply_restored_state(rec_restored, stop_reason=rec_stop)
            else:
                self.state = rec_state
                self.tree = SearchTree.from_state(self.state.get("tree"))
                if getattr(self, "_stop_reason", None):
                    self.state["stop_reason"] = self._stop_reason
            if not rec_search.pending:
                continue
            if getattr(self, "_stop_reason", None):
                self._apply_pending_frontier_bundle(rec_name, rec_search)
                self._drain_search(rec_search)
                break
            rec_index = int(getattr(rec_search, "index", 0) or 0)
            if self.runtime.stop_reason() and self._load_frontier_bundle(rec_name, rec_index) is None:
                self._persist_stop_reason(self.runtime.stop_reason())
                self._drain_search(rec_search)
                break
            while rec_search.pending:
                ran_work = True
                successors = []
                completed_rec = rec_search.wait_completed()
                replayed_rec, saved_rec_stop, _ = self._replay_saved_decision(rec_name, rec_search)
                if replayed_rec:
                    if saved_rec_stop:
                        self._persist_stop_reason(getattr(self, "_stop_reason", None))
                        self._drain_search(rec_search)
                        break
                    continue
                delivered_rec = {result.key for result in completed_rec}
                for result in completed_rec:
                    work_item = self.state.get("work").pop(result.key)
                    _, node_id, _, ordinal = work_item
                    successors.extend(self._held_out_done(result, node_id, ordinal, recovery_round=recovery_round))
                rec_now_stop = self.runtime.stop_reason()
                if rec_now_stop:
                    self._set_stop_reason(rec_now_stop)
                    rem_rec = (set(rec_search.pending) | set(getattr(rec_search, "queued", ()))) - delivered_rec
                    self._commit_stream(
                        rec_name,
                        rec_search,
                        successors=[],
                        cancel=sorted(rem_rec),
                        stop_reason=rec_now_stop,
                    )
                    self._persist_stop_reason(rec_now_stop)
                    self._drain_search(rec_search)
                    break
                self._commit_stream(rec_name, rec_search, successors=successors)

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
        start_ord = max((int(ep[0]) for ep in episodes), default=0) + 1
        stop_ord = start_ord + step.request
        for ordinal in range(start_ord, stop_ord):
            key = f"{node_id}:episode:{position}:{ordinal}"
            request = dict(
                kind="evaluate",
                key=key,
                snapshot_id=job.get("snapshot"),
                split="train",
                task_ids=(task,),
                accept_completed_on_stop=True,
            )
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
        conditions = report.get("conditions") or {}
        metric_cfg = (conditions.get("metrics") or {}).get(self.metric) or {}
        if metric_cfg.get("direction") != "maximize":
            raise InvalidEvaluationResult("Wallace RSI requires a maximized binary primary metric")
        items = report.get("items") or ()
        if not report.get("complete") and len(items) != 1:
            return None, None
        if len(items) != 1:
            raise InvalidEvaluationResult("Wallace RSI episode must return exactly one task item")
        (item,) = items
        if item.get("task_id") != task:
            raise InvalidEvaluationResult("Wallace RSI episode was evaluated on a different task")
        if (item.get("status") != "graded" and not is_settled_failure_item(conditions, item)) or not report.get(
            "complete"
        ):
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
                runtime = getattr(self, "runtime", None)
                if runtime is not None and runtime.stop_reason():
                    return
                raise InvalidEvaluationResult("Wallace RSI seed produced no measured episodes")
            self.tree.plant_seed(job.get("snapshot"), observations)
            if self.state.get("wrapper") is None:
                self.state["wrapper"] = self._compute_wrapper_from_seed()
            self._checkpoint_dirty = True
            return
        attempt = self.state.get("attempts").get(node_id)
        if not any(obs.tally.measured for obs in observations.values()):
            self._reject(node_id, "failed", "no_measured_episodes", stage="evaluate")
            return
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
        imported_nodes = set(self.state.get("imported_nodes") or ())
        imported_evals = set(self.state.get("imported_evaluations") or ())
        attachments = {} if parent in (SEED, BLANK_ROOT) or parent in imported_nodes else dict(placed_under=parent)
        borrowed = self._inherited_sources(node)
        ref_evals = list(dict.fromkeys(receipt for _, receipt in borrowed if receipt not in imported_evals))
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

    def _publish_checkpoint(self, idx: int | None = None) -> None:
        commit_fn = getattr(self.runtime, "commit_round", None)
        if not callable(commit_fn):
            return
        self.state["tree"] = self.tree.to_state()
        if idx is None:
            idx = int(self.state.get("checkpoint_index") or 0) + 1
            self.state["checkpoint_index"] = idx
        checkpoint_state = copy.deepcopy(self.state)
        checkpoint_state["checkpoint_index"] = idx
        checkpoint_state["pending_checkpoint_index"] = None
        checkpoint_state["pending_checkpoint_train_only"] = False
        checkpoint_state["digest_sync_failures"] = 0
        if self.state.get("pending_checkpoint_train_only"):
            checkpoint_state["phase"] = "train"
            checkpoint_state["work"] = {}
            checkpoint_state["held_out"] = {}
            checkpoint_state["held_out_eval_ids"] = {}
            checkpoint_state["held_out_done_ordinals"] = {}
            checkpoint_state["held_out_failures"] = []
            checkpoint_state["held_out_retries"] = {}
            checkpoint_state["held_out_recovery_round"] = 0
        evidence: dict[str, Any] = {}
        attempts_map = checkpoint_state.get("attempts") or {}
        for node in self.tree.nodes:
            attempt = attempts_map.get(node.node_id) or {}
            opt_key = str(attempt.get("optimize_key") or "")
            if not opt_key:
                continue
            notes = read_notes(self.runtime, opt_key)
            if notes.get("hypothesis") or notes.get("explanation"):
                evidence[f"{opt_key}/{NOTES_ARTIFACT}"] = {
                    "stage": "optimize",
                    "train_feedback": True,
                    "value": notes,
                }
            edits = read_edits(self.runtime, opt_key)
            if edits:
                evidence[f"{opt_key}/{EDITS_ARTIFACT}"] = {
                    "stage": "optimize",
                    "train_feedback": True,
                    "value": edits,
                }
        digest_records = checkpoint_state.get("digest_records") or {}
        artifact_fn = getattr(self.runtime, "artifact", None)
        if isinstance(digest_records, Mapping) and callable(artifact_fn):
            for call_key in dict.fromkeys(str(k) for k in digest_records.values() if k):
                try:
                    payload = artifact_fn(call_key, "wallace-digests")
                except (InvalidOperatorOutput, KeyError, ValueError, OSError):
                    continue
                if isinstance(payload, Mapping):
                    evidence[f"{call_key}/wallace-digests"] = {
                        "stage": "diagnose",
                        "train_feedback": True,
                        "value": dict(payload),
                    }
        if evidence:
            checkpoint_state["evidence"] = evidence
        snapshots = list(collect_wallace_snapshots(checkpoint_state))
        commit_fn("wallace", idx, checkpoint_state, snapshots)

    def _build_optimize_request(self, node_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
        parent = self.tree.node(attempt.get("base"))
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
        archived_digests = self._collect_archived_digests()
        stage_notes: dict[str, Any] = dict(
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
            wallace_db_sync=self._build_db_sync(),
            wallace_digests=archived_digests,
            wallace_node_snapshots=node_snapshots,
            wallace_wrapper=self.state.get("wrapper") or dict(prefix=[], suffix=[]),
            wallace_surface_history_nodes=int(surface_history_nodes),
            wallace_run_seed=int(self.runtime.config.get("run_seed") or 0),
        )
        focus_set = set(focus)
        focus_feedback: list[str] = []
        for row in archived_digests:
            if row.get("node_id") != parent.node_id or row.get("passed_episode"):
                continue
            tid = str(row.get("task_id") or "")
            if tid not in focus_set:
                continue
            snippet = " ".join(str(row.get("digest_summary") or row.get("digest") or "").split())[:240]
            if snippet:
                focus_feedback.append(f"{tid}: {snippet}")
        summary = (
            f"Digested {len(focus_feedback)} focus failure(s) for {parent.node_id}: {', '.join(focus)}"
            if focus_feedback
            else f"Improve the focus tasks: {', '.join(focus)}"
        )
        key = f"{node_id}:optimize"
        self.state.get("work")[key] = ("optimize", node_id, None, None)
        return dict(
            kind="edit",
            key=key,
            slot="optimize",
            parent_id=parent.snapshot_id,
            origin_parent_id=parent.snapshot_id,
            task=EditTask(
                instruction=summary,
                feedback=tuple(focus_feedback),
                stage_notes=stage_notes,
            ),
        )

    def _resolve_select_operator(self) -> Any:
        resolve_ops = getattr(self.runtime, "resolve_operators", None)
        if callable(resolve_ops):
            ops = resolve_ops()
            if isinstance(ops, dict) and "select" in ops:
                return ops["select"]
        operators = getattr(self.runtime, "operators", None)
        return getattr(operators, "select", None)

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
            select_op = self._resolve_select_operator()
            compute_fn = getattr(self.runtime, "compute", None)
            if select_op is not None and callable(compute_fn):
                standings, seed_rate, weights, weighted_drawable = self.tree.standings_and_weights()
                drawable = [
                    n for n in weighted_drawable if any(item.observed.evaluation_ids for item in n.evidence.values())
                ]
                if not drawable:
                    break
                draw_number = self.tree.next_draw_number
                node_id = draw_node_id(draw_number)
                seed_node = self.tree.node(SEED)
                self.runtime.start(node_id)
                try:
                    snapshot_nodes = {n.snapshot_id: n.node_id for n in drawable}
                    versions = tuple(VersionSummary(n.snapshot_id) for n in drawable)
                    select_input = SelectInput(
                        step=draw_number,
                        versions=versions,
                        history=(),
                        evolution_tree=dict(
                            wallace_standings=[asdict(row) for row in standings],
                            wallace_seed_pass_rate=seed_rate,
                            wallace_sampling=asdict(self.tree.sampling),
                            wallace_weights=weights,
                            wallace_draw_seed=f"{self.tree.sampling.random_seed}:{draw_number}",
                            wallace_snapshot_nodes=snapshot_nodes,
                        ),
                    )
                    selection = compute_fn(
                        f"wallace:select:{node_id}",
                        select_op,
                        request=select_input,
                        target_snapshot_id=seed_node.snapshot_id if seed_node is not None else self.root,
                        slot="select",
                        role="select",
                    )
                    self.runtime.register_parent(node_id, selection.parent_id)
                    chosen_node_id = snapshot_nodes.get(selection.parent_id)
                    if chosen_node_id is None:
                        raise ValueError(f"WallaceWRSSelector returned unknown snapshot {selection.parent_id!r}")
                    draw = self.tree.record_draw(
                        chosen_node_id,
                        draw_number=draw_number,
                        priority=float(weights.get(chosen_node_id, 0.0)),
                    )
                    parent = self.tree.node(draw.derived_from)
                except BudgetExhausted:
                    reason = self.runtime.stop_reason() or "budget_exhausted"
                    self.state.setdefault("placements", {})[node_id] = dict(rejected=True, reason=reason)
                    terminal_fn = getattr(self.runtime, "terminal", None)
                    if not callable(terminal_fn) or terminal_fn(node_id) is None:
                        self.runtime.finish_attempt(node_id, "failed", reason, stage="select")
                    self._flush_pending_checkpoint(flush_dirty=True)
                    self._persist_select_stop(reason)
                    raise
            else:
                from random import Random

                _, _, weights, weighted_drawable = self.tree.standings_and_weights()
                drawable = [
                    n for n in weighted_drawable if any(item.observed.evaluation_ids for item in n.evidence.values())
                ]
                if not drawable:
                    break
                draw_number = self.tree.next_draw_number
                node_id = draw_node_id(draw_number)
                rng = Random(f"{self.tree.sampling.random_seed}:{draw_number}")
                node_weights = [weights.get(n.node_id, 0.0) for n in drawable]
                chosen_node = rng.choices(drawable, weights=node_weights, k=1)[0]
                draw = self.tree.record_draw(
                    chosen_node.node_id,
                    draw_number=draw_number,
                    priority=float(weights.get(chosen_node.node_id, 0.0)),
                )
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

        def _promote_ready_draws() -> None:
            for node_id, attempt in sorted(attempts.items()):
                if not attempt.get("waiting_digest"):
                    continue
                if self._draw_digests_ready(attempt):
                    attempt["waiting_digest"] = False
                    requests.append(self._build_optimize_request(node_id, attempt))

        _promote_ready_draws()
        requests.extend(self._dispatch_digests())
        _promote_ready_draws()
        return requests

    def _operator_done(self, result, node_id: str, stage: str) -> list[dict[str, Any]]:
        attempt = self.state.get("attempts").get(node_id)
        if result.failed:
            self._reject(node_id, "failed", f"{stage}_failed", stage=stage)
            return []
        if stage == "filter":
            attempt["filtering"] = False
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

        parent = self.tree.node(attempt.get("base")).snapshot_id
        raw_val = result.value
        if isinstance(raw_val, dict):
            snapshot = raw_val.get("snapshot_id")
            mutation = raw_val
            diff_obj: Any = raw_val.get("diff", ())
        elif isinstance(raw_val, tuple) and len(raw_val) == 2:
            new_snap, _receipt = raw_val
            cand_id = getattr(new_snap, "snapshot_id", None)
            snapshot = cand_id if cand_id and cand_id != parent else None
            diff_obj = ()
            if snapshot is not None:
                rt_state = getattr(self.runtime, "state", None)
                diff_fn = getattr(rt_state, "diff", None) if rt_state is not None else None
                if callable(diff_fn):
                    diff_obj = diff_fn(snapshot, against=parent)
                    mutation = dict(snapshot_id=snapshot, diff=encode(diff_obj.files))
                else:
                    mutation = dict(snapshot_id=snapshot, diff=[])
            else:
                mutation = dict(snapshot_id=None, diff=[])
        else:
            snapshot = getattr(raw_val, "snapshot_id", None)
            mutation = dict(snapshot_id=snapshot, diff=[])
            diff_obj = ()

        if not snapshot or snapshot == parent:
            self._reject(node_id, "failed", "no_candidate_change", stage="optimize")
            return []
        report = self.runtime.evaluation_report(attempt.get("ref"))
        self.runtime.record_candidate(node_id, parent, mutation, report, reference_evaluations=[attempt.get("ref")])
        attempt["snapshot"] = snapshot
        attempt["filtering"] = True
        attempt["optimize_key"] = self.search.managed_key(result.key)
        content_hash = self._snapshot_content_hash(snapshot)
        attempt["content_hash"] = content_hash
        admitted_hashes = self.state.setdefault("admitted_hashes", {})
        admitted_snaps = self.state.setdefault("admitted_snapshots", {})
        if snapshot in admitted_snaps or (content_hash and content_hash in admitted_hashes):
            self._reject(node_id, "rejected_filter", "duplicate_snapshot")
            return []
        key = f"{node_id}:filter"
        self.state.get("work")[key] = ("filter", node_id, None, None)
        return [
            dict(
                kind="compute",
                key=key,
                slot="filter",
                role="filter",
                target_snapshot_id=snapshot,
                request=FilterInput(
                    parent=self.runtime.view(parent),
                    candidate=self.runtime.view(snapshot),
                    diff=diff_obj,
                    rollout=operator_feedback(report),
                ),
            )
        ]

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
