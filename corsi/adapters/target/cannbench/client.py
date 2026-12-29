# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage an operator project and collect the official verifier execution."""

import base64
import io
import json
import os
import posixpath
import shlex
import tarfile
import time
import uuid
from pathlib import Path

from corsi.adapters.shared.project_bundle import unpack
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.process.command import bash_command, run
from corsi.substrate.process.environment import clean_child_environment


def measure(benchmark, task, data, *, timeout, correctness_only, read_report, failure_facts):
    workspace = benchmark.directory / "grading-workspaces" / uuid.uuid4().hex
    try:
        unpack(data, workspace / "project")
    except ValueError as exc:
        raise AdapterError(f"Candidate project bundle is invalid: {exc}", fatal=True) from exc
    reports = workspace / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    from corsi.adapters.benchmark.cannbench.device_selection import isolated_command, leased_device_config

    started = time.monotonic()
    with leased_device_config(benchmark, workspace.name, timeout=timeout) as (config, assignment):
        return _measure_with_leased_device(
            benchmark, workspace, reports, data, task, config, assignment, started, timeout,
            correctness_only=correctness_only, read_report=read_report, failure_facts=failure_facts,
            isolated_command=isolated_command,
        )


def _measure_with_leased_device(
    benchmark, workspace, reports, data, task, config, assignment, started, timeout,
    *, correctness_only, read_report, failure_facts, isolated_command,
):
    values = dict(
        cann_bench=config["cwd"] or "",
        project=str(workspace / "project"),
        task=task.task_id,
        task_dir=f"tasks/{task.public_input['spec_dir']}",
        operator=task.public_input["official_name"],
        reports=str(reports),
        device=config["device"] or "",
        run_id=benchmark.run_id,
        nonce=uuid.uuid4().hex,
    )

    def _remaining():
        return max(0.01, min(timeout, config["timeout"]) - (time.monotonic() - started))

    if min(timeout, config["timeout"]) - (time.monotonic() - started) <= 0:
        raise AdapterError("NPU selection exhausted the evaluation timeout", retryable=True)
    is_ssh = config["kind"] in ("ssh", "detached_ssh")
    if is_ssh:
        upload(config, workspace, values, _remaining())
    command = _format(config["command"], values)
    if config.get("device_selection"):
        command = isolated_command(command, values)
    if correctness_only:
        command += " --no-perf"
    if is_ssh:
        script = f"cd {shlex.quote(config['cwd'])} && {command}" if config["cwd"] else command
        result = dispatch_remote(benchmark, workspace, config, values, script, timeout=_remaining())
    else:
        result = run(
            bash_command(command),
            cwd=config["cwd"] or None,
            timeout=_remaining(),
        )
    from corsi.adapters.benchmark.cannbench.feedback import build_status, compile_log_tail

    pushed_reports = result.pop("remote_report_bundle", None)
    if pushed_reports is not None:
        import hashlib

        raw = base64.b64decode(pushed_reports["data"], validate=True)
        if pushed_reports.get("encoding") != "tar+gzip+base64" or hashlib.sha256(raw).hexdigest() != pushed_reports.get(
            "sha256"
        ):
            raise AdapterError("Remote report bundle identity mismatch", fatal=True)
        unpack(raw, reports)

    result["device_assignment"] = assignment

    compilation_failed = build_status(result.get("stdout", "") + "\n" + result.get("stderr", "")) == "failed"
    if compilation_failed:
        result["compile_log"] = compile_log_tail(config, values["project"], timeout=_remaining())
    log = json.dumps(result, ensure_ascii=False).encode("utf-8")
    log_ref = benchmark.write_evidence(f"cannbench/{workspace.name}-execution.json", log)
    if compilation_failed:
        # Compilation has no final report to download. Preserve its public
        # diagnostics before the missing-report path can obscure the cause.
        raise AdapterError(
            "Official evaluation compilation failed", retryable=False, facts=failure_facts(None, task, result)
        )
    if result["timed_out"]:
        raise AdapterError("Official evaluation timed out", retryable=False, facts=failure_facts(None, task, result))
    if is_ssh and pushed_reports is None:
        try:
            download(config, reports, values, _remaining())
        except AdapterError as exc:
            raise AdapterError(
                "Official evaluation report download failed", retryable=True, facts=failure_facts(None, task, result)
            ) from exc
    report, artifact = read_report(reports)
    if report is None:
        raise AdapterError(
            f"Official evaluation produced no report (exit {result['code']})",
            retryable=True,
            facts=failure_facts(None, task, result),
        )
    return report, artifact, log_ref, result, config


