# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RSI Lab binding for the managed CANNBench source optimization runtime."""

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

RUNNER = "cannbench-product"
IMAGE = "corsi-cannbench-runtime:local"
PROFILE = "examples/cannbench/docker/.env.rsi-lab"
SECRET = "CORSI_CANNBENCH_PASSWORD"
OPERATOR = "level1/exp"
OPERATORS = {
    "select": "greedy_best",
    "rollout": "full_or_random_sampler",
    "diagnose": "artifact_agent_diagnoser",
    "optimize": "artifact_agent",
    "filter": "task_function_filter",
    "gate": "task_function_gate",
}
PARALLEL_OPERATORS = {**OPERATORS, "select": "batch_function_selector", "diagnose": "artifact_joint_agent_diagnoser"}


def parallel_method():
    return dict(
        id="tree_exploration",
        label="多父本并行优化",
        description="按质量、子代收益、探索与停滞四项加权选择父本，一个Agent联合诊断，再由多个Agent独立实现；公开正确性通过后批量测评并更新演化树。",
        optimization_objects=["artifact"],
        operators=PARALLEL_OPERATORS,
        orchestrator_config={"parents_per_round": 4},
        fixed_operator_stages=[],
    )


_MOUNTS = {
    "CANNBENCH_ROOT": ("/opt/private-bench/tasks", True),
    "CANN_RESOURCES_ROOT": ("/opt/cann-resources", True),
    "MODEL_CONFIG_DIR": ("/run/corsi-private/model-config", True),
    "SSH_KNOWN_HOSTS": ("/root/.ssh/known_hosts", False),
    "INITIAL_PROJECT": ("/inputs/initial.tar.gz", False),
    "GRADING_CONFIG": ("/inputs/grading.yaml", False),
}


def _read_env(path):
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*)", line.strip())
        if match:
            key, value = match.groups()
            values[key] = value[1:-1] if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0] else value
    return values


def _resource(runtime, value):
    if not value:
        return None
    path = Path(value).expanduser()
    try:
        resolved = (runtime / path).resolve()
        if any(char in str(resolved) for char in (",", "\n", "\r")):
            return None
        return resolved
    except (ValueError, OSError):
        return None


def profile(runtime):
    data = _read_env(runtime / PROFILE)
    password = os.environ.get(SECRET) or _read_env(runtime / "examples/cannbench/docker/credentials.env").get(SECRET)
    paths, missing = {}, []
    for key, (_, directory) in _MOUNTS.items():
        value = data.get(key)
        if key == "GRADING_CONFIG" and not value:
            value = "examples/cannbench/grading.ssh.yaml"
        path = _resource(runtime, value)
        if path and key == "CANNBENCH_ROOT":
            path /= "tasks"
        valid = path and (path.is_dir() if directory else path.is_file())
        if valid and key == "MODEL_CONFIG_DIR":
            valid = (path / "config.yaml").is_file()
        if valid and key == "CANNBENCH_ROOT":
            valid = (path / OPERATOR).is_dir()
        if valid:
            paths[key] = path
        else:
            missing.append(key)
    example = runtime / "examples/cannbench"
    task_files = (
        "optimize_operator.py",
        "src/optimize_operator.py",
        "src/checks.py",
        "src/gate.py",
        "config/operator_options.json",
        "config/operators.yaml",
        "knowledge/build_bundle.py",
        "knowledge/knowledge_query.py",
        "task/task.json",
        "task/KNOWLEDGE.md",
        "task/DIAGNOSIS.md",
        "task/IMPLEMENT.md",
    )
    if any(not (example / name).is_file() for name in task_files) or not (example / "knowledge").is_dir():
        missing.append("cannbench_product")
    if not password:
        missing.append(SECRET)
    return paths, missing, password


