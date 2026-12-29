# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plan with a standalone runtime or WorkSwarm, then start the reviewed plan."""

from __future__ import annotations

import inspect
import json
import re
import shutil
import threading
import uuid
from contextvars import copy_context

_ID = re.compile(r"[0-9a-f]{32}")
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}(?:-source)?")
_ACTIVE = set()
_LOCK = threading.RLock()
_STREAM_CV = threading.Condition(_LOCK)
_LIVE_STREAMS = {}
_PUBLIC_FORM_FIELDS = (
    "base",
    "name",
    "optimization_object",
    "method",
    "max_attempts",
    "editable_paths",
    "operators",
    "connection_revision",
    "harness_revision",
)
_PLAN_FIELDS = {
    "base",
    "max_attempts",
    "num_epochs",
    "method",
    "token_limit",
    "counts",
    "full_dataset",
    "operators",
    "editable_paths",
}


def _directory(core, root, job_id):
    if not _ID.fullmatch(job_id):
        raise ValueError("无效的实验助手任务 ID")
    directory = core.lab_state_dir(root) / "experiment-assistant" / job_id
    if directory.is_symlink():
        raise ValueError("无效的实验助手任务目录")
    return directory


def _record(core, directory):
    state = core.read_managed_json(directory / "status.json")
    if not isinstance(state, dict):
        raise ValueError("找不到这条实验助手任务")
    return state


def _save(core, directory, state):
    core.write_managed_json(directory / "status.json", state)


def _update_live_stream(job_id, revision, session_state):
    if not isinstance(session_state, dict):
        return
    stream = session_state.get("stream") if isinstance(session_state.get("stream"), dict) else {}
    steps = session_state.get("steps") if isinstance(session_state.get("steps"), list) else stream.get("steps", [])
    events = session_state.get("events") if isinstance(session_state.get("events"), list) else []
    with _LOCK:
        prev = _LIVE_STREAMS.get(job_id)
        seq = int(prev.get("seq", 0)) + 1 if isinstance(prev, dict) else 1
        _LIVE_STREAMS[job_id] = {
            "revision": revision,
            "seq": seq,
            "events": list(events),
            "steps": list(steps),
            "stream": {
                "seq": int(stream.get("seq", seq)),
                "text": str(stream.get("text", "")),
                "reasoning": str(stream.get("reasoning", "")),
                "reply": str(stream.get("reply", "")),
                "steps": list(steps),
            },
        }
        _STREAM_CV.notify_all()


def _public(core, directory, state):
    visible = ("id", "status", "message", "reply", "summary", "preview", "run_name", "planner_runtime", "planner_model")
    result = {key: state[key] for key in visible if key in state}
    for key in ("planner_profile", "roles", "steps"):
        if key in state:
            result[key] = state[key]
    native = (
        core.read_managed_json(directory / "agent-session.json")
        or core.read_managed_json(directory / "native-session.json")
        or {}
    )
    result["native"] = {key: native[key] for key in ("project_id", "session_id", "title") if key in native}
    result["revision"] = state.get("revision", 1)
    live = _LIVE_STREAMS.get(state.get("id", ""))
    live_match = isinstance(live, dict) and live.get("revision") == result["revision"]
    if native.get("provider") == "standalone":
        result.setdefault("planner_runtime", native.get("planner_runtime", "codex"))
        if state["status"] != "started" and native.get("revision", 1) == result["revision"]:
            result["events"] = native.get("events", [])
            if isinstance(native.get("steps"), list):
                result["steps"] = native["steps"]
            if isinstance(native.get("stream"), dict):
                result["stream"] = native["stream"]
    if live_match and int(live.get("seq", 0)) > 0:
        if live.get("events"):
            result["events"] = list(live["events"])
        if isinstance(live.get("steps"), list):
            result["steps"] = list(live["steps"])
        if isinstance(live.get("stream"), dict):
            result["stream"] = dict(live["stream"])
    if isinstance(state.get("stream"), dict) and "stream" not in result:
        result["stream"] = state["stream"]
    if state.get("planner_runtime") and state["status"] == "review":
        form = state["form"]
        result["form"] = {key: value for key, value in form.items() if key in _PUBLIC_FORM_FIELDS}
    if state.get("history"):
        result["history"] = state["history"]
    result["can_revise"] = bool(
        state["status"] in ("review", "clarify", "failed")
        and (state.get("local_preview") or (native.get("project_id") and native.get("session_id")))
    )
    if state["status"] == "planning":
        progress = result["events"][-1] if result.get("events") else native.get("progress")
        if isinstance(progress, str) and not progress.startswith("桌面任务已"):
            result["message"] = progress
    return {"success": True, **result}