_DETACHED_RUNNER_SCRIPT = """import base64
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

runner_dir = Path(sys.argv[1])
spec = json.loads((runner_dir / "spec.json").read_text(encoding="utf-8"))
env = dict(os.environ)
env.pop("PYTHONPATH", None)
for k, v in (spec.get("env") or {}).items():
    env[str(k)] = str(v)


def _atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


with (
    open(runner_dir / "stdout.log", "wb") as out_f,
    open(runner_dir / "stderr.log", "wb") as err_f,
):
    try:
        proc = subprocess.Popen(
            ["/bin/bash", "-lc", spec["script"]],
            cwd=spec.get("cwd") or None,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
        )
    except Exception as exc:
        _atomic_write(
            runner_dir / "status.json",
            {"status": "failed", "returncode": -1, "finished_at": time.time(), "error": str(exc)},
        )
        raise
    _atomic_write(
        runner_dir / "meta.json",
        {
            "execution_id": spec.get("execution_id", ""),
            "runner_pid": os.getpid(),
            "pid": proc.pid,
            "pgid": proc.pid,
            "started_at": time.time(),
        },
    )
    rc = proc.wait()
    _atomic_write(
        runner_dir / "status.json",
        {
            "status": "completed" if rc == 0 else "failed",
            "returncode": rc,
            "finished_at": time.time(),
            "pid": proc.pid,
            "pgid": proc.pid,
        },
    )
"""