def catalog(core, runtime, key, manifest, check_image=True):
    _, missing, _ = profile(runtime)
    image_query = ["image", "inspect", IMAGE, "--format", "{{.Id}}"]
    if check_image and not core.docker_text(image_query, timeout=4):
        missing.append(IMAGE)
    label = manifest["title"]
    operator_choices = {stage: list(choices) for stage, choices in operator_options(runtime).items()}
    return dict(
        path=key,
        name=label,
        benchmark=key.removeprefix("artifact:"),
        scenario_label=label,
        optimization_objects=["artifact"],
        description=manifest["description"]
        + (
            " 可手动选择阶段算子；通用诊断提出方向与验证计划，"
            "实现提交受管探针，通过编译及公开用例正确性验证后交付，平台独立复核。"
        ),
        runner=RUNNER,
        operator=OPERATOR,
        runtime_image=IMAGE,
        editable_scope=[dict(path="project/**", component="artifact")],
        editable_files=[],
        max_attempts=1,
        token_limit=None,
        scoring="score",
        method_availability={"artifact_single": {"available": True}, "tree_exploration": {"available": True}},
        method_operators={"tree_exploration": PARALLEL_OPERATORS},
        operators=OPERATORS,
        operator_choices=operator_choices,
        missing=missing,
    )


def operator_options(runtime):
    return json.loads((runtime / "examples/cannbench/config/operator_options.json").read_text(encoding="utf-8"))


def configuration(core, runtime, payload):
    rounds = payload.get("max_attempts", 1)
    if type(rounds) is not int or rounds < 0:
        raise core.LabError("CANNBENCH_CONFIG", "最大尝试次数须为非负整数")
    if payload.get("token_limit") is not None or payload.get("editable_paths") is not None:
        raise core.LabError("CANNBENCH_CONFIG", "此模板使用预设双 Agent、源码范围及时间限制")
    method = payload.get("method")
    if method not in (None, "", "artifact_single", "tree_exploration"):
        raise core.LabError("METHOD_INCOMPATIBLE", "Unsupported artifact method")
    parallel = method == "tree_exploration"
    base_operators = PARALLEL_OPERATORS if parallel else OPERATORS
    defaults = dict(base_operators) if parallel else {}
    if method and not parallel:
        bindings = core.artifact_method(runtime, method)["orchestrator"]["operators"]
        defaults = {stage: binding["use"] for stage, binding in bindings.items() if stage not in ("filter", "gate")}
    choices = payload.get("operators") or {}
    if not isinstance(choices, dict):
        raise core.LabError("CANNBENCH_CONFIG", "阶段算子须为映射")
    choices = {**defaults, **{stage: name for stage, name in choices.items() if name not in ("", "inherit")}}
    available = operator_options(runtime)
    selected = {}
    for stage, name in choices.items():
        if stage not in available or not isinstance(name, str):
            raise core.LabError("CANNBENCH_CONFIG", "无效的阶段算子")
        if name in ("", "inherit", base_operators[stage]):
            continue
        if name not in available[stage]:
            raise core.LabError("CANNBENCH_CONFIG", f"不支持的阶段算子：{stage}/{name}")
        selected[stage] = name
    workers = {}
    for key in ("exploration_workers", "evaluation_workers"):
        count = payload.get(key, 4)
        if type(count) is not int or count < 1:
            raise core.LabError("CANNBENCH_CONFIG", "探索与测评并行数必须为正整数")
        workers[key] = count
    effective = {**base_operators, **selected}
    multi_parent = effective.get("select") in ("agent_tree_selector", "batch_function_selector")
    joint = effective.get("diagnose") == "artifact_joint_agent_diagnoser"
    if not parallel and (multi_parent or joint):
        raise core.LabError("CANNBENCH_CONFIG", "多父本选择与联合诊断须选择多父本并行优化方法")
    if parallel and not (multi_parent and joint):
        raise core.LabError("CANNBENCH_CONFIG", "并行流程须使用多父本选择和联合诊断")
    value = {
        "operator": OPERATOR,
        "method": method or "artifact_single",
        "max_attempts": rounds,
        "optimization_flow": "tree_exploration" if parallel else "default",
        **workers,
        "memory_mb": 8192,
        "scope": {"editable": ["project/**"], "readonly": ["context/**"]},
        "operators": effective,
    }
    if selected:
        value["operators"] = effective
        value["method"] = method or "custom"
    return value


