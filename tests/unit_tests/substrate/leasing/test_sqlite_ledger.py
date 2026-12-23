# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P0-1 acceptance tests for SqliteLedger WAL concurrency, Fencing Tokens, DLQ, and decisions."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

from corsi.substrate.leasing import LedgerError, SqliteLedger, StaleFenceError


def _worker_submit_batch(db_path: str, worker_idx: int, count: int, err_queue: multiprocessing.Queue) -> None:
    try:
        ledger = SqliteLedger(db_path)
        owner = f"worker-{worker_idx}"
        for i in range(count):
            exec_id = f"exec-{worker_idx}-{i}"
            ledger.enqueue_execution(exec_id, "stress-run", metadata={"worker": worker_idx})
            gen = ledger.claim_execution(exec_id, owner, ttl_sec=60.0)
            ledger.transition_execution(exec_id, owner, gen, state="Running", driver_type="local_process")
            ledger.commit_execution(
                exec_id,
                owner,
                gen,
                terminal_state="Completed",
                working_elapsed_sec=0.01,
                result_digest=f"digest-{worker_idx}-{i}",
            )
        ledger.close()
    except BaseException as exc:
        err_queue.put(f"{type(exc).__name__}: {exc}")


def test_eight_processes_commit_2000_tasks_with_zero_sqlite_busy(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.sqlite3"
    # Pre-initialize ledger and verify WAL mode.
    root_ledger = SqliteLedger(db_path)
    mode = root_ledger._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"
    root_ledger.close()

    ctx = multiprocessing.get_context("spawn")
    err_queue: multiprocessing.Queue = ctx.Queue()
    processes = [
        ctx.Process(target=_worker_submit_batch, args=(str(db_path), idx, 250, err_queue))
        for idx in range(8)
    ]
    for proc in processes:
        proc.start()
    for proc in processes:
        proc.join(timeout=60)
        assert proc.exitcode == 0

    errors = []
    while not err_queue.empty():
        errors.append(err_queue.get())
    assert errors == []

    verify = SqliteLedger(db_path)
    count = verify._conn.execute(
        "SELECT COUNT(*) FROM execution_ledger WHERE state = 'Completed'"
    ).fetchone()[0]
    assert count == 2000
    assert verify.list_unfinished_executions("stress-run") == []
    verify.close()


def test_stale_fencing_token_blocks_late_worker_writeback_100_percent(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "fence.sqlite3")
    ledger.enqueue_execution("exec-1", "run-1", now=100.0)
    gen_a = ledger.claim_execution("exec-1", "worker-A", ttl_sec=5.0, now=100.0)
    assert gen_a == 1
    ledger.transition_execution("exec-1", "worker-A", gen_a, state="Running", now=101.0)

    # Worker A stalls past TTL; lease expires and Worker B re-claims with gen=2.
    expired = ledger.expire_stale_executions(now=110.0)
    assert expired == ["exec-1"]
    gen_b = ledger.claim_execution("exec-1", "worker-B", ttl_sec=10.0, now=111.0)
    assert gen_b == 2
    ledger.transition_execution("exec-1", "worker-B", gen_b, state="Running", now=112.0)

    # Worker A wakes up and attempts late heartbeat, transition, and result commit -> all rejected!
    with pytest.raises(StaleFenceError):
        ledger.heartbeat_execution("exec-1", "worker-A", gen_a, ttl_sec=5.0, now=113.0)
    with pytest.raises(StaleFenceError):
        ledger.transition_execution("exec-1", "worker-A", gen_a, state="Teardown", now=113.0)
    with pytest.raises(StaleFenceError):
        ledger.commit_execution(
            "exec-1",
            "worker-A",
            gen_a,
            terminal_state="Completed",
            working_elapsed_sec=13.0,
            result_digest="stale-digest",
            now=113.0,
        )

    # Worker B's valid fenced commit succeeds cleanly.
    ledger.commit_execution(
        "exec-1",
        "worker-B",
        gen_b,
        terminal_state="Completed",
        working_elapsed_sec=2.0,
        result_digest="fresh-digest",
        now=114.0,
    )
    row = ledger.get_execution("exec-1")
    assert row is not None
    assert row["state"] == "Completed"
    assert row["owner_id"] == "worker-B"
    assert row["lease_generation"] == 2
    assert row["result_digest"] == "fresh-digest"
    ledger.close()


def test_dead_letters_monotonic_decisions_and_why_diagnostics(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "diag.sqlite3")
    ledger.enqueue_execution("exec-dlq", "run-1", wait_reason="model_rate_limit", now=10.0)
    gen = ledger.claim_execution("exec-dlq", "owner-1", ttl_sec=10.0, now=11.0)
    ledger.transition_execution(
        "exec-dlq",
        "owner-1",
        gen,
        state="Running",
        running_substate="Suspended",
        wait_reason="model_rate_limit",
        now=12.0,
    )
    ledger.commit_execution(
        "exec-dlq",
        "owner-1",
        gen,
        terminal_state="Failed",
        working_elapsed_sec=0.5,
        error_reason="CompilationError: undefined symbol",
        now=13.0,
    )
    ledger.record_dead_letter(
        "exec-dlq",
        "run-1",
        failure_kind="CompilationError",
        reason="undefined symbol",
        retryable=False,
        attempts=1,
        now=13.0,
    )
    dlq = ledger.list_dead_letters("run-1")
    assert len(dlq) == 1
    assert dlq[0]["failure_kind"] == "CompilationError"
    assert dlq[0]["retryable"] is False

    # Monotonic DecisionRecord enforcement.
    ledger.append_decision("stream-1", 0, consumed=["a"], cancelled=[], successors=["b"], state={"step": 0})
    with pytest.raises(LedgerError, match="Non-monotonic"):
        ledger.append_decision("stream-1", 2, consumed=["b"], cancelled=[], successors=[], state={"step": 2})
    ledger.append_decision("stream-1", 1, consumed=["b"], cancelled=[], successors=[], state={"step": 1})
    assert [d["seq"] for d in ledger.load_decisions("stream-1")] == [0, 1]

    report = ledger.why("exec-dlq")
    assert report["execution"]["state"] == "Failed"
    assert len(report["dead_letters"]) == 1
    assert [ev["event_kind"] for ev in report["events"]] == [
        "enqueued",
        "claimed",
        "stage_transition",
        "committed",
        "dead_lettered",
    ]
    assert "Failed" in report["summary"]
    ledger.close()


def test_terminal_state_overwrite_blocked_has_decisions_and_no_duplicate_acquiring_event(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "terminal.sqlite3")
    assert ledger.has_decisions("stream-empty") is False

    ledger.enqueue_execution("exec-term", "run-1", now=10.0)
    gen = ledger.claim_execution("exec-term", "owner-1", ttl_sec=30.0, now=11.0)
    # Immediate Acquiring transition with identical state/substate/wait does not emit duplicate event.
    ledger.transition_execution("exec-term", "owner-1", gen, state="Acquiring", now=11.5)
    ledger.transition_execution("exec-term", "owner-1", gen, state="Running", now=12.0)
    ledger.commit_execution(
        "exec-term",
        "owner-1",
        gen,
        terminal_state="Completed",
        working_elapsed_sec=1.0,
        result_digest="final-digest",
        now=13.0,
    )

    # Late commit or transition with the SAME valid owner_id and lease_generation must fail closed.
    with pytest.raises(StaleFenceError):
        ledger.commit_execution(
            "exec-term",
            "owner-1",
            gen,
            terminal_state="Failed",
            working_elapsed_sec=2.0,
            error_reason="late failure overwrite",
            now=14.0,
        )
    with pytest.raises(StaleFenceError):
        ledger.transition_execution("exec-term", "owner-1", gen, state="Teardown", now=14.0)

    row = ledger.get_execution("exec-term")
    assert row is not None
    assert row["state"] == "Completed"
    assert row["result_digest"] == "final-digest"

    report = ledger.why("exec-term")
    assert [(ev["event_kind"], ev["stage"]) for ev in report["events"]] == [
        ("enqueued", "Queued"),
        ("claimed", "Acquiring"),
        ("stage_transition", "Running"),
        ("committed", "Completed"),
    ]

    ledger.append_decision("stream-empty", 0, consumed=[], cancelled=[], successors=[], state={"ok": True})
    assert ledger.has_decisions("stream-empty") is True
    assert ledger.has_decisions("stream-other") is False
    ledger.close()


def test_append_decision_preserves_wire_buffered_successors(tmp_path: Path) -> None:
    from corsi.orchestration.runtime import _identity
    from corsi.substrate.execution.supervisor import decode

    ledger = SqliteLedger(tmp_path / "wirebuf.sqlite3")
    reqs = [
        {
            "key": "digest-1:diagnose",
            "kind": "call",
            "operator": "diagnose",
            "stage_input": {"blob": b"x" * 20000},
        }
    ]
    encoded = _identity(reqs)
    assert isinstance(encoded, dict)
    assert "$wire_buffers" in encoded

    appended = ledger.append_decision("stream-wire", 0, consumed=[], cancelled=[], successors=encoded, state={"ok": True})
    assert appended["successors"] == encoded

    reloaded = ledger.load_decisions("stream-wire")
    assert len(reloaded) == 1
    assert isinstance(reloaded[0]["successors"], dict)
    decoded = decode(reloaded[0]["successors"])
    assert decoded == reqs
    assert decoded[0]["key"] == "digest-1:diagnose"
    assert decoded[0]["stage_input"]["blob"] == b"x" * 20000
    ledger.close()