_DETACHED_PROBE_LIB = """import ctypes, errno, json, os, shutil, signal, subprocess, sys, time
from pathlib import Path

def _alive_members(pgid: int, runner_pid: int):
    if type(pgid) is not int or pgid <= 0 or type(runner_pid) is not int or runner_pid <= 0:
        raise RuntimeError("Invalid pgid or runner_pid")
    if sys.platform.startswith("linux") and os.path.isdir("/proc"):
        group_pids = []
        runner_alive = False
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            except (FileNotFoundError, ProcessLookupError):
                continue
            idx = raw.rfind(") ")
            if idx < 0:
                continue
            fields = raw[idx + 2 :].split()
            if len(fields) < 3 or fields[0] == "Z":
                continue
            p_pgid = int(fields[2])
            if p_pgid == pgid:
                group_pids.append(pid)
            if pid == runner_pid:
                runner_alive = True
        return group_pids, runner_alive
    if sys.platform == "darwin":
        try:
            api = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            class _BSDInfo(ctypes.Structure):
                _fields_ = [
                    ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
                    ("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("uid", ctypes.c_uint32),
                    ("gid", ctypes.c_uint32), ("ruid", ctypes.c_uint32), ("rgid", ctypes.c_uint32),
                    ("svuid", ctypes.c_uint32), ("svgid", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
                    ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
                    ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32), ("jobc", ctypes.c_uint32),
                    ("tdev", ctypes.c_uint32), ("tpgid", ctypes.c_uint32),
                    ("nice", ctypes.c_int32), ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64),
                ]
            api.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
            api.proc_listpids.restype = ctypes.c_int
            api.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            api.proc_pidinfo.restype = ctypes.c_int
            def _info(pid):
                row = _BSDInfo()
                ctypes.set_errno(0)
                sz = api.proc_pidinfo(pid, 3, 0, ctypes.byref(row), ctypes.sizeof(row))
                if sz != ctypes.sizeof(row):
                    err = ctypes.get_errno()
                    if sz == 0 and err in (errno.ESRCH, errno.ENOENT):
                        return None
                    raise RuntimeError(f"proc_pidinfo failed: {err}")
                return row
            ctypes.set_errno(0)
            cnt = api.proc_listpids(2, pgid, None, 0)
            if cnt < 0 or (cnt == 0 and ctypes.get_errno()):
                raise RuntimeError("proc_listpids failed")
            cap = max(256, cnt + 1024)
            buf = (ctypes.c_int * (cap // 4))()
            ctypes.set_errno(0)
            used = api.proc_listpids(2, pgid, buf, ctypes.sizeof(buf))
            if used < 0 or used % 4 or (used == 0 and ctypes.get_errno()):
                raise RuntimeError("proc_listpids failed")
            group_pids = []
            for pid in set(buf[: used // 4]):
                if pid <= 0:
                    continue
                row = _info(pid)
                if row is not None and row.status != 5 and row.pgid == pgid:
                    group_pids.append(pid)
            rinfo = _info(runner_pid)
            runner_alive = rinfo is not None and rinfo.status != 5
            return group_pids, runner_alive
        except OSError:
            pass
    ps_bin = shutil.which("ps", path=os.defpath)
    if ps_bin is None:
        raise RuntimeError("ps unavailable")
    ps_env = dict(os.environ)
    ps_env.pop("PYTHONPATH", None)
    ps_env["LC_ALL"] = "C"
    proc = subprocess.run(
        [ps_bin, "-eo", "pid=,pgid=,stat="],
        capture_output=True, text=True, timeout=5, env=ps_env,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError("ps failed")
    group_pids = []
    runner_alive = False
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        if parts[2].startswith("Z"):
            continue
        pid, p_pgid = int(parts[0]), int(parts[1])
        if p_pgid == pgid:
            group_pids.append(pid)
        if pid == runner_pid:
            runner_alive = True
    return group_pids, runner_alive
"""


def _remote_runner_dir(benchmark, values):
    if values.get("remote_runner"):
        return values["remote_runner"]
    if values.get("remote_root"):
        return posixpath.join(values["remote_root"].rstrip("/"), "runner")
    if values.get("remote_project"):
        return posixpath.join(posixpath.dirname(values["remote_project"].rstrip("/")), "runner")
    return f"/tmp/corsi-grading/{benchmark.run_id}/{values['nonce']}/runner"


def _unpack_logs_tar(tar_bytes: bytes, logs_dir: Path) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    if not tar_bytes:
        return
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile() or member.name not in ("stdout.log", "stderr.log"):
                continue
            extracted = tf.extractfile(member)
            if extracted is not None:
                (logs_dir / member.name).write_bytes(extracted.read())


