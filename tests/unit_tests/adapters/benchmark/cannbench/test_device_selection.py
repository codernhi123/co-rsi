# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load-aware single/batch dispatch and isolation without executing NPU jobs."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import _eval_config, _grading_identity
from corsi.adapters.benchmark.cannbench.device_selection import (
    build_ascend_probe,
    default_lease_manager,
    dispatch_plan,
    isolated_command,
    leased_device_config,
    normalize,
    parse_status,
)
from corsi.adapters.shared.resource_probes import AscendNpuProbe
from corsi.adapters.target.cannbench import client as cannbench_client
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.leasing import ProbeError, SqliteLedger, SqliteResourceLeaseManager

TABLE = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 90 0 / 0 79000 / 86016 |
| 1 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 20 0 / 0 70000 / 86016 |
| 2 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 20 0 / 0 60000 / 86016 |
| 3 | Ascend950DT | ERROR | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 0 / 86016 |
| 0 | 12345 | VLLMWorker_TP | 75000 |
"""


def config(devices="auto"):
    return dict(
        kind="local",
        device="6",
        device_selection=normalize(dict(policy="least_busy", devices=devices)),
    )


def test_parse_real_table_shape_ignores_processes_and_unhealthy_cards():
    rows = parse_status(TABLE)
    assert [r["device"] for r in rows] == ["0", "1", "2"]
    assert rows[2]["free_memory_mb"] == 26016
    with pytest.raises(AdapterError):
        parse_status("unknown NPU output")


def test_batch_unique_cards_pairs_same_card_and_insufficient_cards_form_waves(monkeypatch):
    queries = []

    def query(*a, **kw):
        queries.append(1)
        return parse_status(TABLE)

    monkeypatch.setattr("corsi.adapters.benchmark.cannbench.device_selection.query_status", query)
    requests = [
        dict(evaluation_id=f"{i}-{role}", dispatch_group=f"pair-{i}") for i in range(4) for role in ("parent", "child")
    ]
    values = dispatch_plan(config(), requests, timeout=10)
    assert len(queries) == 1
    assert [v["device"] for v in values[::2]] == ["2", "1", "0", "2"]
    assert [v["wave"] for v in values[::2]] == [0, 0, 0, 1]
    for a, b in zip(values[::2], values[1::2], strict=False):
        assert a["device"] == b["device"] and (a["phase"], b["phase"]) == (0, 1)
    for wave in (0, 1):
        devices = [v["device"] for v in values if v["wave"] == wave and v["phase"] == 0]
        assert len(devices) == len(set(devices))


def test_single_selection_pool_and_pinned_measurement(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.device_selection.query_status", lambda *a, **k: parse_status(TABLE)
    )
    idle_table = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 90 0 / 0 79000 / 86016 |
| 1 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 2 0 / 0 200 / 86016 |
| 2 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 1 0 / 0 100 / 86016 |
| 0 | 12345 | VLLMWorker_TP | 75000 |
"""
    ledger = SqliteLedger(tmp_path / "leases.sqlite3")
    manager = SqliteResourceLeaseManager(ledger)
    # Treat PID 12345 on card 0 as a foreign wild process so [1, 2] are free and [0] is occupied.
    probe = AscendNpuProbe(runner=lambda: idle_table, uid_lookup=lambda pid: 99999)
    benchmark = SimpleNamespace(config={"eval": config([1, 2])})
    with leased_device_config(
        benchmark, "exec-0", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
    ) as (chosen, receipt):
        assert chosen["device"] == receipt["device"] == "2"
        assert benchmark.config["eval"]["device"] == "6"
        # Concurrent execution cannot grab the already-leased device 2; it gets device 1 instead.
        with leased_device_config(
            benchmark, "exec-1", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
        ) as (chosen2, receipt2):
            assert chosen2["device"] == receipt2["device"] == "1"
            assert chosen2["device"] != chosen["device"]
            # Third concurrent execution sees AdapterError wrapping ResourceBusyError while both are leased.
            with pytest.raises(AdapterError, match="Assigned NPU is busy"):
                with leased_device_config(
                    benchmark, "exec-2", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
                ):
                    pass
    # After exit, lease is verified & released cleanly and device 2 can be acquired again.
    with leased_device_config(
        benchmark, "exec-3", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
    ) as (chosen3, _):
        assert chosen3["device"] == "2"

    benchmark.evaluation_dispatch = {"device": "1", "wave": 0, "phase": 1}
    with leased_device_config(
        benchmark, "exec-pinned", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
    ) as (pinned, _):
        assert pinned["device"] == "1"
    benchmark.evaluation_dispatch = {"device": "0"}
    with pytest.raises(AdapterError):
        with leased_device_config(
            benchmark, "exec-bad-pin", timeout=10, lease_manager=manager, probe=probe, teardown_timeout_sec=0.1
        ):
            pass
    ledger.close()
    with pytest.raises(AdapterError):
        dispatch_plan(config([7]), [dict(evaluation_id="a")], timeout=10)


