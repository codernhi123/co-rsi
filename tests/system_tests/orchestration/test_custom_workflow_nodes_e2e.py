# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay E2E test for SDK-only custom workflow nodes, parallelism, mutex, and receipt recovery."""

from __future__ import annotations

import ast
import contextlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from corsi.kernel.assembly import resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.state.journal import Journal
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe import make_config

pytestmark = pytest.mark.replay_e2e

_EXTERNAL_MODULE_SOURCE = '''# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure external custom workflow package importing only corsi.orchestration.sdk."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from pathlib import Path

from corsi.orchestration.sdk import (
    OperatorContext,
    OrchestrationContext,
    ResourceRequest,
)


def _connect_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _record_interval(db_path: str, node: str, attempt: int, start_ts: float, end_ts: float) -> None:
    with contextlib.closing(_connect_db(db_path)) as conn:
        conn.execute(
            "INSERT INTO node_intervals (node, attempt, start_ts, end_ts) VALUES (?, ?, ?, ?)",
            (node, attempt, start_ts, end_ts),
        )
        conn.commit()


def _record_submission(db_path: str, node: str, job_id: str, start_ts: float, end_ts: float) -> None:
    with contextlib.closing(_connect_db(db_path)) as conn:
        conn.execute(
            "INSERT INTO submissions (node, job_id, start_ts, end_ts) VALUES (?, ?, ?, ?)",
            (node, job_id, start_ts, end_ts),
        )
        conn.commit()


def _wait_for_flag(flag_path: Path, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not flag_path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for barrier flag: {flag_path.name}")
        time.sleep(0.01)


def _next_attempt(counter_path: Path) -> int:
    attempt = 1
    if counter_path.exists():
        attempt = int(counter_path.read_text(encoding="utf-8").strip() or "0") + 1
    counter_path.write_text(str(attempt), encoding="utf-8")
    return attempt


class _NodeBase:
    """Shared config normalization for custom subprocess ReadOperator nodes."""

    @classmethod
    def normalize_config(cls, config: dict | None, *, base_dir: str | Path) -> dict:
        del base_dir
        return dict(config or {})


class CompileNode(_NodeBase):
    """Subprocess ReadOperator for compile step."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()

    def __init__(self, db_path: str, state_dir: str) -> None:
        self.db_path = db_path
        self.state_dir = state_dir

    def run(self, request: dict, ctx: OperatorContext) -> dict:
        del ctx
        start_ts = time.monotonic()
        end_ts = time.monotonic()
        _record_interval(self.db_path, "compile", 1, start_ts, end_ts)
        return {"node": "compile", "artifact": str(request.get("artifact", "kernel.bin"))}


class SimulateNode(_NodeBase):
    """Subprocess ReadOperator overlapping in time with MeasureNode (no shared mutex)."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()

    def __init__(self, db_path: str, state_dir: str) -> None:
        self.db_path = db_path
        self.state_dir = state_dir

    def run(self, request: dict, ctx: OperatorContext) -> dict:
        del request, ctx
        state = Path(self.state_dir)
        start_ts = time.monotonic()
        (state / "sim_entered.flag").write_text("1", encoding="utf-8")
        _wait_for_flag(state / "measure_entered.flag")
        end_ts = time.monotonic()
        _record_interval(self.db_path, "simulate", 1, start_ts, end_ts)
        (state / "sim_done.flag").write_text("1", encoding="utf-8")
        return {"node": "simulate", "ok": True}


class MeasureNode(_NodeBase):
    """Subprocess ReadOperator holding timing_mutex with receipt-backed crash recovery."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()
    supports_receipt_recovery = True
    resource_request = ResourceRequest("timing_mutex", 1)

    def __init__(self, db_path: str, state_dir: str) -> None:
        self.db_path = db_path
        self.state_dir = state_dir

    def run(self, request: dict, ctx: OperatorContext) -> dict:
        state = Path(self.state_dir)
        jobs = list(request.get("jobs") or ("job-1", "job-2", "job-3", "job-4"))
        attempt = _next_attempt(state / "measure.attempt")
        start_ts = time.monotonic()
        (state / "measure_entered.flag").write_text("1", encoding="utf-8")
        _wait_for_flag(state / "sim_entered.flag")

        prior = ctx.last_receipt if isinstance(ctx.last_receipt, dict) else {}
        seen_completed = list(prior.get("completed_jobs") or ())
        completed = list(seen_completed)
        crash_flag = state / "measure_crashed_once.flag"

        for job_id in jobs:
            if job_id in completed:
                continue
            j_start = time.monotonic()
            j_end = time.monotonic()
            _record_submission(self.db_path, "measure", job_id, j_start, j_end)
            completed.append(job_id)
            if callable(ctx.save_receipt):
                ctx.save_receipt({"completed_jobs": list(completed), "attempt": attempt})
            if len(completed) == 2 and not crash_flag.exists():
                _wait_for_flag(state / "sim_done.flag")
                _wait_for_flag(state / "profile_submitted.flag")
                crash_flag.write_text("1", encoding="utf-8")
                _record_interval(self.db_path, "measure", attempt, start_ts, time.monotonic())
                os._exit(137)

        end_ts = time.monotonic()
        _record_interval(self.db_path, "measure", attempt, start_ts, end_ts)
        return {
            "node": "measure",
            "attempt": attempt,
            "seen_completed": seen_completed,
            "completed_jobs": completed,
        }


class ProfileNode(_NodeBase):
    """Subprocess ReadOperator serialized against MeasureNode by timing_mutex."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()
    resource_request = ResourceRequest("timing_mutex", 1)

    def __init__(self, db_path: str, state_dir: str) -> None:
        self.db_path = db_path
        self.state_dir = state_dir

    def run(self, request: dict, ctx: OperatorContext) -> dict:
        del request, ctx
        start_ts = time.monotonic()
        end_ts = time.monotonic()
        _record_interval(self.db_path, "profile", 1, start_ts, end_ts)
        return {"node": "profile", "ok": True}


class Orchestrator:
    """External SDK-only orchestrator running compile then parallel simulate/measure/profile."""

    configurable_operators = ("compile", "simulate", "measure", "profile")
    fixed_operators: dict[str, dict] = {}
    required_training_splits: frozenset[str] = frozenset()
    normal_endings = ("done",)

    @staticmethod
    def normalize_config(raw_config: dict | None) -> dict:
        return dict(raw_config or {})

    def run(self, ctx: OrchestrationContext) -> dict:
        rt = ctx.runtime
        ops = ctx.operators
        state_dir = Path(str(ctx.config.get("state_dir") or ""))

        compile_res = rt.compute(
            "node:compile",
            ops["compile"],
            request={"artifact": "kernel.bin"},
            slot="compile",
        )
        h_sim = rt.submit_compute(
            "node:simulate",
            ops["simulate"],
            request={"artifact": compile_res.get("artifact")},
            slot="simulate",
        )
        h_meas = rt.submit_compute(
            "node:measure",
            ops["measure"],
            request={"jobs": ["job-1", "job-2", "job-3", "job-4"]},
            slot="measure",
        )
        h_prof = rt.submit_compute(
            "node:profile",
            ops["profile"],
            request={"target": "timing"},
            slot="profile",
        )
        prof_flag = state_dir / "profile_submitted.flag"
        if not prof_flag.exists():
            prof_flag.write_text(str(time.monotonic()), encoding="utf-8")

        pending = [h_sim, h_meas, h_prof]
        results = {}
        while pending:
            done = rt.wait_any(pending)
            pending = [item for item in pending if item is not done]
            outcome = done.result()
            if outcome.failed:
                raise outcome.error
            results[outcome.key] = outcome.value

        rt.save_state(
            key="workflow_summary",
            value={
                "compile": compile_res,
                "simulate": results.get("node:simulate"),
                "measure": results.get("node:measure"),
                "profile": results.get("node:profile"),
            },
        )
        rt.evaluate("val:root", ctx.root, "val")
        return rt.finish("done", [ctx.root])
'''