def dispatch_detached(
    benchmark,
    workspace,
    config,
    values,
    script,
    *,
    timeout,
    transport=None,
    poll_interval_sec=0.1,
    max_poll_errors=3,
    dispatch_ref=None,
):
    """Execute a CANNBench remote job via self-contained detached SSH (survives disconnects)."""
    remote_exec = transport or (
        lambda remote_cmd, stdin_data, t: _ssh_binary(config, remote_cmd, timeout=t, data=stdin_data)
    )
    remote_runner = _remote_runner_dir(benchmark, values)
    execution_id = f"{benchmark.run_id}:{values['nonce']}"
    spec = {
        "execution_id": execution_id,
        "run_id": benchmark.run_id,
        "script": script,
        "cwd": config.get("cwd") or None,
        "env": {"CORSI_DEVICE": str(config.get("device") or "")},
    }

    last_result: dict[str, object] = {
        "phase": "init",
        "code": -1,
        "timed_out": False,
        "stdout": b"",
        "stderr": b"",
    }

    def _text(value: object) -> str:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("utf-8", "replace")
        if isinstance(value, str):
            return value
        return "" if value is None else str(value)

    def _uncertain(phase: str | None = None, result: dict | None = None):
        ref = dispatch_ref
        if ref is None:
            ref = benchmark.write_evidence(
                f"cannbench/{workspace.name}-remote-dispatch.json",
                json.dumps(
                    dict(attempt_id=values["nonce"], remote_reports=values.get("remote_reports"))
                ).encode("utf-8"),
            )
        record = result if isinstance(result, dict) else last_result
        log_payload = {
            "phase": phase or str(record.get("phase") or "detached_ssh"),
            "code": record.get("code"),
            "timed_out": bool(record.get("timed_out")),
            "stdout": _text(record.get("stdout")),
            "stderr": _text(record.get("stderr")),
        }
        log_ref = benchmark.write_evidence(
            f"cannbench/{workspace.name}-execution.json",
            json.dumps(log_payload, ensure_ascii=False).encode("utf-8"),
        )
        return _remote_uncertain(benchmark, workspace, ref, log_ref=log_ref)

    def _run_remote(
        cmd: str,
        *,
        call_timeout: float,
        stdin_data: bytes | None = None,
        phase: str = "detached_ssh",
    ) -> dict:
        nonlocal last_result
        try:
            res = remote_exec(cmd, stdin_data, max(1.0, float(call_timeout)))
        except Exception as exc:
            last_result = {
                "phase": phase,
                "code": -1,
                "timed_out": isinstance(exc, TimeoutError),
                "stdout": b"",
                "stderr": str(exc),
            }
            raise
        if isinstance(res, dict):
            last_result = {"phase": phase, **res}
        return res

    runner_b64 = base64.b64encode(_DETACHED_RUNNER_SCRIPT.encode("utf-8")).decode("ascii")
    spec_b64 = base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")
    launch_py = (
        "import base64,json,subprocess,sys,time; from pathlib import Path\n"
        f"rd=Path({remote_runner!r}); rd.mkdir(parents=True, exist_ok=True)\n"
        f"(rd/'runner.py').write_bytes(base64.b64decode({runner_b64!r}))\n"
        f"(rd/'spec.json').write_bytes(base64.b64decode({spec_b64!r}))\n"
        "p=subprocess.Popen([sys.executable, str(rd/'runner.py'), str(rd)], "
        "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL, close_fds=True)\n"
        "meta=rd/'meta.json'; status=rd/'status.json'; end=time.monotonic()+5.0\n"
        "while time.monotonic()<end:\n"
        "    if meta.is_file():\n"
        "        print(meta.read_text(encoding='utf-8')); sys.exit(0)\n"
        "    if status.is_file() or p.poll() is not None:\n"
        "        break\n"
        "    time.sleep(0.01)\n"
        "sys.exit(1)\n"
    )
    launch_res = _run_remote(
        "python3 -c " + shlex.quote(launch_py),
        call_timeout=min(30.0, max(5.0, float(timeout))),
        phase="launch",
    )
    if launch_res.get("timed_out") or launch_res.get("code") != 0:
        raise _uncertain(phase="launch", result=launch_res)
    try:
        meta = json.loads((launch_res.get("stdout") or b"").decode("utf-8", "replace"))
        pgid = int(meta["pgid"])
        runner_pid = int(meta["runner_pid"])
        if pgid <= 0 or runner_pid <= 0:
            raise ValueError("invalid pid/pgid")
    except Exception as exc:
        raise _uncertain(phase="launch", result=launch_res) from exc

    def _poll_once(call_timeout: float) -> dict:
        poll_py = (
            _DETACHED_PROBE_LIB
            + "\n"
            + f"rd = Path({remote_runner!r}); status_file = rd / 'status.json'\n"
            + "if status_file.is_file():\n"
            + "    data = json.loads(status_file.read_text(encoding='utf-8'))\n"
            + "    payload = {'alive': False, 'status': data.get('status', 'completed'), "
            + "'returncode': data.get('returncode')}\n"
            + "    print(json.dumps(payload))\n"
            + "    sys.exit(0)\n"
            + f"group_pids, runner_alive = _alive_members({pgid}, {runner_pid})\n"
            + "if group_pids or runner_alive:\n"
            + "    print(json.dumps({'alive': True, 'status': 'running'}))\n"
            + "    sys.exit(0)\n"
            + "if status_file.is_file():\n"
            + "    data = json.loads(status_file.read_text(encoding='utf-8'))\n"
            + "    payload = {'alive': False, 'status': data.get('status', 'completed'), "
            + "'returncode': data.get('returncode')}\n"
            + "    print(json.dumps(payload))\n"
            + "    sys.exit(0)\n"
            + "print(json.dumps({'alive': False, 'status': 'lost', 'returncode': None}))\n"
        )
        res = _run_remote("python3 -c " + shlex.quote(poll_py), call_timeout=call_timeout, phase="poll")
        if res.get("timed_out") or res.get("code") != 0:
            raise TimeoutError("Remote poll failed or timed out")
        return json.loads((res.get("stdout") or b"").decode("utf-8", "replace"))

    def _drain(grace_sec: float = 5.0) -> dict | None:
        drain_py = (
            _DETACHED_PROBE_LIB
            + "\n"
            + f"pgid, rpid = {pgid}, {runner_pid}\n"
            + f"rd = Path({remote_runner!r}); status_file = rd / 'status.json'\n"
            + "try:\n"
            + "    os.killpg(pgid, signal.SIGTERM)\n"
            + "except ProcessLookupError:\n"
            + "    pass\n"
            + f"end = time.monotonic() + {float(grace_sec)}\n"
            + "while time.monotonic() < end:\n"
            + "    gp, ra = _alive_members(pgid, rpid)\n"
            + "    if not gp:\n"
            + "        break\n"
            + "    time.sleep(0.05)\n"
            + "gp, ra = _alive_members(pgid, rpid)\n"
            + "if gp:\n"
            + "    try:\n"
            + "        os.killpg(pgid, signal.SIGKILL)\n"
            + "    except ProcessLookupError:\n"
            + "        pass\n"
            + "if ra and rpid != pgid:\n"
            + "    try:\n"
            + "        os.kill(rpid, signal.SIGKILL)\n"
            + "    except ProcessLookupError:\n"
            + "        pass\n"
            + "end2 = time.monotonic() + 1.0\n"
            + "while time.monotonic() < end2 and not status_file.is_file():\n"
            + "    gp, ra = _alive_members(pgid, rpid)\n"
            + "    if not gp and not ra:\n"
            + "        break\n"
            + "    time.sleep(0.02)\n"
            + "if status_file.is_file():\n"
            + "    data = json.loads(status_file.read_text(encoding='utf-8'))\n"
            + "    payload = {'alive': False, 'status': data.get('status', 'failed'), "
            + "'returncode': data.get('returncode')}\n"
            + "    print(json.dumps(payload))\n"
            + "else:\n"
            + "    print(json.dumps({'alive': False, 'status': 'killed', 'returncode': None}))\n"
        )
        try:
            res = _run_remote("python3 -c " + shlex.quote(drain_py), call_timeout=grace_sec + 10.0, phase="drain")
            if res.get("timed_out") or res.get("code") != 0:
                return None
            return json.loads((res.get("stdout") or b"").decode("utf-8", "replace"))
        except Exception:
            return None

    def _verify_clean() -> bool:
        verify_py = (
            _DETACHED_PROBE_LIB
            + "\n"
            + "try:\n"
            + f"    gp1, ra1 = _alive_members({pgid}, {runner_pid})\n"
            + "    if gp1 or ra1:\n"
            + "        print(json.dumps({'clean': False}))\n"
            + "        sys.exit(0)\n"
            + "    time.sleep(0.05)\n"
            + f"    gp2, ra2 = _alive_members({pgid}, {runner_pid})\n"
            + "    print(json.dumps({'clean': not gp2 and not ra2}))\n"
            + "except Exception:\n"
            + "    print(json.dumps({'clean': False}))\n"
        )
        try:
            res = _run_remote("python3 -c " + shlex.quote(verify_py), call_timeout=10.0, phase="verify_clean")
            if res.get("timed_out") or res.get("code") != 0:
                return False
            parsed = json.loads((res.get("stdout") or b"").decode("utf-8", "replace"))
            return parsed.get("clean") is True
        except Exception:
            return False

    deadline = time.monotonic() + max(0.01, float(timeout))
    timed_out = False
    status: dict[str, object] = {"status": "running", "alive": True}
    poll_errors = 0
    while True:
        try:
            status = dict(_poll_once(min(15.0, max(2.0, deadline - time.monotonic()))))
            poll_errors = 0
        except (AdapterError, OSError, ValueError) as exc:
            if isinstance(exc, AdapterError) and not exc.retryable:
                raise _uncertain(phase="poll") from exc
            poll_errors += 1
            if time.monotonic() >= deadline:
                timed_out = True
                drained = _drain(grace_sec=5.0)
                if drained is not None:
                    status = drained
                break
            if poll_errors >= max_poll_errors:
                raise _uncertain(phase="poll") from exc
            time.sleep(min(poll_interval_sec, max(0.01, deadline - time.monotonic())))
            continue
        if not status.get("alive"):
            break
        if time.monotonic() >= deadline:
            timed_out = True
            drained = _drain(grace_sec=5.0)
            if drained is not None:
                status = drained
            break
        time.sleep(min(poll_interval_sec, max(0.01, deadline - time.monotonic())))

    if not _verify_clean():
        raise _uncertain(phase="verify_clean")

    fetch_py = (
        "import io,sys,tarfile; from pathlib import Path\n"
        f"rd=Path({remote_runner!r}); buf=io.BytesIO()\n"
        "with tarfile.open(fileobj=buf, mode='w:gz') as tf:\n"
        "    for name in ('stdout.log', 'stderr.log'):\n"
        "        p=rd/name\n"
        "        if p.is_file() and not p.is_symlink():\n"
        "            tf.add(p, arcname=name)\n"
        "sys.stdout.buffer.write(buf.getvalue())\n"
    )
    logs_dir = workspace / "detached-logs"
    fetch_res = _run_remote("python3 -c " + shlex.quote(fetch_py), call_timeout=30.0, phase="fetch_logs")
    if fetch_res.get("timed_out") or fetch_res.get("code") != 0:
        raise _uncertain(phase="fetch_logs", result=fetch_res)
    try:
        _unpack_logs_tar(fetch_res.get("stdout") or b"", logs_dir)
    except (tarfile.TarError, ValueError, EOFError) as exc:
        raise _uncertain(phase="fetch_logs", result=fetch_res) from exc

    if status.get("returncode") is None:
        raise _uncertain(phase="status")

    stdout_file = logs_dir / "stdout.log"
    stderr_file = logs_dir / "stderr.log"
    stdout = stdout_file.read_text(encoding="utf-8", errors="replace") if stdout_file.exists() else ""
    stderr = stderr_file.read_text(encoding="utf-8", errors="replace") if stderr_file.exists() else ""
    return {
        "code": int(status["returncode"]),
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": timed_out,
        "execution_handle": {
            "execution_id": execution_id,
            "driver_type": "detached_ssh",
            "remote_ref": f"{config.get('ssh_host', '')}:{remote_runner}",
        },
    }