def stream_state(core, root, job_id, *, launcher=None, gateway_port=0):
    payload = status(core, root, job_id, launcher=launcher, gateway_port=gateway_port)
    with _LOCK:
        live = _LIVE_STREAMS.get(job_id)
        if isinstance(live, dict) and live.get("revision") == payload.get("revision"):
            seq = int(live.get("seq", 0))
        else:
            seq = int(((payload.get("stream") or {}).get("seq")) or 0)
    return payload, seq


def wait_stream(core, root, job_id, last_seq, timeout=15.0):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        live = _LIVE_STREAMS.get(job_id)
        current_seq = (
            int(live.get("seq", 0))
            if isinstance(live, dict) and live.get("revision") == state.get("revision", 1)
            else 0
        )
        if state.get("status") != "planning" or current_seq != last_seq:
            return stream_state(core, root, job_id)
        _STREAM_CV.wait(timeout=timeout)
        return stream_state(core, root, job_id)


def status(core, root, job_id, *, launcher=None, gateway_port=0):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        if state["status"] == "planning" and directory not in _ACTIVE:
            if launcher is not None:
                # Reattach the durable standalone task; submission is idempotent.
                return _start_planning(core, launcher, root, directory, state, gateway_port)
            state.update(status="failed", message="规划任务已中断，请重新生成方案。")
            _save(core, directory, state)
        return _public(core, directory, state)


def _catalog(core, root, *, shortcut_path=""):
    artifacts, _ = core.list_artifact_templates(root)
    rows = core.list_experiments(root) + artifacts
    keys = (
        "path",
        "benchmark",
        "name",
        "scenario_label",
        "backend",
        "dataset_source",
        "operators",
        "worker_backend",
        "runtime_image",
        "optimization_objects",
        "counts",
        "max_attempts",
        "token_limit",
        "scoring",
        "frozen_only",
        "prompt_method",
        "harness_method",
        "method",
        "editable_files",
    )
    selected = {}
    aliases = core.operator_aliases(root)
    registry = core.models.registry.get()
    if registry:
        targets = {item["id"] for item in registry.view()["items"] if item["connected"] and "target" in item["ready"]}
    for row in rows:
        if row.get("error") or not row.get("benchmark"):
            continue
        harness = row.get("backend") and "artifact" not in row.get("optimization_objects", ())
        if registry and harness and row["backend"] not in targets:
            continue
        if row.get("backend") or "artifact" in row.get("optimization_objects", ()):
            selected[row["path"]] = {key: row[key] for key in keys if key in row}
            if shortcut_path == row["path"]:
                if row.get("quick_error"):
                    raise ValueError(row["quick_error"])
                if row.get("quick_num_epochs"):
                    selected[row["path"]]["quick_num_epochs"] = row["quick_num_epochs"]
            if row.get("operators"):
                selected[row["path"]]["operators"] = {
                    stage: aliases.get((stage, value), value) for stage, value in row["operators"].items()
                }
    return selected


