# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted transport and sandbox policy for Agent-authored kernel microprobes."""

import json
import os
import posixpath
import re
import shlex
import time
import uuid
from pathlib import Path

from corsi.adapters.benchmark.cannbench.measurements.scripts.run_kernel_experiment import (
    resolve_build_timeout,
    validate_manifest,
)
from corsi.adapters.shared.project_bundle import digest, pack, tree_digest, unpack
from corsi.adapters.target.cannbench.client import _format, _ssh, _ssh_binary, dispatch_remote
from corsi.substrate.process.command import bash_command, run


def sandbox_argv(image, project, tools, output, device, name, *, devices=None, groups=(), build_timeout=None):
    if not re.fullmatch(r"[0-9]{1,2}", device):
        raise ValueError("The platform must select one physical NPU")
    required = {posixpath.join("/dev", f"davinci{device}"), "/dev/davinci_manager"}
    allowed = required | {"/dev/devmm_svm", "/dev/hisi_hdc"}
    devices = sorted(required if devices is None else devices)
    if not required <= set(devices) <= allowed or any(type(g) is not int or not 0 <= g < 2**32 for g in groups):
        raise ValueError("Unsupported platform device capabilities")
    return [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--user=10001:10001",
        "--pids-limit=256",
        "--memory=8g",
        "--cpus=4",
        "--tmpfs=/tmp:rw,nosuid,nodev,size=1g,mode=1777",
        *("--device=" + p for p in devices),
        *("--group-add=" + str(g) for g in sorted(set(groups))),
        "--mount",
        f"type=bind,src={project},dst=/work",
        "--mount",
        f"type=bind,src={tools},dst=/tools,readonly",
        "--mount",
        f"type=bind,src={output},dst=/output",
        "--mount",
        "type=bind,src=/usr/local/Ascend/driver,dst=/usr/local/Ascend/driver,readonly",
        "--workdir=/work",
        "--env=HOME=/tmp",
        "--env=ASCEND_RT_VISIBLE_DEVICES=" + device,
        *(("--env=CANNBUILD_BUILD_TIMEOUT=" + str(build_timeout),) if build_timeout is not None else ()),
        "--entrypoint=bash",
        image,
        "-lc",
        "source /usr/local/Ascend/ascend-toolkit/set_env.sh && "
        "exec python3 /tools/run_kernel_experiment.py /work /output/result.json 0",
    ]


def device_capabilities(config, device, timeout):
    if not re.fullmatch(r"[0-9]{1,2}", device):
        raise ValueError("Expected one platform-selected device")
    paths = [
        posixpath.join("/dev", f"davinci{device}"),
        "/dev/davinci_manager",
        "/dev/devmm_svm",
        "/dev/hisi_hdc",
    ]
    code = (
        "import os,stat,json;paths=" + repr(paths) + "; "
        "found=[(p,os.stat(p).st_gid) for p in paths if "
        "os.path.exists(p) and stat.S_ISCHR(os.stat(p).st_mode)];"
        "print(json.dumps(dict(devices=[p for p,g in found],groups=sorted({g for p,g in found}))))"
    )
    script = "python3 -c " + shlex.quote(code)
    result = (
        _ssh(config, script, timeout=timeout)
        if config["kind"] in ("ssh", "detached_ssh")
        else run(bash_command(script), timeout=timeout)
    )
    if result["timed_out"] or result["code"] != 0:
        raise RuntimeError("NPU device capability discovery failed")
    value = json.loads(result["stdout"])
    if (
        set(value) != {"devices", "groups"}
        or not isinstance(value["devices"], list)
        or not isinstance(value["groups"], list)
    ):
        raise ValueError("Invalid platform device capabilities")
    return value