def _identity(run_root):
    return "rsi-cannbench-" + hashlib.sha256(str(run_root.resolve()).encode()).hexdigest()[:20]


def _input_fingerprint(runtime, paths, settings, image):
    facts = [str(runtime), image, settings]
    for key, path in paths.items():
        if key == "MODEL_CONFIG_DIR":
            path = path / "config.yaml"
        fact = [key, path.as_posix()]
        if path.is_file():
            with path.open("rb") as stream:
                fact.append(hashlib.file_digest(stream, "sha256").hexdigest())
        else:
            fact.append(path.stat().st_mtime_ns)
        facts.append(fact)
    return hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()


def _base(core, runtime, run_root, *, readonly=False):
    volume = _identity(run_root) + "-runs"
    mode = ",readonly" if readonly else ""
    helper = Path(__file__).with_name("rsi_lab_cannbench_runtime.py")
    argv = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--entrypoint",
        "/opt/rsi-agents/bin/python",
        "--mount",
        core.docker_mount(runtime / "corsi", "/opt/corsi/corsi", readonly=True),
        "--mount",
        core.docker_mount(
            runtime / "examples/cannbench/docker/launch.py", "/usr/local/libexec/corsi-launch.py", readonly=True
        ),
        "--mount",
        core.docker_mount(
            runtime / "examples/cannbench/optimize_operator.py",
            "/opt/corsi/examples/cannbench/optimize_operator.py",
            readonly=True,
        ),
        "--mount",
        core.docker_mount(
            runtime / "examples/cannbench/task", "/opt/corsi/examples/cannbench/task", readonly=True
        ),
        "--mount",
        core.docker_mount(
            runtime / "examples/cannbench/knowledge",
            "/opt/corsi/examples/cannbench/knowledge",
            readonly=True,
        ),
        "--mount",
        core.docker_mount(runtime / "examples/cannbench/src", "/opt/corsi/examples/cannbench/src", readonly=True),
        "--mount",
        core.docker_mount(runtime / "examples/cannbench/config", "/opt/corsi/examples/cannbench/config", readonly=True),
        "--mount",
        core.docker_mount(helper.parent, "/rsi-lab", readonly=True),
        "--mount",
        core.docker_mount(run_root / "cannbench-public", "/rsi-public"),
        "--mount",
        f"type=volume,source={volume},target=/work{mode}",
    ]
    if not helper.with_name("_corsi_view_records.py").is_file():
        argv += [
            "--mount",
            core.docker_mount(Path(core.records.__file__), "/rsi-lab-view-records.py", readonly=True),
        ]
    selections = run_root / "input" / "operators.json"
    if selections.is_file():
        argv += ["--mount", core.docker_mount(selections, "/inputs/operators.json", readonly=True)]
    settings = run_root / "input" / "runtime-settings.json"
    if settings.is_file():
        argv += ["--mount", core.docker_mount(settings, "/inputs/runtime-settings.json", readonly=True)]
    return argv, volume