def validate_plan(plan, catalog, method_ids, job_id):
    if not isinstance(plan, dict) or plan.keys() - _PLAN_FIELDS:
        raise ValueError("Agent 返回的实验方案含有未知字段，请重新描述需求。")
    if not isinstance(plan.get("base"), str) or plan["base"] not in catalog:
        raise ValueError("方案没有选中已注册的任务模板。")
    attempts = plan.get("max_attempts")
    if type(attempts) is not int or attempts < 0:
        raise ValueError("方案需要明确指定运行轮数。")
    row = catalog[plan["base"]]
    artifact = "artifact" in row.get("optimization_objects", ())
    method = plan.get("method", "")
    method_error = "所选模板不支持这个实验方法。"
    if not isinstance(method, str):
        raise ValueError(method_error)
    if method:
        method_field = "harness_method" if method == "ahe" else "prompt_method"
        supported = method == row.get("method") or row.get(method_field)
        if method not in method_ids or artifact or not supported:
            raise ValueError(method_error)
    if row.get("frozen_only") and attempts:
        raise ValueError("这个模板只支持冻结评估，请选择可演进的模板。")
    form = {
        "base": row["path"],
        "name": f"assistant-{job_id[:16]}",
        "optimization_object": "artifact" if artifact else "harness",
        "max_attempts": attempts,
        "training_mode": "attempts",
    }
    if method:
        form["method"] = method
    if "num_epochs" in plan:
        epochs = plan["num_epochs"]
        is_gepa = attempts and not artifact and (method or row.get("method")) == "gepa"
        if type(epochs) is not int or epochs < 1 or not is_gepa:
            raise ValueError("仅 GEPA 优化方案可指定正整数训练周期。")
        form["num_epochs"] = epochs
    if "token_limit" in plan:
        limit = plan["token_limit"]
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Token 预算须为非负整数。")
        form["token_limit"] = limit
    if "full_dataset" in plan and not isinstance(plan["full_dataset"], bool):
        raise ValueError("数据规模选项无效。")
    if plan.get("full_dataset"):
        if artifact or "counts" in plan:
            raise ValueError("全量数据模式与当前方案的划分冲突。")
        form["counts_mode"] = "full"
    if "counts" in plan:
        counts = plan["counts"]
        splits = ("train", "val", "test") if "val" in (row.get("counts") or {}) else ("train", "gate", "sealed")
        count_error = "样本数须包含模板的三个划分，并且均为正整数。"
        if artifact or not isinstance(counts, dict) or counts.keys() != set(splits):
            raise ValueError(count_error)
        if any(type(value) is not int or value < 1 for value in counts.values()):
            raise ValueError(count_error)
        form.update(counts=counts, counts_mode="sample")
    for key, expected in (("operators", dict), ("editable_paths", list)):
        if key in plan:
            choice = plan[key]
            if not isinstance(choice, expected) or any(
                not isinstance(item, str) for item in (choice.values() if key == "operators" else choice)
            ):
                raise ValueError("可编辑范围或阶段算子格式错误。")
            if key == "operators" and (not method or method == row.get("method")):
                defaults = row.get("operators") or {}
                choice = {stage: value for stage, value in choice.items() if value != defaults.get(stage)}
            form[key] = choice
    return form, row


def _preview(core, root, form):
    return core.create_experiment(root, dict(form, action="preview-yaml"))["content"]


def _runtime(core, root, row, form):
    settings = core.read_settings(root)
    if form["optimization_object"] == "harness":
        saved = core.models.read(root)
        key = form.get("role_profiles", {}).get("target", "")
        profile = core.models.selected(saved, "target", key, row.get("backend"))
        return row.get("runtime_image") or settings.get("image"), profile["model"] if profile else settings.get("model")
    _, _, manifest = core.artifact_template(root, row["path"])
    if core.models.artifact_worker(manifest):
        key = form.get("role_profiles", {}).get("worker", "")
        profile = core.models.selected(core.models.read(root), "worker", key)
        if profile:
            settings["model"] = profile["model"]
    return manifest.get("runtime_image") or core.ARTIFACT_IMAGE, settings.get("model")


def _short_identifier(value):
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value):
        return value
    return None


def _is_frozen_evaluation(config, attempts, row):
    if type(attempts) is int and attempts == 0:
        return True
    flow = config.get("orchestrator")
    if isinstance(flow, dict) and flow.get("use") == "evaluation":
        return True
    return bool(isinstance(row, dict) and row.get("frozen_only"))


def _preview_bindings(core, config, attempts, row=None):
    """Show explicit execution bindings only; the planning session is not a Worker."""
    if not isinstance(config, dict):
        return {}
    bindings = core.records.run_bindings(config, frozen=_is_frozen_evaluation(config, attempts, row))
    labels = core.display_bindings(bindings)
    return {key: value for key, value in labels.items() if key in ("target", "worker", "scope")}


def _summarize(core, preview, form, row, image, model):
    config = core.parse_experiment_yaml(preview)
    loop = config.get("loop") or {}
    budget = loop.get("budget") or {}
    attempts = loop.get("max_attempts", form["max_attempts"])
    summary = {
        "dataset": row.get("scenario_label") or row["benchmark"],
        "template": form["base"],
        "optimization_object": form["optimization_object"],
        "backend": _short_identifier(row.get("backend")),
        "method": form.get("method") or row.get("method"),
        "max_attempts": attempts,
        "counts": (
            (
                ((config.get("evaluation") or {}).get("benchmark") or config.get("benchmark") or {}).get("config") or {}
            ).get("counts")
        ),
        "token_limit": budget.get("token_limit"),
        "cost_limit": budget.get("cost_limit"),
        "model": model,
        "image": image,
        **_preview_bindings(core, config, attempts, row),
    }
    summary.update(core.round_plan(summary, config))
    if form.get("num_epochs"):
        summary["num_epochs"] = form["num_epochs"]
    return summary


