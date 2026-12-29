# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable completion delivery and decision commits for managed search."""

from concurrent.futures import CancelledError
from dataclasses import replace

from corsi.kernel.dispatch.worker import decode
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.run_events import event_operation

from .runtime import BoundOperator, _check_search_split, _check_submission_key, _identity


class Search:
    """One numbered stream of decisions over a managed frontier."""

    def __init__(
        self,
        runtime,
        name,
        initial,
        *,
        kernel,
        open_streams,
        submit_call,
        submit_evaluation,
        qualify_key=None,
        window_size: int | None = None,
        max_staleness: int | None = None,
    ):
        self._runtime = runtime
        self._kernel = kernel
        self._submit_call = submit_call
        self._submit_evaluation = submit_evaluation
        self._qualify_key = qualify_key
        if window_size is not None and (type(window_size) is not int or window_size < 1):
            raise ValueError("window_size must be a positive integer")
        if max_staleness is not None and (type(max_staleness) is not int or max_staleness < 0):
            raise ValueError("max_staleness must be a nonnegative integer")
        self._window_size = window_size
        self._max_staleness = max_staleness
        _check_submission_key(kernel, name)
        namespace = name if qualify_key is None else qualify_key(name)
        domain = "run" if qualify_key is None else "stage"
        self._prefix = f"search:{domain}:{len(namespace)}:{namespace}"
        if self._prefix in open_streams:
            raise ValueError(f"Search stream is already open: {name}")
        self._journal = kernel.journal
        self._requests = {}
        self._pending = {}
        self._queued = {}
        self._parent_generations = {}
        self._retiring = set()
        self._delivery = None
        self._index = 0
        self._champion_generation = 0
        self._pending_champion_advance = False
        self.state = None
        initial = self._validate_requests(initial)
        self._journal.put(f"{self._prefix}:initial", dict(requests=_identity(initial)))

        decisions = self._load_decisions()
        active_keys: list[str] = []
        queued_keys: list[str] = []

        def _admit():
            while queued_keys and (self._window_size is None or len(active_keys) < self._window_size):
                key = queued_keys.pop(0)
                active_keys.append(key)
                if key not in self._parent_generations:
                    self._parent_generations[key] = self._champion_generation

        def _enqueue(requests):
            rows = self._remember(requests)
            for key, row in rows.items():
                if "parent_generation" in row:
                    self._parent_generations[key] = row["parent_generation"]
                queued_keys.append(key)
            _admit()

        _enqueue(initial)
        retired = []
        for decision in decisions:
            for key in decision["consumed"]:
                if key in active_keys:
                    active_keys.remove(key)
                elif key in queued_keys:
                    queued_keys.remove(key)
            for key in decision["cancelled"]:
                retired.append(key)
                if key in active_keys:
                    active_keys.remove(key)
                elif key in queued_keys:
                    queued_keys.remove(key)
            self._champion_generation = int(decision.get("champion_generation", self._champion_generation))
            _enqueue(decode(decision["successors"]))
            self.state = decode(decision["state"])
            self._index += 1

        # A cancelled episode can have a durable worker result but no evaluator
        # receipt yet. Settle such results before admitting recovered successors.
        for key in retired:
            if self._started(key):
                self._retiring.add(self._submit(key, settle_cancelled=True))
        self.drain_cancelled()
        self._pending = {key: self._submit(key) for key in active_keys}
        self._queued = {key: self._requests[key] for key in queued_keys}
        open_streams.add(self._prefix)

    @property
    def index(self):
        """Ordinal of the next decision."""
        return self._index

    @property
    def pending(self):
        """Logical request keys eligible for the next decision."""
        return tuple(self._pending)

    @property
    def queued(self):
        """Logical request keys waiting to enter the frontier window."""
        return tuple(self._queued)

    @property
    def champion_generation(self):
        """Current champion generation tracked by this stream."""
        return self._champion_generation

    @property
    def window_size(self):
        """Optional maximum active frontier size for sliding-window dispatch."""
        return self._window_size

    @property
    def max_staleness(self):
        """Optional maximum champion-generation lag before pending branches are cancelled."""
        return self._max_staleness

    def _load_decisions(self):
        ledger = getattr(self._kernel, "scheduling_ledger", None)
        if ledger is not None:
            decisions = ledger.load_decisions(self._prefix)
            if not decisions and self._journal.get(f"{self._prefix}:decision:0") is not None:
                seq = 0
                while True:
                    legacy = self._journal.get(f"{self._prefix}:decision:{seq}")
                    if legacy is None:
                        break
                    ledger.append_decision(
                        self._prefix,
                        seq,
                        consumed=list(legacy["consumed"]),
                        cancelled=list(legacy.get("cancel", ())),
                        successors=list(legacy["successors"]),
                        state=legacy["state"],
                        champion_generation=int(legacy.get("champion_generation", 0)),
                    )
                    seq += 1
                decisions = ledger.load_decisions(self._prefix)
            return decisions
        decisions = []
        seq = 0
        while True:
            decision = self._journal.get(f"{self._prefix}:decision:{seq}")
            if decision is None:
                break
            decisions.append(
                {
                    "seq": seq,
                    "consumed": list(decision["consumed"]),
                    "cancelled": list(decision.get("cancel", ())),
                    "successors": decision["successors"],
                    "state": decision["state"],
                    "champion_generation": int(decision.get("champion_generation", 0)),
                }
            )
            seq += 1
        return decisions

    def managed_key(self, key):
        """Return the managed call or evaluation ID used by this stream."""
        managed = self._work_key(key)
        if self._qualify_key is not None:
            return self._qualify_key(managed)
        return managed

    def _work_key(self, key):
        return f"{self._prefix}:work:{len(key)}:{key}"

    def _decision_key(self):
        return f"{self._prefix}:decision:{self._index}"

    def _bound_operator(self, request):
        name = request["operator"]
        operator = getattr(self._runtime.operators, name, None) if isinstance(name, str) else None
        if not isinstance(operator, BoundOperator):
            raise ValueError("Search calls require a named bound operator")
        return operator

    def _validate_requests(self, requests):
        rows = []
        known = set(self._requests)
        for request in requests:
            row = decode(_identity(request))
            key = row["key"]
            _check_submission_key(self._kernel, key)
            if key in known:
                raise ValueError(f"Search request key already used: {key}")
            known.add(key)
            if "parent_generation" in row:
                pg = row["parent_generation"]
                if type(pg) is not int or pg < 0:
                    raise ValueError("parent_generation must be a nonnegative integer")
            if row["kind"] == "call":
                self._bound_operator(row)
                if not {"key", "kind", "operator", "stage_input"} <= row.keys() or not row.keys() <= {
                    "key",
                    "kind",
                    "operator",
                    "stage_input",
                    "parent_generation",
                }:
                    raise ValueError("Search calls require operator and stage_input")
            elif row["kind"] == "evaluation":
                if not {"snapshot_id", "split"} <= row.keys():
                    raise ValueError("Search evaluations require snapshot_id and split")
                _check_search_split(row["split"])
                allowed = {
                    "key",
                    "kind",
                    "snapshot_id",
                    "split",
                    "attempt",
                    "task_ids",
                    "deadline",
                    "tasks_override",
                    "parallelism",
                    "dispatch_group",
                    "parent_generation",
                }
                if not row.keys() <= allowed:
                    raise ValueError("Search evaluations require public evaluation parameters")
            else:
                raise ValueError("Unknown search request kind")
            rows.append(row)
        return rows

    def _remember(self, requests):
        rows = {row["key"]: row for row in requests}
        self._requests.update(rows)
        return rows

    def _started(self, key):
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        managed = self.managed_key(key)
        if self._requests[key]["kind"] == "call":
            return self._journal.get(f"call:{managed}:identity") is not None
        return bool(EvaluationRecorder(self._kernel.archive).load(managed))

    def _submit(self, key, *, settle_cancelled=False):
        request = self._requests[key]
        managed = self._work_key(key)
        if request["kind"] == "call":
            return self._submit_call(
                self._bound_operator(request),
                key=managed,
                stage_input=request["stage_input"],
                settle_cancelled=settle_cancelled,
            )
        options = {k: v for k, v in request.items() if k not in {"kind", "key", "parent_generation"}}
        return self._submit_evaluation(managed, settle_cancelled=settle_cancelled, **options)

    @event_operation
    def wait_completed(self):
        """Deliver the next committed completion set in its observed order."""
        if not self._pending:
            raise ValueError("Search has no pending work")
        key = f"{self._prefix}:delivery:{self._index}"
        delivery = self._journal.get(key)
        if delivery is None:
            handles = self._kernel.coordinator.wait_completed(self._pending.values())
            logical = {handle: name for name, handle in self._pending.items()}
            # Infrastructure failures are surfaced before delivery is committed.
            for handle in handles:
                handle.result()
            delivery = self._journal.put(key, dict(completed=[logical.get(h) for h in handles]))
        result = []
        for name in delivery["completed"]:
            handle = self._pending[name]
            if not handle.done():
                self._runtime.wait_any((handle,))
            result.append(replace(handle.result(), key=name))
        self._delivery = delivery["completed"]
        return tuple(result)

    def call_for_decision(self, child_key, operator, *, stage_input):
        """Run a bound operator, including its metered model, under a stable child key."""
        if self._delivery is None:
            raise ValueError("Deliver completions before computing a decision")
        _check_submission_key(self._kernel, child_key)
        key = f"{self._prefix}:compute:{self._index}:{len(child_key)}:{child_key}"
        return self._runtime.call(operator, key=key, stage_input=stage_input)

    def _fill_window(self):
        while self._queued and (self._window_size is None or len(self._pending) < self._window_size):
            key = next(iter(self._queued))
            del self._queued[key]
            if key not in self._parent_generations:
                self._parent_generations[key] = self._champion_generation
            self._pending[key] = self._submit(key)

    def advance_champion(self):
        """Mark that the current decision advances the champion generation."""
        if self._delivery is None:
            raise ValueError("Deliver completions before advancing the champion generation")
        self._pending_champion_advance = True

    @event_operation
    def commit(self, *, state, successors=(), cancel=(), champion_advanced: bool = False):
        """Commit the delivered results, algorithm state and requests together."""
        if self._delivery is None:
            raise ValueError("Deliver completions before committing a decision")
        successors = self._validate_requests(successors)
        cancel = list(cancel)
        remaining = (self._pending.keys() | self._queued.keys()) - set(self._delivery)
        if len(cancel) != len(set(cancel)) or not set(cancel) <= remaining:
            raise ValueError("Only unconsumed pending search requests may be cancelled")
        advanced = bool(champion_advanced or self._pending_champion_advance)
        new_champion_generation = self._champion_generation + (1 if advanced else 0)
        if advanced and self._max_staleness is not None:
            for key in list(self._pending):
                if key in self._delivery or key in cancel:
                    continue
                parent_gen = self._parent_generations.get(key, 0)
                if new_champion_generation - parent_gen > self._max_staleness:
                    cancel.append(key)
            for key in list(self._queued):
                if key in cancel or key not in self._parent_generations:
                    continue
                if new_champion_generation - self._parent_generations[key] > self._max_staleness:
                    cancel.append(key)
        encoded_state = _identity(state)
        encoded_successors = _identity(successors)
        consumed = list(self._delivery)
        ledger = getattr(self._kernel, "scheduling_ledger", None)
        if ledger is not None:
            ledger.append_decision(
                self._prefix,
                self._index,
                consumed=consumed,
                cancelled=list(cancel),
                successors=encoded_successors,
                state=encoded_state,
                champion_generation=new_champion_generation,
            )
            self._journal.event(
                f"search_decision:{self._prefix}:{self._index}",
                "runtime_recorded",
                artifacts=[],
                metadata=dict(
                    event="search_decision",
                    stream_id=self._prefix,
                    seq=self._index,
                    consumed=consumed,
                    cancelled=list(cancel),
                    successor_keys=[s["key"] for s in successors],
                    champion_generation=new_champion_generation,
                ),
            )
        else:
            self._journal.put(
                self._decision_key(),
                dict(
                    consumed=consumed,
                    state=encoded_state,
                    successors=encoded_successors,
                    cancel=cancel,
                    champion_generation=new_champion_generation,
                ),
            )
        self._kernel.checkpoint("search:decision-committed")
        for key in consumed:
            del self._pending[key]
        for key in cancel:
            if key in self._pending:
                handle = self._pending.pop(key)
                self._runtime.cancel(handle)
                self._retiring.add(handle)
            elif key in self._queued:
                del self._queued[key]
        self.state = decode(encoded_state)
        self._champion_generation = new_champion_generation
        self._pending_champion_advance = False
        self._index += 1
        self._delivery = None
        for key, row in self._remember(decode(encoded_successors)).items():
            if "parent_generation" in row:
                self._parent_generations[key] = row["parent_generation"]
            self._queued[key] = row
        self._fill_window()

    def cancel_pending(self):
        """Clear queued requests, cancel all pending handles, and drain retiring work."""
        self._queued.clear()
        for key in list(self._pending):
            handle = self._pending.pop(key)
            self._runtime.cancel(handle)
            self._retiring.add(handle)
        while self._retiring:
            handle = self._runtime.wait_any(self._retiring)
            try:
                handle.result()
            except (CancelledError, BudgetExhausted):
                pass
            self._retiring.remove(handle)

    def drain_cancelled(self):
        """Settle abandoned work and surface any execution-ownership failure."""
        while self._retiring:
            handle = self._runtime.wait_any(self._retiring)
            try:
                handle.result()
            except CancelledError:
                pass
            self._retiring.remove(handle)