def public_result(value, manifest):
    """Treat probe assertions as untrusted; export only declared numeric metrics."""
    if not isinstance(value, dict) or value.get("available") is not True:
        reason = value.get("reason") if isinstance(value, dict) else None
        if reason not in {
            "experiment_build_failed",
            "experiment_build_timeout",
            "experiment_execution_or_contract_failed",
        }:
            reason = "experiment_unavailable"
        return dict(available=False, reason=reason, verdict="NO_VERDICT", diagnostic_only=True)
    rows = value.get("metrics")
    if not isinstance(rows, list) or len(rows) != len(manifest["metrics"]):
        raise ValueError("Incomplete experiment results")
    import math

    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("name") not in manifest["metrics"] or row["name"] in seen:
            raise ValueError("Unexpected experiment metric")
        seen.add(row["name"])
        if row.get("unit") != manifest["metrics"][row["name"]]:
            raise ValueError("Unexpected metric unit")
        if (
            any(
                type(row.get(k)) not in (int, float) or not math.isfinite(row[k]) or row[k] < 0
                for k in ("median", "minimum", "maximum")
            )
            or not row["minimum"] <= row["median"] <= row["maximum"]
        ):
            raise ValueError("Invalid metric readings")
        result.append({k: row[k] for k in ("name", "unit", "median", "minimum", "maximum")})
    if value.get("verdict") not in {"PASS", "FAIL"}:
        raise ValueError("No probe assertion verdict")
    return dict(
        available=True,
        diagnostic_only=True,
        provenance="agent_authored_microprobe",
        verdict=value["verdict"],
        verdict_scope="probe assertions only; not official correctness",
        warmup=1,
        repeat=3,
        metrics=result,
    )


def measure_experiment(benchmark, bundle, manifest, *, timeout):
    manifest = validate_manifest(manifest)
    started = time.monotonic()
    from corsi.adapters.benchmark.cannbench.device_selection import leased_device_config

    workspace = benchmark.directory / "experiment-workspaces" / uuid.uuid4().hex
    with leased_device_config(benchmark, workspace.name, timeout=timeout) as (config, assignment):
        return _run_measure_experiment(benchmark, bundle, manifest, config, assignment, workspace, started, timeout)


def _run_measure_experiment(benchmark, bundle, manifest, config, assignment, workspace, started, timeout):
    tools, output = workspace / "tools", workspace / "reports"
    tools.mkdir(parents=True)
    output.mkdir()
    unpack(bundle, workspace / "project")
    (tools / "run_kernel_experiment.py").write_bytes(
        (Path(__file__).parent / "scripts" / "run_kernel_experiment.py").read_bytes()
    )
    (tools / "run_kernel_experiment.py").chmod(0o444)
    tools.chmod(0o555)
    source_id = tree_digest(workspace / "project")

    def remaining():
        left = timeout - (time.monotonic() - started)
        if left <= 0:
            raise TimeoutError("Experiment budget exhausted")
        return left

    values = dict(
        run_id=benchmark.run_id,
        nonce=uuid.uuid4().hex,
        project=str(workspace / "project"),
        reports=str(output),
        cann_bench=config["cwd"],
        device=config["device"],
        task="",
        task_dir="",
        operator="",
    )
    is_ssh = config["kind"] in ("ssh", "detached_ssh")
    tool_path = str(tools)
    if is_ssh:
        benchmark.upload_grading_workspace(config, workspace, values, remaining())
        tool_path = posixpath.join(posixpath.dirname(values["remote_project"]), "probe-tools")
        staged = _ssh_binary(
            config,
            "mkdir -p "
            + shlex.quote(tool_path)
            + " && chmod 755 "
            + shlex.quote(tool_path)
            + " && tar -xzf - -C "
            + shlex.quote(tool_path),
            timeout=remaining(),
            data=pack(tools),
        )
        if staged["timed_out"] or staged["code"] != 0:
            raise RuntimeError("Experiment staging unavailable")
    capability = device_capabilities(config, config["device"], remaining())
    build_timeout = resolve_build_timeout(os.environ.get("CANNBUILD_BUILD_TIMEOUT"))
    # The inner build timeout must fire before the outer experiment timeout, or
    # ``subprocess.TimeoutExpired`` never runs and no result.json is produced.
    # Reserve a margin for the probe itself, and never emit a non-positive value:
    # ``subprocess.run(timeout<=0)`` expires immediately.
    build_timeout = min(build_timeout, max(1, int(remaining()) - 5))
    argv = sandbox_argv(
        benchmark.config["profiling"]["experiment_image"],
        values["project"],
        tool_path,
        values["reports"],
        config["device"],
        "corsi-probe-" + values["nonce"],
        build_timeout=build_timeout,
        **capability,
    )
    command = " ".join(shlex.quote(v) for v in argv)
    # Keep the administrator's SDK bootstrap and evaluator lock. Replace only
    # the fixed application tail; never derive a shell command from probe files.
    template = _format(config["command"], values)
    match = re.search(r"\bbash\s+(?:[^\s]+/)?scripts/run_evaluation\.sh\b", template)
    if match is None:
        raise ValueError("Experiment runtime requires the official scoring entry")
    prefix = template[: match.start()]
    # The isolated user needs write permission only in this nonce's source/output.
    prepare = "chown -R 10001:10001 " + shlex.quote(values["project"]) + " " + shlex.quote(values["reports"])
    # A shell trap removes the named container on success, timeout, or interruption.
    name = argv[argv.index("--name") + 1]
    cleanup = "docker rm -f " + shlex.quote(name) + " >/dev/null 2>&1 || true"
    script = "trap " + shlex.quote(cleanup) + " EXIT; " + prepare + " && " + prefix + command
    script = "timeout --kill-after=5s " + str(max(1, int(remaining()))) + "s bash -lc " + shlex.quote(script)
    result = (
        dispatch_remote(benchmark, workspace, config, values, script, timeout=remaining())
        if is_ssh
        else run(bash_command(script), timeout=remaining())
    )
    (workspace / "execution.json").write_text(json.dumps(result))
    if result["timed_out"] or result["code"] != 0:
        return dict(
            available=False,
            reason="experiment_sandbox_unavailable_or_timeout",
            verdict="NO_VERDICT",
            diagnostic_only=True,
            source_sha256=source_id,
        )
    if is_ssh:
        target = shlex.quote(posixpath.join(values["reports"], "result.json"))
        fetched = _ssh_binary(
            config, "test ! -L " + target + " && test -f " + target + " && head -c 16385 " + target, timeout=remaining()
        )
        if fetched["timed_out"] or fetched["code"] != 0 or len(fetched["stdout"]) > 16384:
            raise ValueError("Experiment result missing or oversized")
        value = json.loads(fetched["stdout"])
    else:
        path = output / "result.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
            raise ValueError("Experiment result oversized")
        value = json.loads(path.read_text())
    value = public_result(value, manifest)
    value.update(
        source_sha256=source_id,
        project_sha256=digest(bundle),
        elapsed_seconds=round(time.monotonic() - started, 3),
        measurement_device=config["device"],
        device_assignment=assignment,
    )
    return value