def _targets(row, catalog, attempts):
    """Never exchange datasets or silently choose between competing variants."""
    result = {row["backend"]: row["path"]}
    matches = {}
    for item in catalog.values():
        backend = item.get("backend")
        if not _short_identifier(backend) or backend in result:
            continue
        if attempts and item.get("frozen_only"):
            continue
        if all(item.get(k) == row.get(k) for k in ("benchmark", "scoring", "dataset_source", "method")):
            matches.setdefault(backend, []).append(item["path"])
    result.update({key: paths[0] for key, paths in matches.items() if len(paths) == 1})
    return result


def _role(models, saved, overrides, name, backend, choices, external=False):
    override = overrides.get(name, {})
    key = override.get("profile", "")
    if external and key:
        raise ValueError("当前执行后端自行管理模型")
    registry = models.registry.get()
    if registry and backend in models.LABELS:
        registry.require(name, backend)
        ready = {item["id"] for item in registry.view()["items"] if item["connected"] and name in item["ready"]}
        choices = [choice for choice in choices if choice in ready]
    connection = None if external else models.selected(saved, name, key, backend)
    source = "本次实验" if key else "角色默认" if saved["roles"].get(name, {}).get("profile") else "共享默认"
    if registry and source == "共享默认" and registry.profile(backend):
        source = "Harness 默认"
    if not connection:
        source = "外部 CLI" if external else "模板环境"
    if connection:
        source += " · " + connection["name"]
    return dict(
        backend=backend,
        profile=key,
        external=external,
        source=source,
        model=connection["model"] if connection else "",
        connection=connection["name"] if connection else "",
        backends=[dict(id=k, label=models.LABELS.get(k, k)) for k in choices],
        editable=len(choices) > 1 or bool(connection),
        reason="" if len(choices) > 1 else "后端由当前模板与方法固定",
    )


def _configure_worker(form, row, overrides, saved):
    if not form["max_attempts"] or row.get("frozen_only"):
        return False
    optimize = (form.get("operators") or {}).get("optimize") or (row.get("operators") or {}).get("optimize")
    switch = overrides.get("worker", {}).get("backend")
    default = saved["roles"].get("worker", {}).get("backend")
    if not form.get("method") and optimize == "agentic_mutator":
        if switch and switch not in ("codex", "workswarm"):
            raise ValueError("当前 Optimize 仅支持 CLI 后端")
        if (switch or default) in ("codex", "workswarm"):
            form["agent_backend"] = switch or default
        return True
    if switch and switch == row.get("worker_backend"):
        return False
    if switch or (row.get("worker_backend") and default in ("liteagent", "jiuwenswarm", "dsh", "pi", "claude")):
        form["worker_backend"] = switch or default
    return False


def _worker_role(core, saved, overrides, config, cli):
    if cli:
        operators = config.get("operators") or (config.get("orchestrator") or {}).get("operators", {})
        binding = operators.get("optimize", {}).get("config", {})
        worker = _short_identifier((binding.get("agent") or {}).get("backend")) or "inherit"
        return _role(core.models, saved, overrides, "worker", worker, ("codex", "workswarm"), True)
    worker = _short_identifier(core.models.worker_backend(config))
    if worker:
        choices = dict.fromkeys((worker, *core.models.BACKENDS["target"][1:]))
        return _role(core.models, saved, overrides, "worker", worker, choices)
    return None


