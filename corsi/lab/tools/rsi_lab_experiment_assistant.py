# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plan with a standalone runtime or WorkSwarm, then start the reviewed plan."""

from __future__ import annotations

import inspect
import json
import re
import shutil
import threading
import uuid
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path

_ID = re.compile(r"[0-9a-f]{32}")
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}(?:-source)?")
_ACTIVE = set()
_CANCEL_EVENTS = {}
_LOCK = threading.RLock()
_STREAM_CV = threading.Condition(_LOCK)
_LIVE_STREAMS = {}
_PUBLIC_FORM_FIELDS = (
    "execution_mode",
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
    "execution_mode",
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
    if directory.is_symlink() or directory.resolve() != directory.parent.resolve() / directory.name:
        raise ValueError("无效的实验助手任务目录")
    return directory


def _record(core, directory):
    state = core.read_managed_json(directory / "status.json")
    owner = core.models.owner.get()
    if not isinstance(state, dict) or state.get("id") != directory.name or state.get("owner", "standalone") != owner:
        raise ValueError("找不到这条实验助手任务")
    return state


def _attached(core, root, state):
    name = state.get("run_name")
    if not name:
        return True
    job = core.read_jobs(root)["jobs"].get(name) or {}
    return state.get("experiment_uid") == job.get("experiment_uid")


def _service(core, directory):
    root = directory.parents[3]
    store = core.models.storage.AssistantStore(root, core.models.owner.get())

    def read_run(name):
        try:
            return core.describe_run(root, name, read_only=True)
        except core.LabError as error:
            raise ValueError(error.message) from error

    return core.models.assistant_service.AssistantSessionService(
        store, directory, read_job=lambda name: core.read_jobs(root)["jobs"].get(name), read_run=read_run
    )


def _save(core, directory, state, *, offer=None):
    core.write_managed_json(directory / "status.json", state)
    if state.get("history"):
        service = _service(core, directory)
        service.store.save_turn(state)
        if offer:
            service.propose(state, "run_" + offer)


def _recover_if_present(core, directory):
    if (directory / "status.json").is_file():
        def read_state():
            with _LOCK:
                return _record(core, directory)

        _service(core, directory).recover_dispatch(read_state)


def _default_planner_runtime(core, root):
    registry = core.models.registry.get()
    if not registry:
        return ""
    items = registry.view().get("items") or []
    ready = [item["id"] for item in items if item.get("connected") and "planner" in (item.get("ready") or ())]
    if "liteagent" in ready:
        return "liteagent"
    return ready[0] if ready else ""


def propose_control(core, root, params):
    action = params.get("action")
    if not params.get("id") and action in ("stop", "resume") and params.get("run_name"):
        name = params["run_name"]
        if not isinstance(name, str):
            raise ValueError("无效的实验名")
        prompt = "停止实验" if action == "stop" else "恢复实验"
        with core.control_dispatch(), _LOCK:
            core.require_experiment(root, name, params.get("experiment_uid"))
            directory, state = _discussion_state(core, root, name, prompt)
            state.update(status="started", control_only=True, message="请核对操作并确认，实验尚未变更。")
            _record_action(state, state["message"])
            service = _service(core, directory)
            proposal = service.prepare_proposal(state, "run_" + action)
            _init_discussion(core, directory)
            _save(core, directory, state)
            service.store.propose(**proposal)
            return _public(core, directory, state)
    directory = _directory(core, root, str(params.get("id", "")))
    _recover_if_present(core, directory)
    with _LOCK:
        state = _record(core, directory)
        revision = params.get("revision")
        if type(revision) is not int or revision != state.get("revision"):
            raise ValueError("方案已有更新，请重新核对")
        if action not in ("start", "stop", "resume"):
            raise ValueError("无效的实验操作")
        _service(core, directory).propose(state, "run_" + action)
        return _public(core, directory, state)


def decide_proposal(core, root, proposal_id, params, *, approve):
    directory = _directory(core, root, str(params.get("id", "")))
    service = _service(core, directory)

    def read_state():
        with _LOCK:
            return _record(core, directory)

    def dispatch(state, card):
        name = card["experiment_id"]
        if card["action"] == "run_start":
            _start_reviewed(core, root, directory, state, card)
        else:
            if card["action"] == "run_stop":
                result = core.stop_run(root, name)
                message = "已提交停止请求，等待确认退出。"
            else:
                result = core.resume_run(root, dict(name=name, dry_run=False, confirm=True))
                message = "已提交恢复请求，等待框架检查。"
            if not result.get("success"):
                raise ValueError(result.get("error") or "操作未完成，请检查实验状态")
            with _LOCK:
                state["dispatched_proposal_id"] = card["proposal_id"]
                _record_action(state, message)
                _save(core, directory, state)
        return core.run_directory(root, name)

    already_executed = False
    with _LOCK:
        _record(core, directory)
        current = service.store.latest_proposal(directory.name)
        if not current or current["proposal_id"] != proposal_id:
            raise ValueError("操作已被替代，请重新核对")
        if approve and current["status"] == "executed":
            already_executed = True
    if already_executed:
        return status(core, root, directory.name)
    control = core.control_dispatch() if approve else nullcontext()
    with core.models.storage.dispatch_lock(directory), control:
        service.decide(
            proposal_id,
            approve=approve,
            ack=params.get("host_auth_ack"),
            read_state=read_state,
            dispatch=dispatch,
        )
    with _LOCK:
        return _public(core, directory, _record(core, directory))


def threads(core, root, *, projects=None):
    store = core.models.storage.AssistantStore(root, core.models.owner.get())
    project = {"project_id": store.project, "name": root.name or str(root), "workspace_root": str(root)}
    all_projects = projects is not None
    if projects is None:
        projects = [project]
    registered = {item["workspace_root"] for item in projects}
    if str(root) not in registered:
        projects = [*projects, project]
        registered.add(str(root))
    recent = [item for item in store.threads(all_projects=all_projects) if item["workspace_root"] in registered]
    jobs = {}
    for item in recent:
        name = item["bound_experiment_id"]
        if name:
            workspace = item["workspace_root"]
            if workspace not in jobs:
                jobs[workspace] = core.read_jobs(Path(workspace))["jobs"]
            current = jobs[workspace].get(name) or {}
            if current.get("experiment_uid") != item["experiment_uid"]:
                item.update(bound_experiment_id=None, latest_run_dir=None)
    return dict(success=True, projects=projects, threads=recent)


def events(core, root, job_id, after_seq):
    store = core.models.storage.AssistantStore(root, core.models.owner.get())
    return dict(success=True, events=store.events(job_id, after_seq))


def delete_thread(core, root, job_id):
    directory = _directory(core, root, job_id)
    if directory.exists():
        _recover_if_present(core, directory)
    with _LOCK:
        if directory in _ACTIVE:
            raise ValueError("请先等待或停止当前回复")
        if directory.exists():
            _record(core, directory)
        store = core.models.storage.AssistantStore(root, core.models.owner.get())
        store.delete(job_id)
        if directory.exists():
            shutil.rmtree(directory)
        _LIVE_STREAMS.pop(directory, None)
    return dict(success=True)


def _update_live_stream(directory, revision, session_state, store):
    if not isinstance(session_state, dict):
        return
    stream = session_state.get("stream") if isinstance(session_state.get("stream"), dict) else {}
    steps = session_state.get("steps") if isinstance(session_state.get("steps"), list) else stream.get("steps", [])
    session_events = session_state.get("events")
    with _LOCK:
        prev = _LIVE_STREAMS.get(directory)
        seq = int(prev.get("seq", 0)) + 1 if isinstance(prev, dict) else 1
        snapshot = {
            "revision": revision,
            "seq": seq,
            "events": list(session_events) if isinstance(session_events, list) else [],
            "steps": list(steps),
            "stream": {
                "seq": int(stream.get("seq", seq)),
                "text": str(stream.get("text", "")),
                "reasoning": str(stream.get("reasoning", "")),
                "reply": str(stream.get("reply", "")),
                "steps": list(steps),
            },
        }
        if store is not None and prev and prev["revision"] == revision:
            store.append_progress(directory.name, revision, prev["stream"], snapshot["stream"])
        _LIVE_STREAMS[directory] = snapshot
        _STREAM_CV.notify_all()


def _native_count(receipt):
    count = receipt.get("tool_calls") if isinstance(receipt, dict) else None
    return count if type(count) is int and count >= 0 else 0


def _native_steps(state, receipt):
    """Publish only this turn's call count. Native arguments and results stay in WorkSwarm."""
    if "native_tool_start" not in state:
        return []
    count = _native_count(receipt) - state["native_tool_start"]
    if count <= 0:
        return []
    progress = {"planning": "running", "failed": "error"}.get(state["status"], "done")
    return [dict(id="native-tools", kind="tool", label=f"WorkSwarm 调用工具 {count} 次", status=progress)]


def _public(core, directory, state):
    visible = ("id", "status", "message", "reply", "summary", "preview", "run_name", "planner_runtime", "planner_model")
    result = {key: state[key] for key in visible if key in state}
    if (state.get("form") or {}).get("origin") == "mcp":
        result["origin"] = "mcp"
        if state.get("status") == "started" and not state.get("planner_runtime"):
            result["control_only"] = True
    for key in ("planner_profile", "roles", "steps", "proposal", "experiment_uid", "control_only"):
        if key in state:
            result[key] = state[key]
    native = (
        core.read_managed_json(directory / "agent-session.json")
        or core.read_managed_json(directory / "native-session.json")
        or {}
    )
    result["native"] = {key: native[key] for key in ("project_id", "session_id", "title") if key in native}
    result["revision"] = state.get("revision", 1)
    if state.get("history") and state["status"] != "planning":
        card = _service(core, directory).current(state)
        if card:
            result["action_proposal"] = card
            if card["status"] == "pending":
                result["proposal"] = card["action"].removeprefix("run_")
            else:
                result.pop("proposal", None)
    live = _LIVE_STREAMS.get(directory)
    live_match = isinstance(live, dict) and live.get("revision") == result["revision"]
    if live_match and state["status"] == "planning" and "native_tool_start" in state:
        steps = _native_steps(state, native)
        if steps and steps != live["steps"]:
            _update_live_stream(directory, result["revision"], {"steps": steps}, _service(core, directory).store)
            live = _LIVE_STREAMS[directory]
    if native.get("provider") == "standalone":
        result.setdefault("planner_runtime", native.get("planner_runtime", "codex"))
        show_stream = not state.get("cancelled") and state["status"] != "started"
        if show_stream and native.get("revision", 1) == result["revision"]:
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
    if state["status"] == "review" and state.get("draft_sha256"):
        result.update(
            draft_sha256=state["draft_sha256"],
            changed_lines=state.get("changed_lines", []),
            can_undo=bool(state.get("undo_review")),
        )
    if state.get("planner_runtime") and state["status"] == "review":
        form = state["form"]
        result["form"] = {key: value for key, value in form.items() if key in _PUBLIC_FORM_FIELDS}
    if state.get("history"):
        result["history"] = state["history"]
    result["can_switch"] = bool(state.get("planner_runtime")) and state["status"] in (
        "review",
        "clarify",
        "failed",
        "started",
    )
    result["can_chat"] = result["can_switch"] or bool(state.get("run_name") and state["status"] == "started")
    result["can_revise"] = bool(
        state["status"] in ("review", "clarify", "failed")
        and (state.get("local_preview") or (native.get("project_id") and native.get("session_id")))
    )
    if state["status"] == "planning":
        result["can_cancel"] = directory in _CANCEL_EVENTS and not _CANCEL_EVENTS[directory].is_set()
        progress = result["events"][-1] if result.get("events") else native.get("progress")
        if directory in _CANCEL_EVENTS and not result["can_cancel"]:
            result["message"] = "正在停止生成…"
        elif isinstance(progress, str) and not progress.startswith("桌面任务已"):
            result["message"] = progress
    if not _attached(core, directory.parents[3], state):
        for key in ("run_name", "proposal", "action_proposal", "control_only", "reply", "stream", "steps"):
            result.pop(key, None)
        result.update(
            status="archived", can_chat=False, can_switch=False, can_revise=False,
            message="原实验已移除，仅可查看历史对话。",
        )
    return {"success": True, **result}


def stream_state(core, root, job_id, *, after_seq=None, launcher=None, gateway_port=0):
    """Read the job and its cursor together so a newer turn cannot leak into an older frame."""
    directory = _directory(core, root, job_id)
    with _LOCK:
        payload = status(core, root, job_id, launcher=launcher, gateway_port=gateway_port)
        live = _LIVE_STREAMS.get(directory)
        streaming = isinstance(live, dict) and live.get("revision") == payload.get("revision")
        if streaming:
            seq = int(live.get("seq", 0))
        else:
            seq = int(((payload.get("stream") or {}).get("seq")) or 0)
        result = incremental(core, root, payload, after_seq)
        if streaming and seq and "conversation_events" in result:
            # The client already has all text and tool steps through last_seq.
            result["stream"] = {"seq": live["stream"]["seq"], "incremental": True}
            result.pop("steps", None)
        return result, seq


def incremental(core, root, payload, cursor):
    """Old clients receive full snapshots. New clients retain settled history by sequence."""
    if cursor is None or payload.get("status") == "archived":
        return payload
    store = core.models.storage.AssistantStore(root, core.models.owner.get())
    try:
        updates = store.events(payload["id"], int(cursor))
    except core.models.storage.UnknownThread:
        # Existing project-only tasks may predate the shared database.
        return payload
    result = dict(payload, conversation_events=updates, last_seq=updates[-1]["seq"] if updates else int(cursor))
    result.pop("history", None)
    return result


def wait_stream(core, root, job_id, last_seq, timeout=15.0, *, after_seq=None):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        live = _LIVE_STREAMS.get(directory)
        current_seq = (
            int(live.get("seq", 0))
            if isinstance(live, dict) and live.get("revision") == state.get("revision", 1)
            else 0
        )
        if state.get("status") == "planning" and current_seq == last_seq:
            _STREAM_CV.wait(timeout=timeout)
        return stream_state(core, root, job_id, after_seq=after_seq)


def conversation_for_run(core, root, name):
    """Open the latest available thread, with a fallback for pre-index archives."""
    store = core.models.storage.AssistantStore(root, core.models.owner.get())
    for thread in store.threads(experiment=name):
        directory = _directory(core, root, thread["thread_id"])
        state = core.read_managed_json(directory / "status.json") or {}
        if (state.get("run_name") == name and state.get("owner", "standalone") == store.owner
                and _attached(core, root, state)):
            return status(core, root, directory.name)
    match = re.fullmatch(r"assistant-([0-9a-f]{16})(?:-v[0-9]+)?", name)
    job = core.read_jobs(root)["jobs"].get(name) or {}
    if job.get("reviewed_recipe"):
        config = job.get("experiment") or ""
        match = re.fullmatch(r"local_runs/\.rsi_lab/configs/mcp/([0-9a-f]{32})\.yaml", config)
    if not match:
        return None
    parent = core.lab_state_dir(root) / "experiment-assistant"
    for directory in parent.glob(match[1] + "*"):
        if directory.is_symlink() or not _ID.fullmatch(directory.name):
            continue
        state = core.read_managed_json(directory / "status.json") or {}
        if state.get("owner", "standalone") != core.models.owner.get():
            continue
        if state.get("id") != directory.name or state.get("run_name") != name:
            continue
        if not _attached(core, root, state):
            continue
        if job.get("reviewed_recipe") and state.get("experiment") != job.get("experiment"):
            continue
        if state.get("planner_runtime") or (state.get("form") or {}).get("origin") == "mcp":
            return status(core, root, directory.name)
    return None


def status(core, root, job_id, *, launcher=None, gateway_port=0):
    directory = _directory(core, root, job_id)
    _recover_if_present(core, directory)
    with _LOCK:
        if not (directory / "status.json").exists():
            store = core.models.storage.AssistantStore(root, core.models.owner.get())
            history = store.history(job_id)
            message = "原工作区的规划文件已清理，可查看历史或新建对话。"
            history.append({"role": "assistant", "text": message})
            return dict(
                success=True,
                id=job_id,
                status="archived",
                history=history,
                message=message,
                can_chat=False,
                can_revise=False,
            )
        state = _record(core, directory)
        if state["status"] == "review" and state.get("experiment") and state.get("history"):
            service = _service(core, directory)
            card = service.store.latest_proposal(job_id)
            if card and card["status"] == "executed" and card["action"] == "run_start":
                name = card["experiment_id"]
                job = core.read_jobs(root)["jobs"].get(name)
                if job and job.get("experiment") == state["experiment"]:
                    return _mark_started(core, directory, state, name)
        if state["status"] == "planning" and directory not in _ACTIVE:
            if launcher is not None:
                # Reattach the durable standalone task; submission is idempotent.
                return _start_planning(core, launcher, root, directory, state, gateway_port)
            if state.get("run_name"):
                state.update(status="started", message="助手回复已中断，请重试。")
                _record_action(state, state["message"])
            elif state.get("prior_review"):
                state.update(state.pop("prior_review"))
                state.update(status="review", message="修改已中断，已保留上一版方案。")
            else:
                state.update(status="failed", message="规划任务已中断，请重新生成方案。")
            _save(core, directory, state)
        return _public(core, directory, state)


def inspect_case(core, root, job_id, revision, template, execution_mode=None):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        if state.get("revision") != revision or state.get("status") != "planning":
            raise ValueError("会话轮次已过期")
    artifacts, _ = core.list_artifact_templates(root)
    for row in core.list_experiments(root) + artifacts:
        if row.get("path") == template and not row.get("error"):
            if execution_mode:
                if execution_mode not in [option["mode"] for option in row.get("execution_modes", [])]:
                    raise ValueError("当前模板不支持所选运行方式")
                row = dict(row, execution_mode=execution_mode, execution_modes=[])
            checked = core.case_preflight(root, [row], core.read_settings(root))[0]
            return checked.get("preflight") or {"unknown": True}
    raise ValueError("当前项目没有此模板")


def _uses_artifact_runner(row):
    # Werewolf optimizes Harness files through the game artifact runner.
    return row["path"].startswith("artifact:") or "artifact" in row.get("optimization_objects", ())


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
        "execution_mode",
        "execution_modes",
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
        artifact = _uses_artifact_runner(row)
        harness = row.get("backend") and not artifact
        if registry and harness and row["backend"] not in targets:
            continue
        if harness or artifact:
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


def validate_plan(plan, catalog, method_ids, experiment_key):
    if not isinstance(plan, dict) or plan.keys() - _PLAN_FIELDS:
        raise ValueError("Agent 返回的实验方案含有未知字段，请重新描述需求。")
    if not isinstance(plan.get("base"), str) or plan["base"] not in catalog:
        raise ValueError("方案没有选中已注册的任务模板。")
    attempts = plan.get("max_attempts")
    if type(attempts) is not int or attempts < 0:
        raise ValueError("方案需要明确指定运行轮数。")
    row = catalog[plan["base"]]
    artifact = _uses_artifact_runner(row)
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
    label = re.sub(r"[^a-z0-9]+", "-", str(row.get("benchmark") or "").lower()).strip("-") or "experiment"
    form = {
        "base": row["path"],
        "name": f"{label[:32]}-{experiment_key}",
        "optimization_object": "artifact" if artifact else "harness",
        "max_attempts": attempts,
        "training_mode": "attempts",
    }
    if "execution_mode" in plan:
        if not artifact or plan["execution_mode"] not in [item["mode"] for item in row.get("execution_modes", [])]:
            raise ValueError("当前模板不支持所选运行方式")
        form["execution_mode"] = plan["execution_mode"]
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
    _, _, manifest = core.artifact_template(root, row["path"], execution_mode=form.get("execution_mode"))
    if core.models.artifact_worker(manifest):
        key = form.get("role_profiles", {}).get("worker", "")
        profile = core.models.selected(core.models.read(root), "worker", key)
        if profile:
            settings["model"] = profile["model"]
    if manifest.get("execution_mode") == "os_light":
        return "宿主 CLI", settings.get("model")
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


def _summarize(core, root, preview, form, row, image, model):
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
        "execution": core.assistant_execution(root, form, image),
        **_preview_bindings(core, config, attempts, row),
    }
    sections = core.assistant_plan(root, form, preview)
    if sections:
        summary["sections"] = sections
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
        source = "外部 CLI" if external else "未选择模型连接"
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
        op_backends = core.models.assistant_service.operator_agent_backends(config)
        external = core.models.assistant_service.EXTERNAL_BACKENDS
        chosen = next((b for b in op_backends if b in external), op_backends[0] if op_backends else None)
        worker = _short_identifier(chosen) or "inherit"
        return _role(core.models, saved, overrides, "worker", worker, ("codex", "workswarm"), True)
    worker = _short_identifier(core.models.worker_backend(config))
    if worker:
        choices = dict.fromkeys((worker, *core.models.BACKENDS["target"][1:]))
        return _role(core.models, saved, overrides, "worker", worker, choices)
    return None


