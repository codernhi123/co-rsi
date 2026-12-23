# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANNBench Ascend NPU domain declarations, lease-backed device binding, and command isolation."""

from __future__ import annotations

import os
import re
import shlex
from contextlib import contextmanager
from pathlib import Path

from corsi.adapters.shared.resource_probes import AscendNpuProbe
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import ConfigurationError, fields, number
from corsi.substrate.leasing import (
    ProbeError,
    ResourceBusyError,
    ResourceRequest,
    SqliteLedger,
    SqliteResourceLeaseManager,
)


def normalize(value):
    if value is None:
        return None
    value = fields(value, dict(devices="auto", query_timeout=10), ("policy",))
    if value["policy"] != "least_busy":
        raise ConfigurationError("eval.device_selection.policy", "Expected least_busy")
    devices = value["devices"]
    if devices != "auto":
        invalid = "Expected unique nonnegative numeric device IDs"
        if not isinstance(devices, list) or not devices:
            raise ConfigurationError("eval.device_selection.devices", invalid)
        normalized = [str(device) for device in devices]
        if len(set(normalized)) != len(devices):
            raise ConfigurationError("eval.device_selection.devices", invalid)
        for raw, device in zip(devices, normalized, strict=True):
            if isinstance(raw, bool) or not isinstance(raw, (str, int)) or not re.fullmatch(r"[0-9]{1,4}", device):
                raise ConfigurationError("eval.device_selection.devices", invalid)
        value["devices"] = normalized
    number(value["query_timeout"], "eval.device_selection.query_timeout")
    return value


def parse_status(text):
    """Parse npu-smi NPU/HBM rows via AscendNpuProbe, adapting ProbeError to AdapterError."""
    try:
        rows = AscendNpuProbe.parse_npu_smi(text)
    except ProbeError as exc:
        raise AdapterError("NPU status has no usable utilization/HBM rows", fatal=True) from exc
    result = []
    for row in rows:
        if not row["healthy"]:
            continue
        result.append(
            dict(
                device=str(row["resource_id"]),
                utilization=float(row["used_ratio"]) * 100.0,
                free_memory_mb=float(row["free_memory_mb"]),
            )
        )
    if not result:
        raise AdapterError("NPU status has no usable utilization/HBM rows", fatal=True)
    return result


def build_ascend_probe(config, *, timeout=None):
    """Build a Fail-Closed AscendNpuProbe using local npu-smi or short SSH probe."""
    policy = config.get("device_selection") or {}
    effective_timeout = timeout or policy.get("query_timeout", 10)
    if config.get("kind") in ("ssh", "detached_ssh"):
        from corsi.adapters.target.cannbench.client import _ssh

        def ssh_runner():
            result = _ssh(config, "npu-smi info", timeout=effective_timeout)
            if result.get("timed_out") or result.get("code") != 0:
                raise ProbeError("Remote Ascend NPU query failed or timed out")
            return result.get("stdout", "")

        def remote_uid_lookup(pid: int) -> int | None:
            # Never read local /proc/<pid> for PIDs observed on a remote SSH host.
            if type(pid) is not int or pid <= 0:
                return None
            try:
                res = _ssh(config, f"ps -o uid= -p {pid}", timeout=min(5.0, float(effective_timeout)))
            except Exception:
                return None
            if res.get("timed_out") or res.get("code") != 0:
                return None
            raw = (res.get("stdout") or "").strip()
            return int(raw) if raw.isdigit() else None

        return AscendNpuProbe(
            runner=ssh_runner,
            query_timeout_sec=effective_timeout,
            uid_lookup=remote_uid_lookup,
            host_id=config.get("ssh_host") or "ssh",
        )
    return AscendNpuProbe(query_timeout_sec=effective_timeout, host_id="local")


def query_status(config, *, timeout):
    """Query live healthy Ascend NPU snapshots via AscendNpuProbe."""
    probe = build_ascend_probe(config, timeout=timeout)
    try:
        snapshots = probe.inspect()
    except ProbeError as exc:
        raise AdapterError("NPU load query failed or timed out", retryable=True) from exc
    rows = [
        dict(device=s.resource_id, utilization=s.used_ratio * 100.0, free_memory_mb=s.free_memory_mb)
        for s in snapshots
        if s.healthy
    ]
    if not rows:
        raise AdapterError("NPU status has no usable utilization/HBM rows", fatal=True)
    return rows