def _review(core, root, state, plan, *, catalog=None):
    if catalog is None:
        catalog = _catalog(core, root)
    if state.get("template_path") and state["revision"] == 1 and isinstance(plan, dict):
        if plan.get("base") != state["template_path"]:
            raise ValueError("规划助手选择的模板与所选卡片不一致，请重新选择模板。")
        # A card requests the template's bindings, including fixed stages and their config.
        plan = dict(plan)
        plan.pop("operators", None)
    methods = {item["id"] for item in core.list_method_templates(root)}
    form, row = validate_plan(plan, catalog, methods, state["id"])
    # Keep the reviewed epoch limit when a follow-up only changes other fields.
    prior = state.get("form") or {}
    if state.get("planner_runtime") and prior.get("num_epochs") and "num_epochs" not in form:
        same_budget = form["base"] == prior["base"] and form["max_attempts"] == prior["max_attempts"]
        if same_budget and form.get("method", row.get("method")) == "gepa":
            plan = dict(plan, num_epochs=prior["num_epochs"])
            form["num_epochs"] = plan["num_epochs"]
    saved = core.models.read(root)
    registry = core.models.registry.get()
    overrides = state.get("overrides", {})
    harness = form["optimization_object"] == "harness" and _short_identifier(row.get("backend"))
    roles = {}
    if harness:
        targets = _targets(row, catalog, form["max_attempts"])
        change = overrides.get("target", {}).get("backend")
        target = change or saved["roles"].get("target", {}).get("backend")
        if change and change not in targets:
            raise ValueError("当前任务没有唯一匹配的 Target 模板")
        if target in targets:
            form, row = validate_plan(dict(plan, base=targets[target]), catalog, methods, state["id"])
        roles["target"] = _role(core.models, saved, overrides, "target", row["backend"], targets)
        form["role_profiles"] = {name: item["profile"] for name, item in overrides.items()}
        cli = _configure_worker(form, row, overrides, saved)
    elif form["optimization_object"] == "artifact":
        form["role_profiles"] = {"worker": overrides.get("worker", {}).get("profile", "")}
    if state["revision"] > 1:
        form["name"] += f"-v{state['revision']}"
    form["connection_revision"] = saved["revision"]
    if registry:
        form["harness_revision"] = registry.revision()
    preview = _preview(core, root, form)
    image, model = _runtime(core, root, row, form)
    summary = _summarize(core, preview, form, row, image, model)
    config = core.parse_experiment_yaml(preview)
    if form["optimization_object"] == "artifact" and summary.get("worker"):
        _, _, manifest = core.artifact_template(root, row["path"])
        if core.models.artifact_worker(manifest):
            worker = summary["worker"]
            roles["worker"] = _role(core.models, saved, overrides, "worker", worker, [worker])
    if harness and not _is_frozen_evaluation(config, form["max_attempts"], row):
        worker = _worker_role(core, saved, overrides, config, cli)
        if cli:
            form["role_profiles"]["worker"] = (
                roles["target"]["profile"]
                or saved["roles"].get("target", {}).get("profile")
                or (registry and registry.profile(row["backend"]))
                or saved["default_id"]
            )
        if worker:
            roles["worker"] = worker
            summary["worker"] = worker["backend"]
        if saved["revision"]:
            target_cfg = config.get("target") or {}
            broker = (target_cfg.get("runtime") or {}).get("container_image") or (config.get("worker") or {}).get(
                "container_image"
            )
            core.models.run_environment(root, form, config, bool(broker))
    state.pop("experiment", None)
    state.update(
        status="review",
        message="方案已生成，请核对后确认运行。",
        plan=plan,
        form=form,
        preview=preview,
        summary=summary,
        roles=roles,
    )


def _record_action(state, message):
    # A local action supersedes the last model response without starting a new planning turn.
    for key in ("reply", "steps", "stream"):
        state.pop(key, None)
    if state.get("history"):
        state["history"].append({"role": "assistant", "text": message})


def change_role(core, root, job_id, params):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        revision = params.get("revision")
        if state["status"] != "review" or type(revision) is not int or state["revision"] != revision:
            raise ValueError("方案状态已变化，请先刷新后再修改")
        name = params.get("role")
        if name not in ("target", "worker"):
            raise ValueError("无效的实验角色")
        role = state.get("roles", {}).get(name)
        if not role or not role["editable"]:
            raise ValueError("当前方案不支持切换此角色")
        backend = params.get("backend", "")
        if backend and backend not in {item["id"] for item in role["backends"]}:
            raise ValueError("当前方案不支持该后端")
        state.setdefault("overrides", {})[name] = dict(backend=backend, profile=params.get("profile", ""))
        state["revision"] += 1
        _review(core, root, state, state["plan"])
        state["message"] = f"已更新 {name.title()}，请核对第 {state['revision']} 版方案。"
        _record_action(state, state["message"])
        _save(core, directory, state)
        return _public(core, directory, state)