def _review(core, root, state, plan, *, catalog=None, methods=None):
    if catalog is None:
        catalog = _catalog(core, root)
    if state.get("template_path") and state["revision"] == 1 and isinstance(plan, dict):
        if plan.get("base") != state["template_path"]:
            raise ValueError("规划助手选择的模板与所选卡片不一致，请重新选择模板。")
        # A card requests the template's bindings, including fixed stages and their config.
        plan = dict(plan)
        plan.pop("operators", None)
    if methods is None:
        methods = {item["id"] for item in core.list_method_templates(root)}
    # Proposed names survive draft edits without encoding the conversation identity.
    key = state.setdefault("experiment_key", uuid.uuid4().hex[:12])
    form, row = validate_plan(plan, catalog, methods, key)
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
            form, row = validate_plan(dict(plan, base=targets[target]), catalog, methods, key)
        roles["target"] = _role(core.models, saved, overrides, "target", row["backend"], targets)
        form["role_profiles"] = {name: item["profile"] for name, item in overrides.items()}
        cli = _configure_worker(form, row, overrides, saved)
    elif form["optimization_object"] == "artifact":
        if row.get("execution_mode"):
            mode = prior.get("execution_mode") if prior.get("base") == row["path"] else None
            if state.get("template_path") == row["path"] and state["revision"] == 1 and state.get("execution_mode"):
                form["execution_mode"] = state["execution_mode"]
            form.setdefault("execution_mode", mode or row["execution_mode"])
            if len(row.get("execution_modes") or []) > 1:
                selected = dict(row, execution_mode=form["execution_mode"], execution_modes=[])
                check = core.case_preflight(root, [selected], core.read_settings(root))[0]["preflight"]
                if check.get("unknown") or check.get("issues"):
                    raise ValueError("；".join(check.get("issues") or ["无法确认所选运行方式的依赖"]))
        form["role_profiles"] = {"worker": overrides.get("worker", {}).get("profile", "")}
    if state["revision"] > 1:
        form["name"] += f"-v{state['revision']}"
    form["connection_revision"] = saved["revision"]
    if registry:
        form["harness_revision"] = registry.revision()
    preview = _preview(core, root, form)
    image, model = _runtime(core, root, row, form)
    summary = _summarize(core, root, preview, form, row, image, model)
    config = core.parse_experiment_yaml(preview)
    if form["optimization_object"] == "artifact" and summary.get("worker"):
        _, _, manifest = core.artifact_template(root, row["path"], execution_mode=form.get("execution_mode"))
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
    directory = _directory(core, root, state["id"])
    with _LOCK:
        event = _CANCEL_EVENTS.get(directory)
        if event and event.is_set():
            return
        prior = None
        if state.get("draft_sha256"):
            prior = _record(core, directory)
            prior.update(prior.get("prior_review", {}))
            _check_draft_unlocked(core, root, prior)
        _service(core, directory).publish_draft(state, preview, prior)
        _CANCEL_EVENTS.pop(directory, None)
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
    for key in ("reply", "steps", "stream", "proposal"):
        state.pop(key, None)
    if state.get("history"):
        state["history"].append({"role": "assistant", "text": message})


