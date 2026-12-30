# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Business-stateless durable work stream for sliding-window managed scheduling."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import CancelledError
from dataclasses import replace
from typing import Any

from corsi.kernel.dispatch.worker import decode, encode
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.run_events import event_operation


def _check_stream_key(key: object) -> str:
    if not isinstance(key, str) or not key or key.startswith("runtime:"):
        raise ValueError("Expected a nonempty logical submission key")
    return key


class WorkStream:
    """One numbered stream of durable scheduling decisions with zero business state."""

    def __init__(
        self,
        name: str,
        initial: Sequence[Mapping[str, Any]],
        *,
        kernel: Any,
        open_streams: set[str],
        submit_work: Callable[[str, Mapping[str, Any], bool], Any],
        is_started: Callable[[str, Mapping[str, Any]], bool],
        validate_request: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        qualify_key: Callable[[str], str] | None = None,
        window_size: int | None = None,
        max_staleness: int | None = None,
    ) -> None:
        self._kernel = kernel
        self._submit_work = submit_work
        self._is_started = is_started
        self._validate_one = validate_request
        self._qualify_key = qualify_key
        if window_size is not None and (type(window_size) is not int or window_size < 1):
            raise ValueError("window_size must be a positive integer")
        if max_staleness is not None and (type(max_staleness) is not int or max_staleness < 0):
            raise ValueError("max_staleness must be a nonnegative integer")
        self._window_size = window_size
        self._max_staleness = max_staleness
        _check_stream_key(name)
        namespace = name if qualify_key is None else qualify_key(name)
        domain = "run" if qualify_key is None else "stage"
        self._prefix = f"search:{domain}:{len(namespace)}:{namespace}"
        if self._prefix in open_streams:
            raise ValueError(f"Work stream is already open: {name}")
        self._journal = kernel.journal
        self._requests: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, Any] = {}
        self._queued: dict[str, dict[str, Any]] = {}
        self._parent_generations: dict[str, int] = {}
        self._retiring: set[Any] = set()
        self._delivery: list[str] | None = None
        self._index = 0
        self._champion_generation = 0
        self._pending_champion_advance = False

        encoded_initial = self._validate_requests(initial)
        self._journal.put(f"{self._prefix}:initial", {"requests": encode(encoded_initial)})

        decisions = self._load_decisions()
        active_keys: list[str] = []
        queued_keys: list[str] = []

        def _admit() -> None:
            while queued_keys and (self._window_size is None or len(active_keys) < self._window_size):
                key = queued_keys.pop(0)
                active_keys.append(key)
                if key not in self._parent_generations:
                    self._parent_generations[key] = self._champion_generation

        def _enqueue(requests: Sequence[Mapping[str, Any]]) -> None:
            rows = self._remember(requests)
            for key, row in rows.items():
                if "parent_generation" in row:
                    self._parent_generations[key] = int(row["parent_generation"])
                queued_keys.append(key)
            _admit()

        _enqueue(encoded_initial)
        retired: list[str] = []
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
            self._index += 1

        # A cancelled item can have a durable worker result without a committed
        # decision receipt yet. Settle such results before admitting successors.
        for key in retired:
            if self._is_started(self.managed_key(key), self._requests[key]):
                self._retiring.add(self._submit_work(self._work_key(key), self._requests[key], True))
        self.drain_cancelled()
        self._pending = {key: self._submit_work(self._work_key(key), self._requests[key], False) for key in active_keys}
        self._queued = {key: self._requests[key] for key in queued_keys}
        open_streams.add(self._prefix)

    @property
    def index(self) -> int:
        """Ordinal of the next decision."""
        return self._index

    @property
    def pending(self) -> tuple[str, ...]:
        """Logical request keys currently active in the execution window."""
        return tuple(self._pending)

    @property
    def queued(self) -> tuple[str, ...]:
        """Logical request keys waiting for window capacity."""
        return tuple(self._queued)

    @property
    def champion_generation(self) -> int:
        """Current champion generation tracked by this stream."""
        return self._champion_generation

    @property
    def window_size(self) -> int | None:
        """Optional maximum active frontier size for sliding-window dispatch."""
        return self._window_size

    @property
    def max_staleness(self) -> int | None:
        """Optional maximum champion-generation lag before pending items are cancelled."""
        return self._max_staleness

    def request(self, key: str) -> Mapping[str, Any]:
        """Return the decoded descriptor registered for logical ``key``."""
        return dict(self._requests[key])

    def managed_key(self, key: str) -> str:
        """Return the managed execution ID used for logical ``key``."""
        managed = self._work_key(key)
        if self._qualify_key is not None:
            return self._qualify_key(managed)
        return managed

    def _work_key(self, key: str) -> str:
        return f"{self._prefix}:work:{len(key)}:{key}"

    def _decision_key(self) -> str:
        return f"{self._prefix}:decision:{self._index}"

    def _load_decisions(self) -> list[dict[str, Any]]:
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
                        successors=legacy["successors"],
                        state=None,
                        champion_generation=int(legacy.get("champion_generation", 0)),
                    )
                    seq += 1
                decisions = ledger.load_decisions(self._prefix)
            return decisions
        decisions: list[dict[str, Any]] = []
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
                    "champion_generation": int(decision.get("champion_generation", 0)),
                }
            )
            seq += 1
        return decisions

    def _validate_requests(self, requests: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        known = set(self._requests)
        for request in requests:
            row = decode(encode(request))
            if not isinstance(row, Mapping):
                raise ValueError("Work stream request must be a mapping")
            key = _check_stream_key(row.get("key"))
            if key in known:
                raise ValueError(f"Work stream request key already used: {key}")
            known.add(key)
            if "parent_generation" in row:
                pg = row["parent_generation"]
                if type(pg) is not int or pg < 0:
                    raise ValueError("parent_generation must be a nonnegative integer")
            validated = dict(self._validate_one(row))
            rows.append(validated)
        return rows

    def _remember(self, requests: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        rows = {str(row["key"]): dict(row) for row in requests}
        self._requests.update(rows)
        return rows

    @event_operation
    def wait_completed(self) -> tuple[Any, ...]:
        """Deliver the next committed completion set in its observed order."""
        if not self._pending:
            raise ValueError("Work stream has no pending work")
        key = f"{self._prefix}:delivery:{self._index}"
        delivery = self._journal.get(key)
        if delivery is None:
            handles = self._kernel.coordinator.wait_completed(self._pending.values())
            logical = {handle: name for name, handle in self._pending.items()}
            # Infrastructure failures are surfaced before delivery is committed.
            for handle in handles:
                handle.result()
            delivery = self._journal.put(key, {"completed": [logical.get(h) for h in handles]})
        result = []
        for name in delivery["completed"]:
            handle = self._pending[name]
            if not handle.done():
                self._kernel.coordinator.wait_any((handle,))
            result.append(replace(handle.result(), key=name))
        self._delivery = list(delivery["completed"])
        return tuple(result)

    def _fill_window(self) -> None:
        while self._queued and (self._window_size is None or len(self._pending) < self._window_size):
            key = next(iter(self._queued))
            del self._queued[key]
            if key not in self._parent_generations:
                self._parent_generations[key] = self._champion_generation
            self._pending[key] = self._submit_work(self._work_key(key), self._requests[key], False)

    def advance_champion(self) -> None:
        """Mark that the current decision advances the champion generation."""
        if self._delivery is None:
            raise ValueError("Deliver completions before advancing the champion generation")
        self._pending_champion_advance = True

    @event_operation
    def commit(
        self,
        *,
        successors: Sequence[Mapping[str, Any]] = (),
        cancel: Sequence[str] = (),
        champion_advanced: bool = False,
    ) -> None:
        """Commit delivered completions, cancellations, and successor requests."""
        if self._delivery is None:
            raise ValueError("Deliver completions before committing a decision")
        validated_successors = self._validate_requests(successors)
        cancel_list = list(cancel)
        remaining = (self._pending.keys() | self._queued.keys()) - set(self._delivery)
        if len(cancel_list) != len(set(cancel_list)) or not set(cancel_list) <= remaining:
            raise ValueError("Only unconsumed pending work stream requests may be cancelled")
        advanced = bool(champion_advanced or self._pending_champion_advance)
        new_champion_generation = self._champion_generation + (1 if advanced else 0)
        if advanced and self._max_staleness is not None:
            for key in list(self._pending):
                if key in self._delivery or key in cancel_list:
                    continue
                parent_gen = self._parent_generations.get(key, 0)
                if new_champion_generation - parent_gen > self._max_staleness:
                    cancel_list.append(key)
            for key in list(self._queued):
                if key in cancel_list or key not in self._parent_generations:
                    continue
                if new_champion_generation - self._parent_generations[key] > self._max_staleness:
                    cancel_list.append(key)
        encoded_successors = encode(validated_successors)
        consumed = list(self._delivery)
        ledger = getattr(self._kernel, "scheduling_ledger", None)
        if ledger is not None:
            ledger.append_decision(
                self._prefix,
                self._index,
                consumed=consumed,
                cancelled=list(cancel_list),
                successors=encoded_successors,
                state=None,
                champion_generation=new_champion_generation,
            )
            self._journal.event(
                f"search_decision:{self._prefix}:{self._index}",
                "runtime_recorded",
                artifacts=[],
                metadata={
                    "event": "search_decision",
                    "stream_id": self._prefix,
                    "seq": self._index,
                    "consumed": consumed,
                    "cancelled": list(cancel_list),
                    "successor_keys": [s["key"] for s in validated_successors],
                    "champion_generation": new_champion_generation,
                },
            )
        else:
            self._journal.put(
                self._decision_key(),
                {
                    "consumed": consumed,
                    "successors": encoded_successors,
                    "cancel": cancel_list,
                    "champion_generation": new_champion_generation,
                },
            )
        self._kernel.checkpoint("search:decision-committed")
        for key in consumed:
            del self._pending[key]
        for key in cancel_list:
            if key in self._pending:
                handle = self._pending.pop(key)
                self._kernel.coordinator.cancel(handle)
                if handle.done() and self._is_started(self.managed_key(key), self._requests[key]):
                    self._retiring.add(self._submit_work(self._work_key(key), self._requests[key], True))
                else:
                    self._retiring.add(handle)
            elif key in self._queued:
                del self._queued[key]
        self._champion_generation = new_champion_generation
        self._pending_champion_advance = False
        self._index += 1
        self._delivery = None
        for key, row in self._remember(decode(encoded_successors)).items():
            if "parent_generation" in row:
                self._parent_generations[key] = int(row["parent_generation"])
            self._queued[key] = row
        self._fill_window()

    def cancel_pending(self) -> None:
        """In-memory teardown helper: clear queued items, cancel active handles, and drain them.

        Unlike ``commit(cancel=...)``, this does not append a durable cancellation decision
        to the ledger/journal; callers must persist stop state separately if resuming later.
        """
        self._queued.clear()
        for key in list(self._pending):
            handle = self._pending.pop(key)
            self._kernel.coordinator.cancel(handle)
            if handle.done() and self._is_started(self.managed_key(key), self._requests[key]):
                self._retiring.add(self._submit_work(self._work_key(key), self._requests[key], True))
            else:
                self._retiring.add(handle)
        self._delivery = None
        self.drain_cancelled()

    def drain_cancelled(self) -> None:
        """Settle abandoned work and surface any execution-ownership failure."""
        first_error: BaseException | None = None
        while self._retiring:
            handle = self._kernel.coordinator.wait_any(self._retiring)
            try:
                handle.result()
            except (CancelledError, BudgetExhausted):
                pass
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
            finally:
                self._retiring.discard(handle)
        if first_error is not None:
            raise first_error