def _accepts_on_update(launch_native):
    try:
        sig = inspect.signature(launch_native)
    except (TypeError, ValueError):
        return False
    return "on_update" in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def _run(core, launch_native, root, directory, gateway_port):
    state = _record(core, directory)
    workspace = directory / "workspace"
    job_id = state["id"]
    revision = state.get("revision", 1)
    try:
        options = {"action": "revise"} if revision > 1 else {}
        if state.get("planner_runtime"):
            options.update(runtime=state["planner_runtime"], model=state["planner_model"], revision=revision)
        if _accepts_on_update(launch_native):

            def on_update(session_state):
                _update_live_stream(job_id, revision, session_state)

            options["on_update"] = on_update
        code = launch_native(directory, gateway_port, **options)
        session_receipt = core.read_managed_json(directory / "agent-session.json") or {}
        if code:
            detail = str(session_receipt.get("progress") or "").strip()
            if session_receipt.get("provider") == "standalone" and detail:
                raise ValueError(detail)
            raise ValueError("Agent 未完成规划，请查看对应任务日志。")
        if state.get("planner_runtime") and session_receipt.get("revision") != revision:
            session_receipt = {}
        if (
            state.get("planner_runtime")
            and session_receipt.get("provider") == "standalone"
            and session_receipt.get("result_kind") == "answer"
        ):
            stream = session_receipt.get("stream")
            plan = {"answer": stream.get("reply") if isinstance(stream, dict) else None}
        else:
            # External ACP clients and older planners deliver their result via the versioned file.
            plan_path = workspace / ("plan.json" if revision == 1 else f"plan-v{revision}.json")
            if not plan_path.is_file() or plan_path.is_symlink() or plan_path.stat().st_size > 32768:
                raise ValueError("Agent 没有生成可用的实验方案。")
            plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
        with _LOCK:
            live = _LIVE_STREAMS.get(job_id)
            live_snapshot = dict(live) if isinstance(live, dict) and live.get("revision") == revision else {}
        session_stream = session_receipt.get("stream") if isinstance(session_receipt.get("stream"), dict) else {}
        live_stream = live_snapshot.get("stream") if isinstance(live_snapshot.get("stream"), dict) else {}
        effective_stream = session_stream or live_stream
        reply = str(effective_stream.get("reply") or "").strip()
        steps = (
            session_receipt.get("steps")
            if isinstance(session_receipt.get("steps"), list) and session_receipt.get("steps")
            else (live_snapshot.get("steps") if isinstance(live_snapshot.get("steps"), list) else [])
        )
        reasoning = str(effective_stream.get("reasoning") or "").strip()
        if steps:
            state["steps"] = list(steps)
        if any((reasoning, reply, steps, effective_stream.get("text"))):
            state["stream"] = {
                "seq": int(effective_stream.get("seq", 0)),
                "text": str(effective_stream.get("text", "")),
                "reasoning": reasoning,
                "reply": reply,
                "steps": list(steps),
            }
        question = plan.get("question") if isinstance(plan, dict) and plan.keys() == {"question"} else None
        answer = None
        if state.get("planner_runtime") and isinstance(plan, dict) and plan.keys() == {"answer"}:
            answer = plan.get("answer")
        previous = state.pop("prior_review", None)
        if isinstance(answer, str) and answer.strip():
            if previous:
                state.update(previous)
            state.update(
                status="review" if previous else "clarify", message=answer.strip()[:16000], reply=answer.strip()[:16000]
            )
        elif isinstance(question, str) and question.strip():
            state.update(status="clarify", message=question.strip()[:500])
            if reply:
                state["reply"] = reply[:16000]
        else:
            _review(core, root, state, plan)
            if reply:
                state["reply"] = reply[:16000]
    except Exception as error:
        state.pop("prior_review", None)
        state.update(status="failed", message=str(error) or "无法生成实验方案。")
    finally:
        if state.get("planner_runtime") and state.get("history"):
            state["history"].append({"role": "assistant", "text": state.get("reply") or state["message"]})
        with _LOCK:
            _save(core, directory, state)
            _ACTIVE.discard(directory)
            _LIVE_STREAMS.pop(job_id, None)
            _STREAM_CV.notify_all()


def _start_planning(core, launch_native, root, directory, state, gateway_port):
    with _LOCK:
        state.pop("reply", None)
        state.pop("steps", None)
        state.pop("stream", None)
        _LIVE_STREAMS[state["id"]] = {
            "revision": state.get("revision", 1),
            "seq": 0,
            "events": [],
            "steps": [],
            "stream": {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []},
        }
        _save(core, directory, state)
        _ACTIVE.add(directory)
        threading.Thread(
            target=copy_context().run,
            args=(_run, core, launch_native, root, directory, gateway_port),
            name=f"rsi-plan-{state['id'][:8]}",
            daemon=True,
        ).start()
        _STREAM_CV.notify_all()
        return _public(core, directory, state)


def _native_request(turns, revision, previous):
    context = {"revision": revision, "previous_plan": previous, "conversation": turns}
    return "上一版方案与最近几轮对话（按时间顺序）：" + json.dumps(context, ensure_ascii=False)