def switch_planner(core, root, params, driver):
    directory = _directory(core, root, str(params.get("id", "")))
    with _LOCK:
        state = _record(core, directory)
        if directory in _ACTIVE or not _public(core, directory, state)["can_switch"]:
            raise ValueError("请等当前回复结束后再切换助手")
        revision = params.get("revision")
        if type(revision) is not int or revision != state["revision"]:
            raise ValueError("对话已有更新，请先刷新")
        previous = state["planner_runtime"]
        runtime = params.get("planner_runtime")
        if not runtime or runtime not in core.models.BACKENDS["planner"]:
            raise ValueError("不支持的规划助手")
        core.models.registry.get().require("planner", runtime)
        binding = core.models.planner_binding(root, runtime, params.get("planner_profile", ""))
        model = params.get("planner_model", "") or binding.get("planner_default", "")
        if not isinstance(model, str) or not re.fullmatch(r"[\w.:/@+-]{0,160}", model):
            raise ValueError("无效的规划模型名称")
        if runtime not in ("liteagent", "jiuwenswarm") and model:
            raise ValueError("该后端自行管理模型")
        new_profile = binding.get("planner_profile", "")
        if (runtime, new_profile, model, binding.get("planner_version")) == (
            previous,
            state.get("planner_profile", ""),
            state.get("planner_model", ""),
            state.get("planner_version"),
        ):
            return _public(core, directory, state)
        brief = driver.handoff(_service(core, directory), state)
        labels = core.models.LABELS
        target = labels.get(runtime, runtime)
        if previous == runtime:
            message = f"已切换 {target} 的模型连接，下一轮将使用交接摘要。"
        else:
            message = f"已从 {labels.get(previous, previous)} 切换至 {target}，下一轮将使用交接摘要。"
        for key in ("planner_version", "planner_default", "reply", "stream", "steps", "proposal"):
            state.pop(key, None)
        state.update(binding)
        state["history"].append(dict(role="harness_switched", text=message, previous=previous, current=runtime))
        state.update(
            revision=revision + 1,
            planner_runtime=runtime,
            planner_profile=new_profile,
            planner_model=model,
            handoff=brief,
            history_start=len(state["history"]),
            message=message,
        )
        _save(core, directory, state)
        return _public(core, directory, state)