def test_eval_config_supports_detached_ssh_and_rejects_remote_daemon():
    detached = _eval_config(dict(kind="detached_ssh", ssh_host="npu-box", command="echo ok"))
    assert detached["kind"] == "detached_ssh"
    assert detached["ssh_host"] == "npu-box"
    with pytest.raises(ConfigurationError, match="eval.kind"):
        _eval_config(dict(kind="remote_daemon", command="echo ok"))


def test_private_installations_remove_only_known_global_grading_lock():
    text = isolated_command(
        ("source sdk.sh && flock -w 30 /srv/evaluation.lock bash scripts/run_evaluation.sh --device-id 2"),
        {"project": "/tmp/job/project"},
    )
    assert "flock" not in text
    assert "--system-site-packages" in text and ".corsi-eval-venv/bin/activate" in text
    assert "ASCEND_OPP_PATH=" in text and "unset ASCEND_CUSTOM_OPP_PATH" in text
    assert "bash scripts/run_evaluation.sh --device-id 2" in text


def test_policy_is_frozen_and_legacy_config_unchanged():
    fixed = _eval_config(dict(command="unused", device="6"))
    assert "device_selection" not in fixed
    dynamic = _eval_config(
        dict(
            command="bash scripts/run_evaluation.sh --device-id {device}",
            device_selection=dict(policy="least_busy", devices=[0, 1]),
        ),
    )
    assert _grading_identity(dict(mode="official", eval=dynamic))["device_selection"]["devices"] == ["0", "1"]


@pytest.mark.parametrize("devices", [[], [1, 1], [True], ["../0"]])
def test_normalize_rejects_invalid_devices(devices):
    with pytest.raises(ValueError):
        normalize(dict(policy="least_busy", devices=devices))


def test_opp_installations_use_independent_vendor_directories(tmp_path):
    from corsi.adapters.benchmark.cannbench.device_selection import _OPP_SETUP

    sdk = tmp_path / "sdk-opp"
    (sdk / "vendors").mkdir(parents=True)
    (sdk / "version.info").write_text("sdk-version")
    (sdk / "vendors/original").write_text("unchanged")
    env = dict(os.environ, ASCEND_OPP_PATH=str(sdk))
    first, second = tmp_path / "job-a", tmp_path / "job-b"
    for path in (first, second):  # test-lint: allow-loop (provisions two directories then checks cross-directory isolation)
        subprocess.run([sys.executable, "-c", _OPP_SETUP, str(path)], env=env, check=True, capture_output=True)
        assert (path / "version.info").read_text() == "sdk-version"
        assert not (path / "vendors").is_symlink()
    (first / "vendors/custom").write_text("candidate-a")
    assert not (second / "vendors/custom").exists()
    assert (sdk / "vendors/original").read_text() == "unchanged"