def plan_experiment(
    core,
    launch_native,
    root,
    prompt,
    gateway_port,
    job_id="",
    revision=None,
    *,
    planner_runtime="",
    planner_model="",
    planner_profile="",
    template_path="",
):
    if not 1 <= len(prompt) <= 6000:
        raise ValueError("请输入实验需求，最多 6000 字符。")
    if planner_runtime not in core.models.BACKENDS["planner"]:
        raise ValueError("不支持的规划后端")
    if not isinstance(planner_model, str) or not re.fullmatch(r"[\w.:/@+-]{0,160}", planner_model):
        raise ValueError("无效的规划模型名称")
    if planner_model and planner_runtime not in ("liteagent", "jiuwenswarm"):
        raise ValueError("该后端不支持覆盖规划模型")
    if job_id:
        directory = _directory(core, root, job_id)
        with _LOCK:
            existing = _record(core, directory)
            view = _public(core, directory, existing)
            saved = view.get("planner_runtime"), existing.get("planner_model")
            if core.models.registry.get() and saved[0]:
                core.models.registry.get().require("planner", saved[0])
            if planner_profile and planner_profile != existing.get("planner_profile"):
                raise ValueError("更换规划连接需要新建对话")
            if existing.get("planner_runtime") in ("liteagent", "jiuwenswarm"):
                current = core.models.planner_binding(root, saved[0], existing.get("planner_profile", ""))
                if current.get("planner_version") != existing.get("planner_version"):
                    raise ValueError("规划连接已更改，请新建对话")
            if (planner_runtime or saved[0], planner_model or saved[1]) != saved:
                raise ValueError("更换规划后端或模型需要新建对话")
            if not view["can_revise"]:
                raise ValueError("当前任务无法继续修改方案。")
            if type(revision) is not int or revision != view["revision"]:
                raise ValueError("方案已有更新，请重新打开窗口查看。")
            next_revision = revision + 1
            prior_form = existing.get("form") or {}
            previous = {key: value for key, value in prior_form.items() if key in _PLAN_FIELDS}
            if prior_form.get("counts_mode") == "full":
                previous["full_dataset"] = True
            request = (
                "这是同一个 RSI Lab "
                "实验任务的后续意见。保留未要求修改的设置，继续遵循原任务的字段和运行约束。"
                f"在项目工作目录写入新的 plan-v{next_revision}.json，然后结束会话。"
                "使用原有方案格式；需要澄清时在该文件里只写 question。"
                "\n上一版有效方案："
                + json.dumps(previous, ensure_ascii=False)
                + "\n用户修改意见："
                + json.dumps(prompt, ensure_ascii=False)
            )
            if existing.get("planner_runtime") in ("liteagent", "jiuwenswarm"):
                turns = existing["turns"][-10:]
                if existing["status"] == "clarify":
                    turns.append({"assistant": existing["message"]})
                turns.append({"user": prompt})
                existing["turns"] = turns
                request = _native_request(turns, next_revision, previous)
            (directory / "request.txt").write_text(request, encoding="utf-8")
            if existing.get("planner_runtime"):
                existing.setdefault("history", []).append({"role": "user", "text": prompt})
                if existing["status"] == "review":
                    existing["prior_review"] = {
                        key: existing[key] for key in ("preview", "summary", "roles") if key in existing
                    }
            existing.pop("experiment", None)
            existing.pop("preview", None)
            existing.pop("summary", None)
            existing.pop("roles", None)
            existing.update(revision=next_revision, status="planning", message="Agent 正在修改实验方案。")
            return _start_planning(core, launch_native, root, directory, existing, gateway_port)
    binding = core.models.planner_binding(root, planner_runtime, planner_profile)
    catalog = _catalog(core, root, shortcut_path=template_path if planner_runtime else "")
    if not catalog:
        raise ValueError("当前平台没有可用于规划的任务模板。")
    if not isinstance(template_path, str) or (template_path and template_path not in catalog):
        raise ValueError("所选模板不可用，请刷新模板列表。")
    skills = core.platform_skills(root)
    native = planner_runtime in ("liteagent", "jiuwenswarm")
    for name in ("corsi-experiment", "corsi-adapter"):
        source = skills / name / "SKILL.md"
        if not source.is_file() or (native and source.resolve() != source):
            raise ValueError(f"仓库缺少 {name} skill")
    job_id = uuid.uuid4().hex
    directory = _directory(core, root, job_id)
    workspace = directory / "workspace"
    workspace.mkdir(parents=True)
    for name in ("corsi-experiment", "corsi-adapter"):
        shutil.copytree(skills / name, workspace / ".agents" / "skills" / name, symlinks=native)
    methods = [item["id"] for item in core.list_method_templates(root)]
    # Shortcut defaults apply to the initial local preview only, never to the planner's template list.
    epochs = catalog[template_path].pop("quick_num_epochs", None) if template_path else None
    core.write_managed_json(workspace / "catalog.json", {"templates": list(catalog.values()), "methods": methods})
    request = (
        "这是 RSI Lab 的实验规划任务。先读 .agents/skills/corsi-experiment/SKILL.md 及其引用，"
        "再读 catalog.json。只根据用户需求和清单选择实验，不运行实验或访问模型凭据。"
        "只能在项目工作目录写一个 plan.json，然后结束会话。"
        "输出一个 JSON 对象，必须含 base（清单中的 path）和 max_attempts（明确的轮数整数）；"
        "可选 method（已注册方法）、token_limit（整数，明确不限时为 null）、"
        "counts（沿用所选模板的划分名，仅在用户指定样本数时提供）、full_dataset（布尔值），"
        "以及明确要求的 operators 或 editable_paths。未指定预算或样本数时保留模板默认值。"
        "Harness 的底座从任务模板确定；Artifact 的数据划分和方法由 Recipe 决定。"
        "如果数据集、优化目标或轮数无法从请求和模板唯一确定，"
        '只写 {"question":"一条简短的澄清问题"}。不写命令、路径覆盖或代码。'
        "\n\n用户需求：\n" + json.dumps(prompt, ensure_ascii=False)
    )
    state = {
        "id": job_id,
        "slug": "experiment",
        "kind": "experiment-assistant",
        "revision": 1,
        "status": "planning",
        "message": "Agent 正在整理实验方案。",
    }
    if template_path:
        state["template_path"] = template_path
    if planner_runtime:
        state.update(
            planner_runtime=planner_runtime,
            planner_model=planner_model or binding.get("planner_default", ""),
            **binding,
        )
        state["history"] = [{"role": "user", "text": prompt}]
    if native:
        state["turns"] = [{"user": prompt}]
        request = _native_request(state["turns"], 1, {})
    (directory / "request.txt").write_text(request, encoding="utf-8")
    if template_path and planner_runtime:
        # A standalone card already identifies the exact template. No ACP call or
        # session is needed until the first natural-language revision.
        row = catalog[template_path]
        plan = {"base": template_path, "max_attempts": row.get("max_attempts")}
        if epochs:
            plan["num_epochs"] = epochs
        _review(core, root, state, plan, catalog=catalog)
        state["local_preview"] = True
        summary = state.get("summary") or {}
        dataset = summary.get("dataset")
        num_epochs = summary.get("num_epochs")
        round_limit = summary.get("round_limit")
        if dataset and num_epochs and round_limit:
            state["message"] = (
                f"已生成 {dataset} 方案，训练 {num_epochs} 个周期，"
                f"最多优化 {round_limit} 轮。请核对预算，尚未启动实验。"
            )
        state["history"].append({"role": "assistant", "text": state["message"]})
        _save(core, directory, state)
        return _public(core, directory, state)
    return _start_planning(core, launch_native, root, directory, state, gateway_port)