def _check_draft_unlocked(core, root, state):
    name = state["form"]["name"]
    if state.get("run_name") or name in core.read_jobs(root)["jobs"] or core.run_directory(root, name).exists():
        raise ValueError("已有运行，请新建对话调整配置")


def undo_draft(core, root, params):
    directory = _directory(core, root, str(params.get("id", "")))
    with _LOCK:
        state = _record(core, directory)
        if (
            state["status"] != "review"
            or type(params.get("revision")) is not int
            or params["revision"] != state["revision"]
        ):
            raise ValueError("方案已有更新，请刷新后重试")
        _check_draft_unlocked(core, root, state)
        if state.get("undo_review"):
            _check_draft_unlocked(core, root, state["undo_review"])
        _service(core, directory).undo(state, params.get("base_sha256"))
        state["message"] = "已撤回最近一次修改，恢复上一版草稿。请重新核对后确认。"
        _record_action(state, state["message"])
        _save(core, directory, state, offer="start")
        return _public(core, directory, state)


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
        _save(core, directory, state, offer="start")
        return _public(core, directory, state)


def _accepts_option(launch_native, name):
    try:
        sig = inspect.signature(launch_native)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return name == "on_update" and any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())


def bound_run(core, root, job_id, revision):
    """Resolve a read-only query without recovering or changing an interrupted turn."""
    with _LOCK:
        state = _record(core, _directory(core, root, job_id))
        if state.get("id") != job_id or state.get("revision") != revision or not state.get("run_name"):
            raise ValueError("当前会话没有关联实验或版本已更新")
        if not _attached(core, root, state):
            raise ValueError("原实验已移除，仅可查看历史对话")
        return state["run_name"]