def dispatch_remote(benchmark, workspace, config, values, script, *, timeout):
    """Delegate remote CANNBench grading to self-contained detached SSH execution."""
    if config.get("remote_execution") == "detached":
        from corsi.adapters.target.cannbench.detached import dispatch

        return dispatch(benchmark, workspace, config, values, script, timeout=timeout)

    dispatch_ref = benchmark.write_evidence(
        f"cannbench/{workspace.name}-remote-dispatch.json",
        json.dumps(dict(attempt_id=values["nonce"], remote_reports=values.get("remote_reports"))).encode("utf-8"),
    )
    try:
        return dispatch_detached(
            benchmark, workspace, config, values, script, timeout=timeout, dispatch_ref=dispatch_ref
        )
    except AdapterError as exc:
        if exc.fatal:
            raise
        raise _remote_uncertain(benchmark, workspace, dispatch_ref) from exc
    except Exception as exc:
        raise _remote_uncertain(benchmark, workspace, dispatch_ref) from exc


def _remote_uncertain(benchmark, workspace, dispatch_ref, *, log_ref=None):
    state = dict(status="uncertain", dispatch=dispatch_ref, execution_log=log_ref)
    ref = benchmark.write_evidence(
        f"cannbench/{workspace.name}-remote-status.json",
        json.dumps(state).encode("utf-8"),
    )
    return AdapterError(
        "Remote evaluation completion is unconfirmed",
        fatal=True,
        facts=dict(remote_execution=dict(status="uncertain", evidence=ref)),
    )