_CRASH_DRIVER_SCRIPT = """
import json
import os
import sys
from pathlib import Path

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe

cfg_path = Path(sys.argv[1])
ws = Path(sys.argv[2])
run_dir = Path(sys.argv[3])
state_dir = Path(sys.argv[4])

cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
resolved = normalize_recipe(cfg, base_dir=ws, components=True)

def _crash_after_measure_saved(label: str) -> None:
    crash_flag = state_dir / "measure_crashed_once.flag"
    driver_flag = state_dir / "driver_crashed.flag"
    if label == "compute:saved" and crash_flag.exists() and not driver_flag.exists():
        driver_flag.write_text("1", encoding="utf-8")
        os._exit(137)

with create_run(resolved, run_dir=run_dir) as prepared:
    prepared._kernel.checkpoint = _crash_after_measure_saved
    prepared.run()
"""


def _init_cluster_db(db_path: Path) -> None:
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=30.0)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE submissions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "node TEXT NOT NULL, "
            "job_id TEXT NOT NULL, "
            "start_ts REAL NOT NULL, "
            "end_ts REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE node_intervals ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "node TEXT NOT NULL, "
            "attempt INTEGER NOT NULL, "
            "start_ts REAL NOT NULL, "
            "end_ts REAL NOT NULL)"
        )
        conn.commit()