def start(core, root, runtime, run_root, name, experiment, descriptor, manifest, payload):
    dry_run = bool(payload.get("dry_run", True))
    paths, missing, password = profile(runtime)
    image = (core.docker_text(["image", "inspect", IMAGE, "--format", "{{.Id}}"], timeout=4) or "").strip()
    if not image:
        missing.append(IMAGE)
    settings = descriptor["overrides"]
    request = run_root / "input" / "artifact.json"
    previous = core.read_managed_json(request)
    resume = isinstance(previous, dict)
    container = _identity(run_root)
    flow_label = "串行诊断与实现"
    if settings.get("optimization_flow") == "tree_exploration":
        explore = settings.get("exploration_workers", 4)
        evaluate = settings.get("evaluation_workers", 4)
        flow_label = f"{explore}路探索 / {evaluate}路测评 · 联合诊断"
    description = (
        f"CANNBench {settings.get('operator', OPERATOR)} · {flow_label} · {settings['max_attempts']} 轮\n"
        "评分：官方精度与性能，使用同一公开算子套件。"
    )
    if settings.get("operators"):
        description += "\n阶段算子：" + "、".join(
            f"{stage}={choice}" for stage, choice in settings["operators"].items()
        )
        if settings["operators"].get("optimize") == "artifact_agent":
            description += "\n通用 Agent 读取任务文件并提交受管探针；实现须通过编译及最终源码公开用例正确性验证后交付。"
    if missing:
        description += "\n缺少运行依赖：" + "、".join(missing)
    if dry_run:
        return dict(
            success=True,
            dry_run=True,
            run_name=name,
            experiment=experiment,
            ready=not missing,
            commands=[dict(step="run", display=description)],
            missing=missing,
        )
    if missing:
        raise core.LabError("CANNBENCH_ENV", "缺少运行依赖：" + "、".join(missing))
    if core.docker_text(["info", "--format", "{{.ServerVersion}}"], timeout=8) is None:
        raise core.LabError("CANNBENCH_DOCKER", "无法确认 Docker 运行状态")
    fingerprint = _input_fingerprint(runtime, paths, settings, image)
    with core.control_job_update():
        jobs = core.read_jobs(root)
        job = jobs["jobs"].get(name) or {}
        if resume and (previous.get("experiment") != experiment or previous.get("fingerprint") != fingerprint):
            raise core.LabError("RUN_EXISTS", "运行身份或依赖已变化，请使用新的运行名")
        if job and not resume:
            raise core.LabError("RUN_EXISTS", "已有同名运行，请使用新的运行名")
        state = core.execution_state(root, name, job)
        active = state["status"] in ("running", "stopping")
        if resume and active:
            return dict(success=True, dry_run=False, job=job, commands=[])
        if resume and state["status"] == "unknown" and job.get("status") in ("running", "stopping"):
            raise core.LabError("RUN_BUSY", "无法确认原容器已退出")
        projection = read_projection(core, run_root)
        if projection.get("result") or job.get("status") == "completed":
            return dict(success=True, dry_run=False, job=job, commands=[])
        if resume:
            if not projection.get("resumable"):
                raise core.LabError("CANNBENCH_RESUME", "原运行尚未写入可恢复的归档，请使用新的运行名")
            if not can_resume(core, projection, job, state["status"]):
                raise core.LabError("CANNBENCH_RESUME", "验证机仍可能在清理，请等待原评测超时窗口结束")
        if not resume and run_root.exists():
            raise core.LabError("RUN_EXISTS", "已有同名目录，请使用新的运行名")
        if not resume and settings.get("operators"):
            core.write_managed_json(run_root / "input" / "operators.json", settings["operators"])
        if not resume:
            fields = ("operator", "optimization_flow", "exploration_workers", "evaluation_workers")
            runtime_settings = {key: settings[key] for key in fields if key in settings}
            core.write_managed_json(run_root / "input" / "runtime-settings.json", runtime_settings)
        argv, volume = _base(core, runtime, run_root)
        argv += [
            "--memory",
            "8g",
            "--memory-swap",
            "8g",
            "--cpus",
            "2",
            "--pids-limit",
            "512",
            "--name",
            container,
            "--hostname",
            container,
            "--env",
            SECRET,
            "--env",
            "CORSI_EXPERIENCE_ENABLED=1",
        ]
        for cap in ("CHOWN", "DAC_OVERRIDE", "SETUID", "SETGID", "KILL"):
            argv += ["--cap-add", cap]
        for key, path in paths.items():
            argv += ["--mount", core.docker_mount(path, _MOUNTS[key][0], readonly=True)]
        argv += [
            image,
            "/rsi-lab/rsi_lab_cannbench_runtime.py",
            "run",
            "resume" if resume else "run",
            str(settings["max_attempts"]),
        ]
        grading = core.load_mapping(paths["GRADING_CONFIG"])[0]
        try:
            grace = int(grading["eval"]["timeout"]) + 45
            if grace < 45:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise core.LabError("CANNBENCH_CONFIG", "本机评测配置缺少有效超时") from exc
        (run_root / "cannbench-public").mkdir(parents=True, exist_ok=True)
        if not resume:
            core.write_managed_json(
                request,
                dict(
                    descriptor,
                    runner=RUNNER,
                    experiment=experiment,
                    fingerprint=fingerprint,
                    scenario_label=manifest["title"],
                    image=image,
                    recovery_grace=grace,
                ),
            )
        job = dict(
            run_name=name,
            run_root=str(run_root),
            experiment=experiment,
            kind="artifact",
            runner=RUNNER,
            status="running",
            current_step="run",
            started_at=core.now_iso(),
            steps=["run"],
            image=IMAGE,
            containers={"run": container},
            volume=volume,
            recovery_grace=grace,
            logs={"run": str(run_root / "logs" / "lab-run.log")},
        )
        jobs["jobs"][name] = job
        core.save_jobs(root, jobs)
        command = dict(
            step="run", argv=argv, display=description, container=container, log=job["logs"]["run"], managed=True
        )
        core.launch_pipeline(root, name, [command], {**os.environ, SECRET: password})
    return dict(success=True, dry_run=False, job=job, commands=[dict(step="run", display=description)])