def uncertain_session_evidence(benchmark, remote):
    """Copy temporary verifier identity into its managing stage's private evidence."""
    from corsi.substrate.storage._archive_storage import read_regular

    status = json.loads(read_regular(benchmark.directory, remote["evidence"]["path"]))
    dispatch = json.loads(read_regular(benchmark.directory, status["dispatch"]["path"]))
    log = status.get("execution_log")
    if log is not None:
        execution = json.loads(read_regular(benchmark.directory, log["path"]))
        status["execution_log"] = {key: execution[key] for key in ("code", "timed_out") if key in execution}
    status["dispatch"] = dispatch
    return status


def upload(config, workspace, values, budget):
    """Stage the candidate project and empty report/runner directories on the host."""
    template = config["remote_workdir"] or "/tmp/corsi-grading/{run_id}/{nonce}"
    remote = _format(template, values)
    values["remote_root"] = remote
    values["remote_project"] = f"{remote}/project"
    values["remote_reports"] = f"{remote}/reports"
    values["remote_runner"] = f"{remote}/runner"
    values["project"] = values["remote_project"]
    values["reports"] = values["remote_reports"]
    prepare = (
        f"mkdir -p {shlex.quote(values['remote_project'])}"
        f" {shlex.quote(values['remote_reports'])}"
        f" {shlex.quote(values['remote_runner'])}"
        f" && tar -xzf - -C {shlex.quote(values['remote_project'])}"
    )
    from corsi.adapters.shared.project_bundle import pack

    result = _ssh_binary(config, prepare, timeout=min(budget, 300), data=pack(workspace / "project"))
    if result["timed_out"] or result["code"] != 0:
        raise AdapterError(
            f"Remote project staging failed (exit {result['code']}): {result['stderr'].strip()[:300]}",
            retryable=True,
        )