def _corsi_imports(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "corsi" or alias.name.startswith("corsi."):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "corsi" or module.startswith("corsi."):
                found.append(module)
    return found


def _overlaps(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _query_db(db_path: Path) -> tuple[list[tuple[str, str, float, float]], dict[str, list[tuple[float, float]]]]:
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=30.0)) as conn:
        submissions = conn.execute(
            "SELECT node, job_id, start_ts, end_ts FROM submissions ORDER BY id"
        ).fetchall()
        raw_intervals = conn.execute(
            "SELECT node, start_ts, end_ts FROM node_intervals ORDER BY id"
        ).fetchall()
    intervals: dict[str, list[tuple[float, float]]] = {}
    for node, start_ts, end_ts in raw_intervals:
        intervals.setdefault(str(node), []).append((float(start_ts), float(end_ts)))
    return submissions, intervals


def _build_recipe(ws: Path, db_path: Path, state_dir: Path) -> dict[str, Any]:
    cfg = make_config(ws)
    cfg["pythonpath"] = ["."]
    cfg["loop"]["max_retries"] = 0
    cfg["loop"]["max_attempts"] = 1
    cfg["loop"]["stage_overrides"] = {
        "compile": {"timeout": 30},
        "simulate": {"timeout": 30},
        "measure": {"timeout": 30},
        "profile": {"timeout": 30},
    }
    cfg["loop"]["scheduling"] = {
        "quotas": {
            "search": {"frontier": 3},
            "compute": {"slots": 3},
        }
    }
    node_cfg = {"db_path": str(db_path), "state_dir": str(state_dir)}
    cfg["orchestrator"] = {
        "module": "custom_nodes_pkg.workflow",
        "name": "Orchestrator",
        "config": dict(node_cfg),
        "operators": {
            "compile": {"module": "custom_nodes_pkg.workflow", "name": "CompileNode", "config": dict(node_cfg)},
            "simulate": {"module": "custom_nodes_pkg.workflow", "name": "SimulateNode", "config": dict(node_cfg)},
            "measure": {"module": "custom_nodes_pkg.workflow", "name": "MeasureNode", "config": dict(node_cfg)},
            "profile": {"module": "custom_nodes_pkg.workflow", "name": "ProfileNode", "config": dict(node_cfg)},
        },
    }
    return cfg