def read_projection(core, run_root):
    value = core.read_managed_json(run_root / "cannbench-public" / "state.json")
    return value if isinstance(value, dict) else {}


def can_resume(core, projection, job, status=None):
    job = job or {}
    status = status or job.get("status")
    if not projection.get("resumable") or status not in ("failed", "stopped", "interrupted"):
        return False
    if projection.get("child_exited"):
        return True
    stopped = core.iso_to_ts(job.get("finished_at") or job.get("stop_requested_at"))
    if not stopped and job.get("run_root"):
        try:
            stopped = (Path(job["run_root"]) / "cannbench-public" / "state.json").stat().st_mtime
        except OSError:
            return False
    return bool(stopped and time.time() >= stopped + job.get("recovery_grace", 1800))


def _read_only_command(core, runtime, run_root, descriptor):
    image = descriptor.get("image")
    if not isinstance(image, str) or not re.fullmatch("sha256:[a-f0-9]{64}", image):
        raise core.LabError("ARTIFACT_EXPORT", "缺少已冻结的运行镜像")
    argv, volume = _base(core, runtime, run_root, readonly=True)
    if not core.docker_text(["volume", "inspect", "--format", "{{.Name}}", volume], timeout=10):
        raise core.LabError("ARTIFACT_EXPORT", "找不到该运行的归档卷")
    return [*argv, "--network", "none", image, "/rsi-lab/rsi_lab_cannbench_runtime.py"]


def restore_projection(core, root, run_root):
    descriptor = core.read_managed_json(run_root / "input" / "artifact.json") or {}
    target = run_root / "cannbench-public"
    target.mkdir(exist_ok=True)
    runtime, _, _ = core.artifact_template(root, descriptor["template"])
    argv = _read_only_command(core, runtime, run_root, descriptor)
    subprocess.run([*argv, "project"], capture_output=True, timeout=45, check=True)
    return read_projection(core, run_root)


def export(core, runtime, run_root, name, descriptor):
    selected = (read_projection(core, run_root).get("result") or {}).get("selected_version")
    if not isinstance(selected, str) or not re.fullmatch("[a-f0-9]{64}", selected):
        raise core.LabError("ARTIFACT_NOT_READY", "运行还没有选中版本可导出")
    filename = f"{name}-{selected[:12]}.zip"
    argv = _read_only_command(core, runtime, run_root, descriptor)
    result = subprocess.run([*argv, "export", selected, filename], capture_output=True, timeout=180, check=False)
    output = run_root / "cannbench-public" / "exports" / filename
    if result.returncode or not output.is_file():
        raise core.LabError("ARTIFACT_EXPORT", "CANNBench 选中源码导出失败")
    return dict(success=True, path=str(output), selected_version=selected)