def download(config, reports, values, budget):
    """Copy the host report directory back so ``_report`` can read it locally."""
    remote = shlex.quote(values["remote_reports"])
    # Raw profiler trees contain host-specific, deeply nested paths that exceed
    # Windows MAX_PATH. Keep them on the verifier; fetch reports and logs only.
    result = _ssh_binary(
        config,
        "tar --exclude=prof_data --exclude='.corsi-task-*' -czf - -C " + remote + " .",
        timeout=min(budget, 300),
    )
    if result["timed_out"] or result["code"] != 0:
        raise AdapterError(f"Remote report download failed (exit {result['code']})", retryable=True)
    try:
        unpack(result["stdout"], reports)
    except (ValueError, EOFError) as exc:
        raise AdapterError(f"Remote report bundle is invalid: {exc}", retryable=True) from exc


def _format(template, values):
    result = template
    for key, value in values.items():
        result = result.replace("{" + key + "}", value)
    return result


def _ssh_argv(config, script):
    target = f"{config['ssh_user']}@{config['ssh_host']}" if config["ssh_user"] else config["ssh_host"]
    return [
        "ssh",
        "-T",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=20",
        target,
        # ssh joins its arguments into one remote command line, so the remote
        # shell must receive the quoting we build here instead of bare argv.
        "bash -lc " + shlex.quote(script),
    ]