def cancel_generation(core, root, job_id, revision):
    directory = _directory(core, root, job_id)
    with _LOCK:
        state = _record(core, directory)
        if type(revision) is not int or state["revision"] != revision:
            raise ValueError("对话已有更新，请刷新后重试。")
        if state["status"] == "planning":
            if directory not in _CANCEL_EVENTS:
                raise ValueError("当前会话不支持停止生成。")
            _CANCEL_EVENTS[directory].set()
        return _public(core, directory, state)


def _cancelled_turn(core, directory):
    state = _record(core, directory)
    prior = state.pop("prior_review", None)
    if prior:
        state.update(prior)
    restored = "started" if state.get("run_name") else ("review" if prior else "clarify")
    state.update(status=restored, message="已停止生成。", reply="已停止生成。", cancelled=True)
    return state


def _run(core, launch_native, root, directory, gateway_port):
    state = _record(core, directory)
    workspace = directory / "workspace"
    revision = state.get("revision", 1)
    offer = None
    try:
        options = {"action": "revise"} if revision > 1 else {}
        if state.get("planner_runtime"):
            options.update(runtime=state["planner_runtime"], model=state["planner_model"], revision=revision)
        if _accepts_option(launch_native, "on_update"):
            store = core.models.storage.AssistantStore(root, core.models.owner.get()) if state.get("history") else None

            def on_update(session_state):
                _update_live_stream(directory, revision, session_state, store)

            options["on_update"] = on_update
        event = _CANCEL_EVENTS.get(directory)
        if event:
            options["cancel_event"] = event
            if event.is_set():
                return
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
            session_receipt.get("provider") == "standalone"
            and session_receipt.get("revision") == revision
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
            live = _LIVE_STREAMS.get(directory)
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
        conversational = state.get("planner_runtime") or state.get("run_name")
        if conversational and isinstance(plan, dict) and set(plan) == {"answer"}:
            answer = plan.get("answer")
        previous = state.get("prior_review")
        proposal = session_receipt.get("proposal")
        if state.get("run_name"):
            response = answer or question
            if not isinstance(response, str) or not response.strip():
                raise ValueError("当前对话已关联实验，无法覆盖原方案。请新建对话规划其他实验。")
            state.update(status="started", message=response.strip()[:16000], reply=response.strip()[:16000])
            if proposal in ("stop", "resume"):
                offer = proposal
                state["proposal"] = proposal
        elif isinstance(answer, str) and answer.strip():
            if previous:
                state.update(previous)
                if proposal == "start":
                    offer = proposal
                    state["proposal"] = proposal
            state.update(
                status="review" if previous else "clarify", message=answer.strip()[:16000], reply=answer.strip()[:16000]
            )
        elif isinstance(question, str) and question.strip():
            if previous:
                state.update(previous)
            state.update(status="review" if previous else "clarify", message=question.strip()[:500])
            if reply or previous:
                state["reply"] = (reply or state["message"])[:16000]
        else:
            _review(core, root, state, plan)
            offer = "start"
            if reply:
                state["reply"] = reply[:16000]
        state.pop("handoff", None)
    except Exception as error:
        previous = state.get("prior_review")
        if previous:
            state.update(previous)
        status_after_error = "started" if state.get("run_name") else ("review" if previous else "failed")
        state.update(status=status_after_error, message=str(error) or "助手未完成回复。")
        if previous:
            state["message"] += " 已保留上一版方案。"
            state["reply"] = state["message"]
    finally:
        with _LOCK:
            state.pop("prior_review", None)
            event = _CANCEL_EVENTS.pop(directory, None)
            if event and event.is_set():
                state = _cancelled_turn(core, directory)
                offer = None
            if "native_tool_start" in state:
                steps = _native_steps(state, core.read_managed_json(directory / "native-session.json"))
                if steps:
                    state["steps"] = steps
                state.pop("native_tool_start")
            if state.get("history"):
                message = {"role": "assistant", "text": state.get("reply") or state["message"]}
                if state.get("steps"):
                    message["steps"] = state["steps"]
                state["history"].append(message)
            try:
                _save(core, directory, state)
                if offer:
                    try:
                        _service(core, directory).propose(state, "run_" + offer)
                    except ValueError as error:
                        state["message"] = f"未生成确认卡。{error}"
                        _record_action(state, state["message"])
                        _save(core, directory, state)
            finally:
                _ACTIVE.discard(directory)
                _LIVE_STREAMS.pop(directory, None)
                _STREAM_CV.notify_all()