def dispatch_plan(config, requests, *, timeout):
    """Plan wave/phase/affinity assignments over healthy allowed Ascend NPUs."""
    policy = config["device_selection"]
    observed = query_status(config, timeout=min(timeout, policy["query_timeout"]))
    available = sorted(
        (r for r in observed if policy["devices"] == "auto" or r["device"] in policy["devices"]),
        key=lambda r: (r["utilization"], -r["free_memory_mb"], int(r["device"])),
    )
    if not available:
        raise AdapterError("No healthy allowed NPU has usable load data", fatal=True)
    groups, occurrence, result = {}, {}, []
    for row in requests:
        group = row.get("dispatch_group") or row["evaluation_id"]
        slot = groups.setdefault(group, len(groups))
        phase = occurrence.get(group, 0)
        occurrence[group] = phase + 1
        device = available[slot % len(available)]
        result.append(
            dict(
                device=device["device"],
                wave=slot // len(available),
                phase=phase,
                policy="least_busy",
                observed_load=device,
                group=group,
            )
        )
    return result


def default_lease_manager(
    base_dir: Path | str | None = None,
    config: dict | None = None,
) -> tuple[SqliteLedger, SqliteResourceLeaseManager]:
    """Open the host-shared SQLite lease ledger for exclusive NPU allocation."""
    override = os.environ.get("CORSI_LEASE_DB_PATH")
    if override:
        db_path = Path(override)
    else:
        cfg = config or {}
        host_tag = re.sub(r"[^a-zA-Z0-9._-]", "_", cfg.get("ssh_host") or "local")
        cache_root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
        db_path = cache_root / "corsi" / "leases" / f"resource-leases-{host_tag}.sqlite3"
    ledger = SqliteLedger(db_path)
    return ledger, SqliteResourceLeaseManager(ledger)


@contextmanager
def leased_device_config(
    benchmark,
    execution_id: str,
    *,
    timeout: float,
    affinity_group: str | None = None,
    lease_manager: SqliteResourceLeaseManager | None = None,
    probe: AscendNpuProbe | None = None,
    ttl_sec: float | None = None,
    teardown_timeout_sec: float = 30.0,
):
    """Acquire an exclusive SQLite-fenced Ascend NPU lease and verify release on exit."""
    config = benchmark.config["eval"]
    policy = config.get("device_selection")
    if not policy:
        yield config, dict(device=config["device"], policy="fixed")
        return

    hint = getattr(benchmark, "evaluation_dispatch", None)
    effective_affinity = affinity_group if affinity_group is not None else (
        hint.get("group") if isinstance(hint, dict) else None
    )
    allowed_devices = None if policy["devices"] == "auto" else tuple(str(d) for d in policy["devices"])
    if hint is not None:
        pinned = hint.get("device")
        invalid = "Assigned NPU is outside the allowed pool"
        if not isinstance(pinned, str) or not re.fullmatch(r"[0-9]{1,4}", pinned):
            raise AdapterError(invalid, fatal=True)
        if allowed_devices is not None and pinned not in allowed_devices:
            raise AdapterError(invalid, fatal=True)
        if hint.get("lease_generation") is not None:
            # Outer scope (e.g. paired_comparison) already owns this fenced lease.
            yield dict(config, device=pinned), dict(hint)
            return
        allowed_devices = (pinned,)

    owned_ledger: SqliteLedger | None = None
    if lease_manager is None:
        base_dir = getattr(benchmark, "directory", None) or Path.cwd()
        owned_ledger, lease_manager = default_lease_manager(base_dir, config)

    active_probe = probe or build_ascend_probe(config, timeout=min(timeout, policy["query_timeout"]))
    lease_manager.register_probe(active_probe)
    owner_id = f"{getattr(benchmark, 'run_id', 'cannbench')}:{execution_id}"
    req = ResourceRequest(
        domain="ascend_npu",
        count=1,
        affinity_group=effective_affinity,
        allowed_ids=allowed_devices,
        host_id=getattr(active_probe, "host_id", None) or (config.get("ssh_host") or "local"),
    )
    try:
        try:
            generation, assigned = lease_manager.acquire(
                execution_id,
                owner_id,
                req,
                ttl_sec=max(60.0, float(ttl_sec or timeout)),
            )
        except ProbeError as exc:
            raise AdapterError(
                f"NPU probe failed (Fail-Closed): {exc}",
                retryable=False,
                facts={"failure_kind": "ProbeError"},
            ) from exc
        except ResourceBusyError as exc:
            raise AdapterError(f"Assigned NPU is busy: {exc}", retryable=True) from exc
        except Exception as exc:
            raise AdapterError(f"No healthy allowed NPU available: {exc}", fatal=True) from exc

        device = assigned[0]
        receipt = dict(
            hint or {},
            device=device,
            policy="leased_least_busy",
            lease_generation=generation,
            affinity_group=effective_affinity,
        )
        try:
            yield dict(config, device=device), receipt
        finally:
            from corsi.substrate.telemetry import runtime_logging

            try:
                released = lease_manager.release_after_verify(
                    execution_id,
                    owner_id,
                    generation,
                    active_probe,
                    teardown_timeout_sec=teardown_timeout_sec,
                )
                if not released:
                    runtime_logging.emit(
                        "resource_lease_quarantined",
                        level="WARNING",
                        message=f"NPU {device} release verification failed; resource quarantined",
                        execution_id=execution_id,
                        owner_id=owner_id,
                        device=device,
                        lease_generation=generation,
                    )
            except Exception as exc:
                runtime_logging.emit(
                    "resource_lease_release_error",
                    level="WARNING",
                    message=f"NPU {device} release verification failed with {type(exc).__name__}: {exc}",
                    execution_id=execution_id,
                    owner_id=owner_id,
                    device=device,
                    lease_generation=generation,
                )
    finally:
        if owned_ledger is not None:
            owned_ledger.close()