def submit_source(benchmark, request, *, cache, call, context, remaining):
    """Validate and archive a private source submission before verifier dispatch."""
    import tempfile

    from corsi.contracts.models import validate_relative_path

    limit = min(context.max_bytes, 4 * 1024 * 1024)
    supplied_files = request["files"]
    if not isinstance(supplied_files, dict):
        raise ValueError("Experiment source files must be an object")
    files = {}
    for name, content in supplied_files.items():
        validate_relative_path(name)
        if not isinstance(content, str):
            raise ValueError("Experiment files must contain text")
        files[name] = content.encode("utf-8")
    if sum(map(len, files.values())) > limit:
        raise ValueError("Experiment source exceeds size limit")
    if any(Path(p).suffix.lower() in {".so", ".o", ".a", ".whl", ".run", ".pyc", ".bin"} for p in files):
        raise ValueError("Source-only probe projects required")
    if any(not files.get(p) for p in ("build.sh", "run.py", "experiment.json")):
        raise ValueError("Incomplete probe project")
    manifest = validate_manifest(json.loads(files.get("experiment.json")))
    with tempfile.TemporaryDirectory(dir=benchmark.directory) as temporary:
        frozen = Path(temporary)
        for name, data in files.items():
            target = frozen / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        bundle = pack(frozen)
        source_id = tree_digest(frozen)
    key = "experiment:" + source_id
    remaining()
    if key not in cache:
        # Source is retained as a private artifact for reproducibility, not injected into history.
        context.record(
            f"profiling-experiment-source-{call}",
            dict(
                experiment=request["experiment"],
                source_sha256=source_id,
                files={p: b.decode("utf-8") for p, b in files.items()},
            ),
        )
        cache[key] = benchmark.measure_experiment(bundle, manifest, timeout=remaining())
    return cache[key]