def _start_planning(core, launch_native, root, directory, state, gateway_port):
    with _LOCK:
        if not state.get("planner_runtime") and state.get("history"):
            state["native_tool_start"] = _native_count(core.read_managed_json(directory / "native-session.json"))
        state.pop("cancelled", None)
        state.pop("proposal", None)
        state.pop("reply", None)
        state.pop("steps", None)
        state.pop("stream", None)
        _LIVE_STREAMS[directory] = {
            "revision": state.get("revision", 1),
            "seq": 0,
            "events": [],
            "steps": [],
            "stream": {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []},
        }
        _save(core, directory, state)
        _ACTIVE.add(directory)
        if _accepts_option(launch_native, "cancel_event"):
            _CANCEL_EVENTS[directory] = threading.Event()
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


def _discussion_request(core, root, name, prompt, revision):
    detail = core.describe_run(root, name, read_only=True)
    if detail["name"] != name:
        raise ValueError("实验已变化，请重新选择")
    filename = "plan.json" if revision == 1 else f"plan-v{revision}.json"
    facts = {key: detail.get(key) for key in ("name", "status", "phase", "resume_available")}
    return (
        f'只读分析已有实验，禁止修改方案或执行操作。将 {{"answer":"回答"}} 写入 {filename}。'
        + json.dumps({"experiment": facts, "user": prompt}, ensure_ascii=False)
    )