def test_isolated_venv_inherits_dependencies_expanded_by_parent_pth(tmp_path):
    from corsi.adapters.benchmark.cannbench.device_selection import _VENV_SETUP

    parent = tmp_path / "parent/site-packages"
    shared = tmp_path / "shared/site-packages"
    parent.mkdir(parents=True)
    shared.mkdir(parents=True)
    (shared / "corsi_inherited_dependency.py").write_text("VALUE = 'parent-pth-dependency'\n")
    (parent / "dependency.pth").write_text(str(shared) + "\n")
    child = tmp_path / "child"
    child_site = child / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    child_site.mkdir(parents=True)
    bootstrap = (
        f"import site,sys; site.addsitedir(sys.argv[1]); sys.argv=[sys.argv[0],sys.argv[2]]; exec({_VENV_SETUP!r})"
    )
    subprocess.run([sys.executable, "-c", bootstrap, str(parent), str(child)], check=True, capture_output=True)
    check = (
        "import site,sys; site.addsitedir(sys.argv[1]); "
        "import corsi_inherited_dependency; print(corsi_inherited_dependency.VALUE)"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", check, str(child_site)],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "parent-pth-dependency"


def test_default_lease_manager_shares_host_db_path_across_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("CORSI_LEASE_DB_PATH", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    ledger1, mgr1 = default_lease_manager(tmp_path / "run-a", {"kind": "local"})
    ledger2, mgr2 = default_lease_manager(tmp_path / "run-b", {"kind": "local"})
    try:
        expected = tmp_path / "cache" / "corsi" / "leases" / "resource-leases-local.sqlite3"
        assert ledger1.db_path == expected
        assert ledger2.db_path == expected
        assert mgr1.ledger.db_path == mgr2.ledger.db_path
    finally:
        ledger1.close()
        ledger2.close()

    custom = tmp_path / "custom" / "leases.sqlite3"
    monkeypatch.setenv("CORSI_LEASE_DB_PATH", str(custom))
    ledger3, _ = default_lease_manager(tmp_path / "run-c", {"kind": "ssh", "ssh_host": "npu-box"})
    try:
        assert ledger3.db_path == custom
    finally:
        ledger3.close()


def test_build_ascend_probe_ssh_uses_remote_uid_lookup_without_local_proc(monkeypatch):
    ssh_calls = []

    def fake_ssh(cfg, script, *, timeout):
        ssh_calls.append(script)
        if script == "npu-smi info":
            return {"code": 0, "timed_out": False, "stdout": TABLE, "stderr": ""}
        if script.startswith("ps -o uid="):
            return {"code": 1, "timed_out": False, "stdout": "", "stderr": ""}
        raise AssertionError(f"unexpected ssh script: {script}")

    monkeypatch.setattr("corsi.adapters.target.cannbench.client._ssh", fake_ssh)
    monkeypatch.setattr(
        "corsi.substrate.leasing.probe_spi.default_pid_uid",
        lambda pid: (_ for _ in ()).throw(AssertionError("must not read local /proc")),
    )
    probe = build_ascend_probe(
        {"kind": "detached_ssh", "ssh_host": "remote-npu", "device_selection": {"query_timeout": 5}}
    )
    snaps = probe.inspect()
    assert probe.host_id == "remote-npu"
    assert any(c.startswith("ps -o uid= -p 12345") for c in ssh_calls)
    card0 = next(s for s in snaps if s.resource_id == "0")
    assert card0.foreign_occupied is True


def test_leased_device_config_affinity_probe_error_host_id_and_release_telemetry(tmp_path, monkeypatch):
    idle_table = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 1 0 / 0 100 / 86016 |
| 1 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 2 0 / 0 200 / 86016 |
"""
    ledger = SqliteLedger(tmp_path / "leases.sqlite3")
    manager = SqliteResourceLeaseManager(ledger)
    # Custom probe host_id differs from config ssh_host -> req.host_id must match active_probe.host_id.
    custom_probe = AscendNpuProbe(runner=lambda: idle_table, host_id="custom-node")
    ssh_cfg = dict(
        kind="detached_ssh",
        ssh_host="other-host",
        device="0",
        device_selection=normalize(dict(policy="least_busy", devices=[0, 1])),
    )
    bench = SimpleNamespace(
        run_id="r-aff",
        config={"eval": ssh_cfg},
        evaluation_dispatch={"device": "1", "group": "pair-xyz"},
    )
    with leased_device_config(
        bench, "exec-aff", timeout=10, lease_manager=manager, probe=custom_probe, teardown_timeout_sec=0.1
    ) as (chosen, receipt):
        assert chosen["device"] == "1"
        assert receipt["affinity_group"] == "pair-xyz"
        binding = ledger._conn.execute(
            "SELECT resource_ids_json FROM affinity_bindings WHERE domain='ascend_npu' AND affinity_group='pair-xyz'"
        ).fetchone()
        assert json.loads(binding["resource_ids_json"]) == ["1"]

    # ProbeError must convert to non-retryable AdapterError with failure_kind=ProbeError.
    failing_probe = AscendNpuProbe(runner=lambda: (_ for _ in ()).throw(ProbeError("smi hung")), host_id="local")
    bench_fail = SimpleNamespace(run_id="r-probe-err", config={"eval": config([0, 1])})
    with pytest.raises(AdapterError) as exc_info:
        with leased_device_config(
            bench_fail, "exec-err", timeout=10, lease_manager=manager, probe=failing_probe
        ):
            pass
    assert exc_info.value.retryable is False
    assert exc_info.value.facts == {"failure_kind": "ProbeError"}

    # release_after_verify returning False or raising must emit telemetry instead of silently passing.
    emitted = []
    monkeypatch.setattr(
        "corsi.substrate.telemetry.runtime_logging.emit",
        lambda event, **kw: emitted.append((event, kw)),
    )
    monkeypatch.setattr(manager, "release_after_verify", lambda *a, **kw: False)
    with leased_device_config(
        bench_fail, "exec-q", timeout=10, lease_manager=manager, probe=AscendNpuProbe(runner=lambda: idle_table)
    ):
        pass
    assert emitted and emitted[-1][0] == "resource_lease_quarantined"
    assert emitted[-1][1]["level"] == "WARNING"

    def _boom(*a, **kw):
        raise RuntimeError("ledger locked")

    monkeypatch.setattr(manager, "release_after_verify", _boom)
    with leased_device_config(
        bench_fail, "exec-rel-err", timeout=10, lease_manager=manager, probe=AscendNpuProbe(runner=lambda: idle_table)
    ):
        pass
    assert emitted[-1][0] == "resource_lease_release_error"
    assert emitted[-1][1]["level"] == "WARNING"
    ledger.close()


def test_paired_comparison_uses_leased_device_config_with_affinity(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.cannbench.measurements.paired_comparison import measure_pair

    idle_table = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 100 / 86016 |
| 1 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 5 0 / 0 500 / 86016 |
"""
    ledger = SqliteLedger(tmp_path / "pair-leases.sqlite3")
    probe = AscendNpuProbe(runner=lambda: idle_table)
    manager = SqliteResourceLeaseManager(ledger, probes={"ascend_npu": probe})
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.device_selection.default_lease_manager", lambda *a, **k: (None, manager)
    )
    monkeypatch.setattr("corsi.adapters.benchmark.cannbench.device_selection.build_ascend_probe", lambda *a, **k: probe)
    seen_affinities = []
    seen_devices = []

    class FakeBench:
        run_id = "pair-run"
        directory = tmp_path
        evaluation_dispatch = None
        config = {
            "eval": {
                "kind": "local",
                "device": "1",
                "command": "bash scripts/run_evaluation.sh --device-id {device}",
                "remote_workdir": "",
                "timeout": 30,
                "device_selection": normalize({"policy": "least_busy", "devices": [0, 1]}),
            },
            "profiling": {"automatic": False},
        }

        def prepare(self, cfg, ctx):
            return {
                "tasks": [
                    {
                        "task_id": "level1/exp::val",
                        "content_id": "c1",
                        "split": "val",
                        "public_input": {"spec_dir": "level1/exp", "official_name": "exp"},
                    }
                ]
            }

        def grade_official_project(self, task, bundle, ref, *, timeout):
            seen_affinities.append(self.evaluation_dispatch.get("affinity_group"))
            seen_devices.append(self.config["eval"]["device"])
            # Inner leased_device_config should reuse outer lease without collision.
            with leased_device_config(self, "inner", timeout=timeout) as (inner_cfg, _):
                assert inner_cfg["device"] == self.config["eval"]["device"]
            return {
                "scores": {"correct": 1.0, "score": 10.0},
                "public_feedback": {"cases": [{"case_id": "level1/exp_1"}], "evaluation": {"build_status": "passed"}},
            }

    res = measure_pair(
        FakeBench(),
        {"A": {"a.cpp": b"int a=1;"}, "B": {"a.cpp": b"int a=2;"}},
        {"level1/exp_1"},
        timeout=20,
    )
    assert res["verdict"] == "PASS"
    assert res["measurement_device"] == "0"
    assert seen_devices == ["0", "0"]
    assert len(set(seen_affinities)) == 1 and seen_affinities[0].startswith("pair-")
    ledger.close()


def test_self_contained_dispatch_detached_paths_retries_and_uncertain_failures(tmp_path):
    remote_root = tmp_path / "remote-root"
    (remote_root / "project").mkdir(parents=True)
    (remote_root / "project" / "secret_large.bin").write_bytes(b"MUST_NOT_FETCH")
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def local_transport(cmd, stdin_data, t):
        proc = subprocess.run(["/bin/bash", "-c", cmd], input=stdin_data, capture_output=True, timeout=t)
        return {"code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr, "timed_out": False}

    seen_cmds = []
    poll_attempts = {"n": 0}

    def flaky_poll_transport(cmd, stdin_data, t):
        seen_cmds.append(cmd)
        if "_alive_members" in cmd and "status.json" in cmd and "lost" in cmd:
            poll_attempts["n"] += 1
            if poll_attempts["n"] == 1:
                return {"code": 255, "stdout": b"", "stderr": b"ssh glitch", "timed_out": False}
        return local_transport(cmd, stdin_data, t)

    bench = SimpleNamespace(
        run_id="det-run",
        directory=tmp_path,
        write_evidence=lambda name, data: {"path": name, "sha256": "0" * 64},
    )
    cfg = {"kind": "detached_ssh", "ssh_host": "npu-box", "device": "2", "cwd": ""}
    vals = {
        "nonce": "n1",
        "remote_project": str(remote_root / "project"),
        "remote_reports": str(remote_root / "reports"),
    }
    result = cannbench_client.dispatch_detached(
        bench,
        workspace,
        cfg,
        vals,
        "echo detached-hello; echo detached-err >&2",
        timeout=15.0,
        transport=flaky_poll_transport,
        poll_interval_sec=0.02,
    )
    assert result["code"] == 0
    assert "detached-hello" in result["stdout"]
    assert "detached-err" in result["stderr"]
    assert poll_attempts["n"] >= 2
    assert result["execution_handle"]["driver_type"] == "detached_ssh"
    runner_dir = remote_root / "runner"
    assert (runner_dir / "meta.json").is_file()
    assert (runner_dir / "status.json").is_file()
    assert "import base64" in (runner_dir / "runner.py").read_text(encoding="utf-8")
    assert not (remote_root / "project" / "runner.py").exists()
    assert not (workspace / "detached-logs" / "secret_large.bin").exists()
    spec_written = json.loads((runner_dir / "spec.json").read_text(encoding="utf-8"))
    assert "/bin/bash" in (runner_dir / "runner.py").read_text(encoding="utf-8")
    assert spec_written["env"]["CORSI_DEVICE"] == "2"

    # verify_clean == False -> _remote_uncertain
    def unclean_transport(cmd, stdin_data, t):
        if "'clean'" in cmd:
            return {"code": 0, "stdout": json.dumps({"clean": False}).encode(), "stderr": b"", "timed_out": False}
        return local_transport(cmd, stdin_data, t)

    ws_unclean = tmp_path / "ws-unclean"
    ws_unclean.mkdir()
    with pytest.raises(AdapterError) as exc_unclean:
        cannbench_client.dispatch_detached(
            bench,
            ws_unclean,
            cfg,
            {"nonce": "n2", "remote_runner": str(tmp_path / "r2")},
            "echo ok",
            timeout=10.0,
            transport=unclean_transport,
            poll_interval_sec=0.02,
        )
    assert exc_unclean.value.fatal is True
    assert exc_unclean.value.facts["remote_execution"]["status"] == "uncertain"

    # returncode=None (process died externally without status.json) -> _remote_uncertain (never code=0)
    def lost_returncode_transport(cmd, stdin_data, t):
        if "status.json" in cmd and "lost" in cmd:
            return {
                "code": 0,
                "stdout": json.dumps({"alive": False, "status": "lost", "returncode": None}).encode(),
                "stderr": b"",
                "timed_out": False,
            }
        if "'clean'" in cmd:
            return {"code": 0, "stdout": json.dumps({"clean": True}).encode(), "stderr": b"", "timed_out": False}
        return local_transport(cmd, stdin_data, t)

    ws_lost = tmp_path / "ws-lost"
    ws_lost.mkdir()
    with pytest.raises(AdapterError) as exc_lost:
        cannbench_client.dispatch_detached(
            bench,
            ws_lost,
            cfg,
            {"nonce": "n3", "remote_runner": str(tmp_path / "r3")},
            "echo ok",
            timeout=10.0,
            transport=lost_returncode_transport,
            poll_interval_sec=0.02,
        )
    assert exc_lost.value.fatal is True
    assert exc_lost.value.facts["remote_execution"]["status"] == "uncertain"