def _ssh_text(config, script):
    """Flatten a remote command so it can be piped to or from a local process."""
    return " ".join(shlex.quote(part) for part in _ssh_argv(config, script))


def _ssh(config, script, *, timeout):
    if config.get("password_env"):
        result = _ssh_binary(config, script, timeout=timeout)
        return dict(
            result,
            stdout=result["stdout"].decode("utf-8", "replace"),
            stderr=result["stderr"].decode("utf-8", "replace"),
        )
    return run(_ssh_argv(config, script), timeout=timeout, env=_ssh_env(config))


def _ssh_binary(config, script, *, timeout, data=None):
    """Transport tar bytes without passing them through a text shell pipeline."""
    if not config.get("password_env"):
        from corsi.substrate.process.command import run_binary

        return run_binary(_ssh_argv(config, script), timeout=timeout, env=_ssh_env(config), data=data)
    try:
        import paramiko
    except ImportError as exc:
        raise AdapterError("Password SSH requires the corsi[cannbench] extra", fatal=True) from exc
    password = os.environ.get(config["password_env"])
    if not password:
        raise AdapterError("SSH password environment variable is not set", fatal=True)
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        client.connect(
            config["ssh_host"],
            username=config["ssh_user"] or None,
            password=password,
            timeout=min(timeout, 20),
            auth_timeout=min(timeout, 20),
            banner_timeout=min(timeout, 20),
            allow_agent=False,
            look_for_keys=False,
        )
        channel = client.get_transport().open_session(timeout=timeout)
        channel.settimeout(timeout)
        channel.exec_command("bash -lc " + shlex.quote(script))
        if data:
            channel.sendall(data)
        channel.shutdown_write()
        out, err = io.BytesIO(), io.BytesIO()
        deadline = time.monotonic() + timeout
        while True:
            while channel.recv_ready():
                out.write(channel.recv(65536))
            while channel.recv_stderr_ready():
                err.write(channel.recv_stderr(65536))
            exited = channel.eof_received and channel.exit_status_ready()
            if exited and not (channel.recv_ready() or channel.recv_stderr_ready()):
                break
            if time.monotonic() >= deadline:
                channel.close()
                return dict(code=-1, stdout=out.getvalue(), stderr=err.getvalue(), timed_out=True)
            time.sleep(0.01)
        return dict(
            code=channel.recv_exit_status(),
            stdout=out.getvalue(),
            stderr=err.getvalue(),
            timed_out=False,
        )
    except (OSError, paramiko.SSHException) as exc:
        raise AdapterError(f"SSH transport failed: {type(exc).__name__}", retryable=True) from exc
    finally:
        client.close()


def _ssh_env(config):
    """Password authentication without sshpass: OpenSSH asks this program."""
    askpass = config["askpass"]
    if not askpass:
        return None
    env = clean_child_environment(preserve_host_pythonpath=False)
    env.update(
        SSH_ASKPASS=askpass,
        SSH_ASKPASS_REQUIRE="force",
        DISPLAY=env.get("DISPLAY") or ":0",
    )
    return env