def _discussion_state(core, root, name, prompt):
    pattern = r"[a-zA-Z0-9][a-zA-Z0-9._-]*(?:/[a-zA-Z0-9][a-zA-Z0-9._-]*)?"
    if not isinstance(name, str) or not re.fullmatch(pattern, name):
        raise ValueError("无效的实验名")
    job = core.read_jobs(root)["jobs"].get(name) or {}
    job_id = uuid.uuid4().hex
    directory = _directory(core, root, job_id)
    state = dict(
        id=job_id, owner=core.models.owner.get(), revision=1, status="planning",
        kind="experiment-assistant", slug="experiment", run_name=name,
        experiment=job.get("experiment"), experiment_uid=job.get("experiment_uid"),
        history=[{"role": "user", "text": prompt}],
        message="Agent 正在分析实验记录。",
    )
    return directory, state


def _init_discussion(core, directory):
    workspace = directory / "workspace"
    workspace.mkdir(parents=True)
    core.write_managed_json(workspace / "catalog.json", {"templates": [], "methods": []})


def _discuss_run(core, root, name, prompt, launch_native, gateway_port, runtime, model, binding):
    """Start a separate conversation without copying another thread's plans, approvals or session."""
    directory, state = _discussion_state(core, root, name, prompt)
    request = _discussion_request(core, root, name, prompt, 1)
    _init_discussion(core, directory)
    if runtime:
        state.update(planner_runtime=runtime, planner_model=model or binding.get("planner_default", ""), **binding)
        state["turns"] = [{"user": prompt}]
        request = _native_request(state["turns"], 1, {})
    (directory / "request.txt").write_text(request, encoding="utf-8")
    return _start_planning(core, launch_native, root, directory, state, gateway_port)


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
    execution_mode=None,
    run_name="",
    experiment_uid=None,
):
    if run_name and (job_id or template_path):
        raise ValueError("只能在新对话中关联已有实验")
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
            unbound = existing.pop("control_only", False) or (
                not existing.get("planner_runtime") and bool(existing.get("run_name"))
            )
            if unbound:
                resolved_runtime = planner_runtime or _default_planner_runtime(core, root)
                if resolved_runtime:
                    if core.models.registry.get():
                        core.models.registry.get().require("planner", resolved_runtime)
                    binding = core.models.planner_binding(root, resolved_runtime, planner_profile)
                    existing.update(
                        planner_runtime=resolved_runtime,
                        planner_model=planner_model or binding.get("planner_default", ""),
                        **binding,
                    )
            existing.setdefault("kind", "experiment-assistant")
            (directory / "workspace").mkdir(parents=True, exist_ok=True)
            view = _public(core, directory, existing)
            saved = view.get("planner_runtime"), existing.get("planner_model")
            if core.models.registry.get() and saved[0]:
                core.models.registry.get().require("planner", saved[0])
            if planner_profile and planner_profile != existing.get("planner_profile"):
                raise ValueError("更换规划连接需要新建对话")
            if existing.get("planner_runtime") in ("liteagent", "jiuwenswarm"):
                current = core.models.planner_binding(root, saved[0], existing.get("planner_profile", ""))
                if not existing.get("planner_version") and current:
                    # A local preview or failed first turn may predate the first saved connection.
                    existing.update(current)
                    existing["planner_model"] = existing.get("planner_model") or current["planner_default"]
                elif current.get("planner_version") != existing.get("planner_version"):
                    raise ValueError("规划连接已更改，请新建对话")
            if (planner_runtime or saved[0], planner_model or saved[1]) != saved:
                raise ValueError("更换规划后端或模型需要新建对话")
            if not (view["can_revise"] or view["can_chat"]):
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
            if existing.get("planner_runtime"):
                start = existing.get("history_start", 0)
                turns = [
                    {entry["role"]: entry["text"][:4000]}
                    for entry in existing.get("history", [])[start:][-10:]
                    if entry.get("role") in ("user", "assistant")
                ]
                if not turns and not existing.get("history_start"):
                    turns = existing.get("turns", [])[-10:]
                if existing.get("planner_runtime") == "liteagent":
                    # ACP already owns the prior messages, including after session/load.
                    turns = []
                turns.append({"user": prompt})
                existing["turns"] = turns
                request = _native_request(turns, next_revision, previous)
            elif existing.get("run_name"):
                request = _discussion_request(core, root, existing["run_name"], prompt, next_revision)
            (directory / "request.txt").write_text(request, encoding="utf-8")
            existing.setdefault("history", []).append({"role": "user", "text": prompt})
            if existing["status"] == "review":
                existing["prior_review"] = {
                    key: existing[key] for key in ("experiment", "preview", "summary", "roles") if key in existing
                }
            if not existing.get("run_name"):
                for key in ("experiment", "preview", "summary", "roles"):
                    existing.pop(key, None)
            existing.update(revision=next_revision, status="planning", message="Agent 正在处理你的问题。")
            return _start_planning(core, launch_native, root, directory, existing, gateway_port)
    binding = core.models.planner_binding(root, planner_runtime, planner_profile)
    if run_name:
        with core.control_dispatch(), _LOCK:
            core.require_experiment(root, run_name, experiment_uid)
            return _discuss_run(
                core, root, run_name, prompt, launch_native, gateway_port, planner_runtime, planner_model, binding
            )
    catalog = _catalog(core, root, shortcut_path=template_path if planner_runtime else "")
    if not catalog and not planner_runtime:
        raise ValueError("当前平台没有可用于规划的任务模板。")
    if not isinstance(template_path, str) or (template_path and template_path not in catalog):
        raise ValueError("所选模板不可用，请刷新模板列表。")
    if execution_mode is not None:
        options = catalog.get(template_path, {}).get("execution_modes", [])
        if execution_mode not in [item["mode"] for item in options]:
            raise ValueError("当前模板不支持所选运行方式")
    skills = core.platform_skills(root)
    native = planner_runtime in ("liteagent", "jiuwenswarm")
    skill_names = ("corsi-experiment", "corsi-adapter") if catalog else ()
    for name in skill_names:
        source = skills / name / "SKILL.md"
        if not source.is_file() or (native and source.resolve() != source):
            raise ValueError(f"仓库缺少 {name} skill")
    job_id = uuid.uuid4().hex
    directory = _directory(core, root, job_id)
    workspace = directory / "workspace"
    workspace.mkdir(parents=True)
    for name in skill_names:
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
        "owner": core.models.owner.get(),
        "history": [{"role": "user", "text": prompt}],
        "slug": "experiment",
        "kind": "experiment-assistant",
        "revision": 1,
        "status": "planning",
        "message": "Agent 正在整理实验方案。",
    }
    if template_path:
        state["template_path"] = template_path
        state["execution_mode"] = execution_mode
    if planner_runtime:
        state.update(
            planner_runtime=planner_runtime,
            planner_model=planner_model or binding.get("planner_default", ""),
            **binding,
        )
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
        _review(core, root, state, plan, catalog=catalog, methods=set(methods))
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
        _save(core, directory, state, offer="start")
        return _public(core, directory, state)
    return _start_planning(core, launch_native, root, directory, state, gateway_port)