def isolated_command(command, values):
    """Keep the official entry; isolate candidate installations per workspace."""
    entry = "bash scripts/run_evaluation.sh"
    if entry not in command:
        raise ValueError("Dynamic CANN grading requires bash scripts/run_evaluation.sh")
    evaluator_lock = (
        r"""\bflock\s+-w\s+[0-9]+\s+(?:'[^']*evaluation\.lock'|"""
        r""""[^"]*evaluation\.lock"|[^\s;&|]*evaluation\.lock)\s+"""
    )
    command = re.sub(evaluator_lock, "", command)
    project = shlex.quote(values["project"])
    bootstrap = (
        f"python3 -m venv --system-site-packages {project}/.corsi-eval-venv && "
        f"python3 -c {shlex.quote(_VENV_SETUP)} {project}/.corsi-eval-venv && "
        f"source {project}/.corsi-eval-venv/bin/activate && "
        f"python3 -c {shlex.quote(_OPP_SETUP)} {project}/.corsi-opp && "
        f"export ASCEND_OPP_PATH={project}/.corsi-opp && unset ASCEND_CUSTOM_OPP_PATH && "
    )
    return command.replace(entry, bootstrap + entry, 1)


_OPP_SETUP = """import os,sys,pathlib
base=pathlib.Path(os.environ['ASCEND_OPP_PATH']).resolve()
target=pathlib.Path(sys.argv[1]); target.mkdir(exist_ok=True)
for entry in base.iterdir():
    if entry.name != 'vendors':
        dest=target/entry.name
        if not dest.exists(): dest.symlink_to(entry, target_is_directory=entry.is_dir())
(target/'vendors').mkdir(exist_ok=True)
"""


_VENV_SETUP = """import site,sys,pathlib
root=pathlib.Path(sys.argv[1])
dest=root/'lib'/('python%d.%d'%sys.version_info[:2])/'site-packages'/'corsi-base-runtime.pth'
# A prepared runtime may itself use .pth to load SDK/torch/build dependencies.
# Writing only its direct site roots loses those transitive paths in the child.
expanded=[p for p in sys.path if p and pathlib.Path(p).name in ('site-packages','dist-packages')]
paths=dict.fromkeys(str(pathlib.Path(p).resolve()) for p in [*site.getsitepackages(),*expanded])
dest.write_text('\\n'.join(paths)+'\\n',encoding='utf-8')
"""