def _mark_started(core, directory, state, run_name):
    state.update(status="started", run_name=run_name, message="实验已启动。")
    _record_action(state, f"实验 {run_name} 已启动。")
    _save(core, directory, state)
    return _public(core, directory, state)


def start_experiment(core, root, job_id, confirm, revision=None):
    if confirm is not True:
        raise ValueError("请确认运行这份已核对的实验方案。")
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        current_revision = state.get("revision", 1)
        approved_revision = 1 if revision is None else revision
        if type(approved_revision) is not int or approved_revision != current_revision:
            raise ValueError("方案已有更新，请核对最新方案后再运行。")
        if state["status"] == "started":
            return _public(core, directory, state)
        if state["status"] != "review":
            raise ValueError("实验方案还未准备好。")
        form = state["form"]
        run_name = form["name"]
        if run_name in core.read_jobs(root)["jobs"] and state.get("experiment"):
            return _mark_started(core, directory, state, run_name)
        if form.get("connection_revision", "") != core.models.read(root)["revision"]:
            raise ValueError("模型设置已变更，请重新核对方案后再运行")
        registry = core.models.registry.get()
        if registry and form.get("harness_revision", "") != registry.revision():
            raise ValueError("Harness 接入已变更，请重新生成方案后再运行")
        preview = _preview(core, root, form)
        row = _catalog(core, root).get(form["base"])
        if (
            preview != state["preview"]
            or not row
            or _runtime(core, root, row, form) != (state["summary"]["image"], state["summary"]["model"])
        ):
            raise ValueError("模板或运行配置已变化，请重新生成方案。")
        if not state.get("experiment"):
            state["experiment"] = core.create_experiment(root, form)["path"]
            _save(core, directory, state)
        core.start_run(
            root,
            {
                "run_name": run_name,
                "experiment": state["experiment"],
                "image": state["summary"]["image"],
                "connection_revision": form.get("connection_revision", ""),
                "role_profiles": form.get("role_profiles", {}),
                "dry_run": False,
                "confirm": True,
            },
        )
        return _mark_started(core, directory, state, run_name)
