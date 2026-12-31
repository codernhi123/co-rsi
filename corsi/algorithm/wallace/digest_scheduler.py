# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Digest queue scheduling, DB sync payload building, and archived digest collection for Wallace RSI."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.models import DiagnoseInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.evaluation.evaluator import operator_feedback

from .lineage import read_edits, read_notes
from .measurement import is_settled_failure_item
from .tree import BLANK_ROOT, SEED

logger = logging.getLogger(__name__)

_PASSED_DIGESTS_PER_TASK = 2
_MAX_DIGEST_RETRIES = 2
_DIGEST_KEY_SEP = "\x1f"


def _digest_key(node_id: str, task_id: str, passed_episode: str = "") -> str:
    return f"{node_id}{_DIGEST_KEY_SEP}{task_id}{_DIGEST_KEY_SEP}{passed_episode}"


class _DigestSchedulerMixin:
    """Mixin managing Wallace RSI's Train episode digestion queue and Archive-backed digests."""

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
                passed = self._item_passed(item, report.get("conditions"))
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

    def _item_passed(self, item: dict[str, Any], conditions: Mapping[str, Any] | None = None) -> bool | None:
        if item.get("status") != "graded" and not is_settled_failure_item(conditions, item):
            return None
        scores = item.get("scores") or {}
        score = scores.get(self.metric)
        if score in (0, 1):
            return bool(score)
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
        """Build monotonic upsert payload of placed nodes, own counts, and edits."""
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

    def _prune_unavailable_digests(self) -> int:
        """Drop digest completion markers whose archived ``wallace-digests`` artifacts are missing or legacy."""
        records = self.state.get("digest_records")
        if not isinstance(records, dict):
            records = {}
            self.state["digest_records"] = records
        digested = self.state.get("digested")
        digested_list = digested if isinstance(digested, list) else []
        if not records and not digested_list:
            return 0
        artifact_fn = getattr(self.runtime, "artifact", None)
        bad_call_keys: set[str] = set()
        if callable(artifact_fn):
            call_keys = list(dict.fromkeys(str(k) for k in records.values() if k))
            for call_key in call_keys:
                try:
                    payload = artifact_fn(call_key, "wallace-digests")
                except (InvalidOperatorOutput, KeyError, ValueError, OSError) as exc:
                    logger.warning("[wallace] digest artifact %r unavailable on restore: %s", call_key, exc)
                    bad_call_keys.add(call_key)
                    continue
                if not isinstance(payload, Mapping):
                    logger.warning(
                        "[wallace] digest artifact %r returned unexpected payload type %s on restore",
                        call_key,
                        type(payload).__name__,
                    )
                    bad_call_keys.add(call_key)
        stale_set: set[str] = {dkey for dkey, ckey in records.items() if not ckey or str(ckey) in bad_call_keys}
        # Legacy checkpoints may contain completion markers in ``digested`` without any ``digest_records`` entry.
        for dkey in digested_list:
            if dkey not in records or not records.get(dkey):
                stale_set.add(dkey)
        if not stale_set:
            return 0
        for dkey in stale_set:
            records.pop(dkey, None)
        if isinstance(digested, list):
            self.state["digested"] = [key for key in digested if key not in stale_set]
        retries = self.state.get("digest_retries")
        if isinstance(retries, dict):
            for dkey in stale_set:
                retries.pop(dkey, None)
        logger.warning(
            "[wallace] pruned %d unavailable/legacy digest completion marker(s) across %d missing artifact(s)",
            len(stale_set),
            len(bad_call_keys),
        )
        return len(stale_set)

    def _collect_archived_digests(self) -> list[dict[str, Any]]:
        """Read archived ``wallace-digests`` artifacts referenced by ``state['digest_records']``."""
        records = self.state.get("digest_records") or {}
        if not isinstance(records, Mapping) or not records:
            return []
        artifact_fn = getattr(self.runtime, "artifact", None)
        if not callable(artifact_fn):
            return []
        call_keys = list(dict.fromkeys(str(k) for k in records.values() if k))
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for call_key in call_keys:
            try:
                payload = artifact_fn(call_key, "wallace-digests")
            except (InvalidOperatorOutput, KeyError, ValueError, OSError) as exc:
                logger.warning("[wallace] skipping unreadable digest artifact %r: %s", call_key, exc)
                continue
            if not isinstance(payload, Mapping):
                logger.warning(
                    "[wallace] skipping digest artifact %r with unexpected payload type %s",
                    call_key,
                    type(payload).__name__,
                )
                continue
            for entry in payload.get("digests") or ():
                if not isinstance(entry, Mapping):
                    continue
                dkey = _digest_key(
                    str(entry.get("node_id") or ""),
                    str(entry.get("task_id") or ""),
                    str(entry.get("passed_episode") or ""),
                )
                if dkey in seen:
                    continue
                seen.add(dkey)
                rows.append(dict(entry))
        return rows

    def _digest_owner_attempt(self, dispatched_entries: Sequence[dict[str, Any]]) -> str | None:
        """Pick an already-started local attempt ID to own a ``wallace_digester`` call."""
        imported = set(self.state.get("imported_nodes") or ())
        attempts = {aid: att for aid, att in (self.state.get("attempts") or {}).items() if aid not in imported}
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
        imported = set(self.state.get("imported_nodes") or ())
        attempts = {aid: att for aid, att in (self.state.get("attempts") or {}).items() if aid not in imported}
        candidates = [owner_attempt]
        for aid in sorted(attempts):
            if aid != owner_attempt:
                candidates.append(str(aid))

        def _first_eval(node) -> str:
            if node is None:
                return ""
            for item_ev in node.evidence.values():
                for eid in item_ev.observed.evaluation_ids:
                    if not eid:
                        continue
                    try:
                        raw = self.runtime.evaluation_report(str(eid))
                        if isinstance(operator_feedback(raw), dict):
                            return str(eid)
                    except (KeyError, ValueError, OSError, InvalidEvaluationResult):
                        continue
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
        imported = set(self.state.get("imported_nodes") or ())
        local_attempts = {aid: att for aid, att in (self.state.get("attempts") or {}).items() if aid not in imported}
        if self.tree.node(SEED) is None or self.runtime.stop_reason() or not local_attempts:
            return []
        in_flight_map = self.state.setdefault("digest_in_flight", {})
        slots_used = sum(len(items) for items in in_flight_map.values())
        cap = int(self.options.get("digester_concurrency") or 8)
        available = max(0, cap - slots_used)

        queue = self.state.setdefault("digest_queue", [])
        if not queue or available <= 0:
            return []

        retries = self.state.setdefault("digest_retries", {})
        while queue and available > 0:
            indexed = sorted(enumerate(queue), key=lambda pair: (int(pair[1].get("priority", 1)), pair[0]))
            take_indices = {idx for idx, _ in indexed[:available]}
            batch_entries = [entry for idx, entry in indexed[:available]]
            queue[:] = [entry for idx, entry in enumerate(queue) if idx not in take_indices]

            batch_payload, dispatched_entries, node_files = self._prepare_digest_batch(batch_entries, retries)
            if not batch_payload:
                continue

            owner_attempt = self._digest_owner_attempt(dispatched_entries)
            if owner_attempt is None:
                return []
            owner_attempt, anchor_node, anchor_eval_id = self._anchor_for_owner(owner_attempt)
            if anchor_node is None or not anchor_eval_id:
                for entry in dispatched_entries:
                    entry_key = entry.get("key")
                    if entry_key:
                        retries[entry_key] = _MAX_DIGEST_RETRIES
                continue
            try:
                raw_anchor_report = self.runtime.evaluation_report(anchor_eval_id)
                anchor_report = operator_feedback(raw_anchor_report)
            except (KeyError, ValueError, OSError, InvalidEvaluationResult):
                anchor_report = None
            if not isinstance(anchor_report, dict):
                for entry in dispatched_entries:
                    entry_key = entry.get("key")
                    if entry_key:
                        retries[entry_key] = _MAX_DIGEST_RETRIES
                continue
            seq = int(self.state.get("digest_seq") or 0) + 1
            self.state["digest_seq"] = seq
            digest_call_id = f"digest-{seq:08d}"
            anchor_view = self.runtime.view(anchor_node.snapshot_id)
            extra_inputs: dict[str, Any] = dict(
                wallace_parent_snapshot_id=anchor_node.snapshot_id,
                wallace_wrapper=self.state.get("wrapper") or dict(prefix=[], suffix=[]),
                wallace_primary_metric=str(self.metric or ""),
                wallace_digest_batch=batch_payload,
                wallace_node_files=node_files,
                wallace_digester_concurrency=cap,
            )
            key = f"{digest_call_id}:diagnose"
            self.state.get("work")[key] = ("diagnose", digest_call_id, None, None)
            in_flight_map[key] = list(dispatched_entries)
            return [
                dict(
                    kind="compute",
                    key=key,
                    slot="diagnose",
                    role="diagnose",
                    target_snapshot_id=anchor_node.snapshot_id,
                    request=DiagnoseInput(
                        parent=anchor_view,
                        rollout=anchor_report,
                        stage_notes=extra_inputs,
                    ),
                )
            ]
        return []

    def _prepare_digest_batch(
        self,
        batch_entries: list[dict[str, Any]],
        retries: dict[str, int],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, bytes]]]:
        batch_payload: list[dict[str, Any]] = []
        dispatched_entries: list[dict[str, Any]] = []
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
                    conditions=safe_report.get("conditions") or {},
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
        return batch_payload, dispatched_entries, node_files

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
                    queue.append(dict(entry))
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

        digested = self.state.setdefault("digested", [])
        digest_records = self.state.setdefault("digest_records", {})
        succeeded_keys = {
            _digest_key(
                str(item.get("node_id") or ""),
                str(item.get("task_id") or ""),
                str(item.get("passed_episode") or ""),
            )
            for item in (payload.get("succeeded") or ())
            if isinstance(item, dict)
        }
        search_obj = getattr(self, "search", None)
        managed_key = (
            search_obj.managed_key(result.key) if callable(getattr(search_obj, "managed_key", None)) else result.key
        )
        for key in succeeded_keys:
            if key not in digested:
                digested.append(key)
            digest_records[key] = managed_key

        for entry in real_entries:
            key = entry["key"]
            if key in succeeded_keys:
                continue
            count = int(retries.get(key, 0)) + 1
            retries[key] = count
            if count < _MAX_DIGEST_RETRIES:
                queue.append(dict(entry))

    def _draw_digests_ready(self, attempt: dict[str, Any]) -> bool:
        digested = set(self.state.get("digested") or ())
        retries = self.state.get("digest_retries") or {}
        for key in attempt.get("required_digests") or ():
            if key not in digested and int(retries.get(key, 0)) < _MAX_DIGEST_RETRIES:
                return False
        return True