def test_custom_workflow_nodes_parallel_mutex_and_receipt_resume_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External SDK-only orchestrator runs 4 custom nodes with overlap, mutex, and cross-session resume."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    ws = tmp_path / "workspace"
    pkg_dir = ws / "custom_nodes_pkg"
    state_dir = tmp_path / "barriers"
    pkg_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    workflow_py = pkg_dir / "workflow.py"
    workflow_py.write_text(_EXTERNAL_MODULE_SOURCE, encoding="utf-8")

    # Prove zero internal corsi imports in the external orchestrator package.
    bad_imports = [name for name in _corsi_imports(workflow_py) if name != "corsi.orchestration.sdk"]
    assert not bad_imports, f"External orchestrator must import only SDK, got: {bad_imports}"

    db_path = tmp_path / "cluster.db"
    _init_cluster_db(db_path)

    cfg = _build_recipe(ws, db_path, state_dir)
    cfg_path = tmp_path / "recipe.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    run_dir = tmp_path / "runs" / "custom-nodes-e2e"

    # Run Phase 1 in a child process that hard-crashes right after MeasureNode saves its 2/4 receipt.
    child = subprocess.run(
        [sys.executable, "-c", _CRASH_DRIVER_SCRIPT, str(cfg_path), str(ws), str(run_dir), str(state_dir)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert child.returncode == 137, f"Expected driver hard crash (137), got {child.returncode}: {child.stderr}"
    assert (state_dir / "measure_crashed_once.flag").exists()
    assert (state_dir / "driver_crashed.flag").exists()

    mid_submissions, _mid_intervals = _query_db(db_path)
    mid_jobs = [job_id for node, job_id, _s, _e in mid_submissions if node == "measure"]
    assert mid_jobs == ["job-1", "job-2"], f"Expected exactly 2 submissions before resume, got {mid_jobs}"

    # Resume in a brand-new session to finish job-3/job-4 and profile without re-submitting job-1/job-2.
    with resume_run(run_dir) as resumed:
        run_id = resumed.run_id
        resumed_outcome = resumed.run()
        assert resumed_outcome.get("reason") == "done"

    # Verify independent archive/journal records for all 4 custom nodes.
    assert (run_dir / "runtime").is_dir()
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"), run_id=run_id)
    archive = Archive(run_dir, run_id, snapshots={run_id: store}, read_only=True)
    journal = Journal(archive)
    for slot in ("compile", "simulate", "measure", "profile"):  # test-lint: allow-loop (checks 4 node terminals in one archive)
        term = journal.get(f"call:node:{slot}:terminal")
        assert isinstance(term, dict), f"Missing terminal record for custom node {slot}"
        assert term.get("status") == "completed"
    summary_raw = journal.get("orchestration:workflow_summary")
    assert isinstance(summary_raw, dict)
    summary_val = decode(summary_raw.get("value"))
    assert isinstance(summary_val, dict)
    measure_summary = summary_val.get("measure")
    assert isinstance(measure_summary, dict)
    assert measure_summary.get("attempt") == 2
    assert measure_summary.get("seen_completed") == ["job-1", "job-2"]
    assert measure_summary.get("completed_jobs") == ["job-1", "job-2", "job-3", "job-4"]

    submissions, intervals = _query_db(db_path)
    measure_jobs = [job_id for node, job_id, _s, _e in submissions if node == "measure"]
    assert len(submissions) == 4, f"Expected exact 4 submissions in cluster DB, got {submissions}"
    assert measure_jobs == ["job-1", "job-2", "job-3", "job-4"]

    sim_intervals = intervals.get("simulate", ())
    meas_intervals = intervals.get("measure", ())
    prof_intervals = intervals.get("profile", ())
    assert sim_intervals, "Missing simulate interval"
    assert len(meas_intervals) == 2, f"Expected crash + recovery intervals for measure, got {meas_intervals}"
    assert prof_intervals, "Missing profile interval"

    # profile was submitted while measure attempt 1 held timing_mutex (proven by profile_submitted.flag barrier).
    assert float((state_dir / "profile_submitted.flag").read_text(encoding="utf-8")) < meas_intervals[0][1]

    # simulate and measure must run concurrently (real wall-clock overlap via barrier flags).
    assert any(_overlaps(sim_iv, meas_iv) for sim_iv in sim_intervals for meas_iv in meas_intervals), (
        f"Expected simulate and measure to overlap: sim={sim_intervals}, measure={meas_intervals}"
    )

    # profile and measure share ResourceRequest("timing_mutex", 1) so must never overlap.
    for prof_iv in prof_intervals:
        for meas_iv in meas_intervals:
            assert not _overlaps(prof_iv, meas_iv), (
                f"Expected profile and measure to be mutually exclusive: profile={prof_iv}, measure={meas_iv}"
            )