def _mark_started(core, directory, state, run_name):
    job = core.read_jobs(directory.parents[3])["jobs"].get(run_name) or {}
    state["experiment_uid"] = job.get("experiment_uid")
    state.update(status="started", run_name=run_name, message="实验已启动。")
    _record_action(state, f"实验 {run_name} 已启动。")
    _save(core, directory, state)
    return _public(core, directory, state)


def _start_reviewed(core, root, directory, state, card):
    """Only the independent approval handler dispatches a claimed review."""
    form = state["form"]
    run_name = form["name"]
    if run_name in core.read_jobs(root)["jobs"]:
        raise ValueError("运行名已被占用，请先检查现有实验")
    if form.get("connection_revision", "") != core.models.read(root)["revision"]:
        raise ValueError("模型设置已变更，请重新核对方案后再运行")
    registry = core.models.registry.get()
    if registry and form.get("harness_revision", "") != registry.revision():
        raise ValueError("Harness 接入已变更，请重新生成方案后再运行")
    if form.get("origin") == "mcp":
        if core.models.owner.get() != "standalone" or not core.models.verify_review:
            raise ValueError("请在独立版 Lab 中审批此操作")
        experiment = core.WORKSPACE_CONFIGS / "mcp" / (directory.name + ".yaml")
        if state["experiment"] != experiment.as_posix():
            raise ValueError("提案的配置位置已变化")
        core.models.verify_review(root, state, root / experiment)
        core.start_reviewed_recipe(root, run_name, experiment, state["preview"], form)
        with _LOCK:
            state["dispatched_proposal_id"] = card["proposal_id"]
            return _mark_started(core, directory, state, run_name)
    preview = _preview(core, root, form)
    row = _catalog(core, root).get(form["base"])
    if (
        not row
        or preview != state["preview"]
        or core.assistant_plan(root, form, preview) != state["summary"].get("sections")
    ):
        raise ValueError("模板或运行配置已变化，请重新生成方案。")
    if core.assistant_execution(root, form, state["summary"]["image"]) != state["summary"].get("execution") or _runtime(
        core, root, row, form
    ) != (state["summary"]["image"], state["summary"]["model"]):
        raise ValueError("模板或运行配置已变化，请重新生成方案。")
    if not state.get("experiment"):
        state["experiment"] = core.create_experiment(root, form, freeze_preview=True)["path"]
        with _LOCK:
            _save(core, directory, state)
    experiment = state["experiment"]
    service = core.models.assistant_service
    if experiment.startswith(core.ARTIFACT_PREFIX):
        saved, content = core.reviewed_artifact(root, experiment)
        state["experiment_file"] = saved.relative_to(root).as_posix()
        actual = service.digest(content.encode("utf-8"))
    else:
        saved = root / experiment
        actual = service.file_digest(saved) if saved.is_relative_to(root) else None
    if actual != card["config_sha256"]:
        raise ValueError("生成的配置与已核对的草稿不一致，请重新生成方案")
    result = core.start_run(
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
    if result.get("success") is False:
        raise ValueError(result.get("error") or "启动实验失败，请检查实验配置")
    with _LOCK:
        state["dispatched_proposal_id"] = card["proposal_id"]
        return _mark_started(core, directory, state, run_name)
