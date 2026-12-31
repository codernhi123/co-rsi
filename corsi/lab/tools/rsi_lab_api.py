# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Transport-neutral request router for the CO-RSI workbench.

The sidebar page calls ``dispatch`` through a Gateway RPC method; the same
functions stay usable from the command line and from the chat tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import math
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

API_MODULE_PATH = Path(__file__).with_name("rsi_lab_core.py")
CORE_MODULE_NAME = (
    "rsi_lab_core_"
    + hashlib.sha256(str(API_MODULE_PATH.resolve()).encode() + API_MODULE_PATH.read_bytes()).hexdigest()[:16]
)
_CORE_MODULE_LOCK = threading.Lock()
_PLUGIN_MODULE_LOCK = threading.Lock()


def load_core() -> Any:
    """Import ``rsi_lab_core`` once per process without touching ``sys.path``."""
    with _CORE_MODULE_LOCK:
        return _load_core()


def _supports_standalone_planner(launcher: Any) -> bool:
    if launcher is None:
        return False
    try:
        sig = inspect.signature(launcher)
    except (TypeError, ValueError):
        return False
    return "runtime" in sig.parameters


def _load_core() -> Any:
    module = sys.modules.get(CORE_MODULE_NAME)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(CORE_MODULE_NAME, API_MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {API_MODULE_PATH}")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    # Publish only a fully initialized module; independently loaded chat tools
    # converge on the same instance without exposing a partial import.
    return sys.modules.setdefault(CORE_MODULE_NAME, loaded)


def _plugin_module(stem: str) -> Any:
    path = Path(__file__).with_name(f"{stem}.py")
    if not path.is_file() and stem == "rsi_lab_native":
        path = Path(__file__).resolve().parents[3] / "plugins/rsi-lab/tools/rsi_lab_native.py"
    name = stem + "_" + hashlib.sha256(str(path.resolve()).encode() + path.read_bytes()).hexdigest()[:16]
    with _PLUGIN_MODULE_LOCK:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法加载插件模块 {stem}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
        return sys.modules[name]


def _dataset_module() -> Any:
    return _plugin_module("rsi_lab_dataset")


def load_ownership() -> Any:
    """Return the shared workspace lease manager for local service lifecycles."""
    return _plugin_module("rsi_lab_ownership")


def load_experiment_assistant() -> Any:
    """Return the shared experiment assistant handler module."""
    return _plugin_module("rsi_lab_experiment_assistant")


def build_native_launcher(
    client: Any,
    loop: asyncio.AbstractEventLoop,
    user_id: str | None,
) -> Callable[..., int]:
    """Bind the SDK client and owner to a launcher for background job threads.

    The returned callable creates or resumes a persistent session on the supplied
    host loop before dispatching chat. Module loading errors propagate to the host.
    """
    native = _plugin_module("rsi_lab_native")
    sessions = native.NativeSessions(load_core(), client, loop, user_id)
    return sessions.launcher(_dataset_module().launch_native_chat)


def _text(value: Any) -> str:
    return str(value or "").strip()


def dispatch(
    method: str,
    path: str,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    *,
    default_root: str | None = None,
    gateway_port: int = 19000,
    native_agent=None,
) -> dict[str, Any]:
    """Route one workbench request to the platform layer.

    Args:
        method: HTTP-like verb (``GET`` or ``POST``).
        path: One of the ``/api/*`` routes the workbench page uses.
        query: Query string values, already decoded.
        body: JSON body for ``POST`` requests.
        default_root: Platform directory used when the caller omits ``root``.

    Returns:
        A JSON-serialisable payload; failures carry ``success: False`` and a code.
    """
    core = load_core()
    verb = _text(method).upper() or "GET"
    route = _text(path)
    params: dict[str, Any] = dict(query or {})
    params.update(body or {})
    if route == "/api/meta":
        settings = (
            core.read_settings(core.resolve_platform_root(default_root))
            if default_root
            else dict(core.DEFAULT_SETTINGS)
        )
        return {
            "success": True,
            "default_root": _text(default_root),
            "steps": list(core.PIPELINE_STEPS),
            "agent_backends": [{"id": name, "label": core.AGENT_BACKEND_LABELS[name]} for name in core.AGENT_BACKENDS],
            "settings": settings,
        }
    raw_root = params.get("root") or default_root
    try:
        root = core.resolve_platform_root(raw_root)
        core.claim_workspace(root)
        owner = core.models.owner.get()
        desktop_user = owner.startswith("workswarm:") and owner != "workswarm:"
        if route == "/api/bootstrap":
            light = _text(params.get("light")).lower() in ("1", "true", "yes")
            payload = (
                dict(
                    success=True,
                    platform_root=str(root),
                    catalog_pending=True,
                    experiments=[],
                    operators=[],
                    scenarios=[],
                    recipes=[],
                    stages=[],
                    recent_templates=[],
                )
                if light
                else core.build_catalog(root, force=_text(params.get("refresh")).lower() in ("1", "true", "yes"))
            )
            payload = dict(payload, settings=core.read_settings(root))
            if not light and not payload.get("catalog_refreshing"):
                payload["experiments"] = core.case_preflight(root, payload["experiments"], payload["settings"])
            payload["ui"] = {"mode": "sidebar"}
            payload["model_config"] = core.models.settings_view(root, payload["settings"])
            payload["model_env"] = core.model_env_state(root)
            payload["agent_backends"] = [
                {"id": name, "label": core.AGENT_BACKEND_LABELS[name]} for name in core.AGENT_BACKENDS
            ]
            if desktop_user:
                core.models.storage.register_workspace(root, owner)
                if root == core.models.storage.official_workspace():
                    core.models.storage.frontend_archive(root).mkdir(mode=0o700, parents=True, exist_ok=True)
            return payload
        if route == "/api/settings" and verb == "POST":
            if "model_config" in params:
                data = params["model_config"]
                if not isinstance(data, dict):
                    raise ValueError("无效的模型设置")
                config = core.models.save(root, core.read_settings(root), data, core.write_managed_json)
                return dict(
                    success=True,
                    model_config=config,
                    settings=core.read_settings(root),
                    model_env=core.model_env_state(root),
                )
            if core.models.read(root)["revision"] and any(k in params for k in ("api_key", "base_url", "model")):
                raise ValueError("请在模型设置中修改连接")
            settings = core.write_settings(root, params)
            if any(key in params for key in ("api_key", "base_url", "model")):
                core.save_model_env(root, params)
            return {
                "success": True,
                "settings": settings,
                "model_env": core.model_env_state(root),
            }
        if route == "/api/overview":
            return core.overview(root, limit=int(params.get("limit") or 8))
        if route == "/api/compare":
            names = [item for item in _text(params.get("names")).split(",") if item.strip()]
            return core.compare_runs(root, names)
        if route == "/api/runs":
            scope = _text(params.get("scope")).lower()
            if scope == "all":
                # All layouts in this workspace. Only the standalone server can aggregate projects.
                runs = core.discover_workspace_runs(root)
                return {
                    "success": True,
                    "platform_root": str(root),
                    "scope": "all",
                    "runs": runs,
                }
            include_stopped = _text(params.get("stopped")) not in ("0", "false", "no")
            light = _text(params.get("light")).lower() in ("1", "true", "yes")
            runs = core.discover_runs(
                root,
                include_stopped_containers=include_stopped,
                overview_only=light,
                include_summary=not light and params.get("summary") == "1",
            )
            jobs = core.read_jobs(root).get("jobs", {})
            for row in runs:
                row["job"] = jobs.get(row["name"]) or jobs.get(Path(row["run_root"]).name)
            return {
                "success": True,
                "platform_root": str(root),
                "runs": runs,
                **({"summary_pending": True} if light else {}),
            }
        if route in ("/api/run", "/api/call-record"):
            name = _text(params.get("name"))
            expected = params.get("experiment_uid")
            core.require_experiment(root, name, expected)
        if route == "/api/run":
            detail = core.describe_run(
                root,
                _text(params.get("name")),
                refresh=_text(params.get("refresh")).lower() in ("1", "true", "yes"),
            )
            if params.get("conversation") == "1" and _supports_standalone_planner(native_agent):
                detail["conversation"] = load_experiment_assistant().conversation_for_run(core, root, detail["name"])
            core.require_experiment(root, name, expected)
            return detail
        if route == "/api/call-record":
            record = core.call_record(
                root,
                _text(params.get("name")),
                _text(params.get("call_id")),
                part=_text(params.get("part")) or "input",
                offset=int(params.get("offset") or 0),
                max_bytes=int(params.get("max_bytes") or 65536),
            )
            core.require_experiment(root, name, expected)
            return record
        if route == "/api/log":
            run_root, _container = core.resolve_run_root(root, _text(params.get("name")))
            if not run_root.is_dir():
                raise core.LabError("RUN_NOT_FOUND", f"运行目录不存在：{run_root}")
            return core.tail_log(
                run_root,
                _text(params.get("file")) or "runtime.log",
                offset=int(params.get("offset") or 0),
                max_bytes=int(params.get("max_bytes") or 65536),
            )
        if route == "/api/artifact":
            return core.paper_artifacts(root, _text(params.get("name")), params)
        if route == "/api/game-replay" and verb == "GET":
            return core.game_replays.replay(core, root, _text(params.get("name")), _text(params.get("snapshot")))
        if route == "/api/experiment" and verb == "POST":
            if params.get("action") == "scope":
                return core.experiment_scope(root, params)
            if params.get("action") == "import-template":
                return core.import_experiment_template(root, params)
            return core.create_experiment(root, params)
        if route == "/api/assistant/drafts/undo" and verb == "POST":
            return load_experiment_assistant().undo_draft(core, root, params)
        if route == "/api/assistant/proposals" and verb == "POST":
            return load_experiment_assistant().propose_control(core, root, params)
        decision = re.fullmatch(r"/api/assistant/proposals/([0-9a-f]{32})/(approve|reject)", route)
        if decision and verb == "POST":
            return load_experiment_assistant().decide_proposal(
                core, root, decision[1], params, approve=decision[2] == "approve"
            )
        if route == "/api/assistant/threads" and verb == "GET":
            projects = core.models.storage.workspaces(owner) if desktop_user else None
            return load_experiment_assistant().threads(core, root, projects=projects)
        if route == "/api/assistant/events" and verb == "GET":
            cursor = int(params.get("after_seq", 0))
            return load_experiment_assistant().events(core, root, _text(params.get("id")), cursor)
        if route == "/api/assistant/threads/delete" and verb == "POST":
            return load_experiment_assistant().delete_thread(core, root, _text(params.get("id")))
        if route == "/api/experiment-assistant":
            assistant = _plugin_module("rsi_lab_experiment_assistant")
            job_id = _text(params.get("id"))
            if verb == "GET":
                return assistant.stream_state(core, root, job_id, after_seq=params.get("after_seq"))[0]
            if verb == "POST" and params.get("action") == "plan":
                if not _supports_standalone_planner(native_agent) and any(
                    params.get(k) for k in ("planner_runtime", "planner_model", "planner_profile")
                ):
                    raise ValueError("插件规划由宿主管理，请在独立版选择规划后端")
                return assistant.plan_experiment(
                    core,
                    native_agent or _dataset_module().launch_native_chat,
                    root,
                    _text(params.get("prompt")),
                    gateway_port,
                    job_id,
                    params.get("revision"),
                    planner_runtime=params.get("planner_runtime", ""),
                    planner_model=params.get("planner_model", ""),
                    planner_profile=params.get("planner_profile", ""),
                    template_path=params.get("template_path", ""),
                    execution_mode=params.get("execution_mode"),
                    run_name=_text(params.get("run_name")),
                    experiment_uid=params.get("experiment_uid"),
                )
            if verb == "POST" and params.get("action") == "cancel":
                return assistant.cancel_generation(core, root, job_id, params.get("revision"))
            if verb == "POST" and params.get("action") == "role":
                return assistant.change_role(core, root, job_id, params)
            if verb == "POST" and params.get("action") == "start":
                raise ValueError("请通过对话中的操作卡片确认启动")
            raise ValueError("未知的实验助手操作")
        if route == "/api/dataset-import":
            dataset = _dataset_module()
            job_id = _text(params.get("id"))
            if verb == "POST":
                if params.get("action") == "apply":
                    return dataset.apply(core, root, job_id)
                if params.get("action") == "cancel":
                    return dataset.cancel(core, root, job_id, native_agent=native_agent)
                if params.get("action") == "inspect":
                    return dataset.inspect_source(_text(params.get("source")))
                return dataset.start(core, root, params, gateway_port, native_agent=native_agent)
            return dataset.status(core, root, job_id)
        if route == "/api/start" and verb == "POST":
            return core.start_run(root, params)
        if route == "/api/adopt" and verb == "POST":
            return core.adopt_run(root, params)
        if route == "/api/checkpoints" and verb == "POST":
            return core.checkpoint_request(root, params)
        if route == "/api/resume" and verb == "POST":
            return core.resume_run(root, params)
        if route == "/api/events":
            run_root, _ = core.resolve_run_root(root, _text(params.get("name")))
            pairs = core.discover_run_dirs(run_root) if run_root.is_dir() else []
            if not pairs:
                raise core.LabError("RUN_NOT_FOUND", "未找到正式运行目录")
            import json

            cursor = json.loads(params["cursor"]) if params.get("cursor") else None
            return dict(
                success=True,
                **core.records.page(
                    pairs[0][1],
                    stream=_text(params.get("stream")) or "archive",
                    cursor=cursor,
                    limit=int(params.get("limit") or 200),
                    call_id=params.get("call_id"),
                    execution_id=params.get("execution_id"),
                ),
            )

        if route == "/api/artifact/export" and verb == "POST":
            return core.export_artifact(root, _text(params.get("name")))
        if route == "/api/stop" and verb == "POST":
            return core.stop_run(root, _text(params.get("name")))
        if route == "/api/delete" and verb == "POST":
            dry_run = _text(params.get("dry_run")).lower() in ("1", "true", "yes")
            if not dry_run and _text(params.get("confirm")).lower() not in ("1", "true", "yes"):
                raise core.LabError("CONFIRM_REQUIRED", "删除实验需要确认：confirm=1")
            return core.delete_run(
                root,
                _text(params.get("name")),
                delete_volume=str(params.get("volume", "")).strip().lower() not in ("0", "false", "no", "off"),
                dry_run=dry_run,
            )
        if route == "/api/recipe-plan":
            recipe_path = _text(params.get("recipe") or params.get("path"))
            if not recipe_path:
                raise core.LabError("RECIPE_REQUIRED", "请提供配方路径 recipe")
            content = params.get("content") if isinstance(params.get("content"), str) else None
            raw_timeout = params.get("timeout_seconds")
            if raw_timeout is None or raw_timeout == "":
                timeout_seconds = 30.0
            else:
                try:
                    timeout_seconds = float(raw_timeout)
                except (TypeError, ValueError):
                    raise core.LabError("INVALID_TIMEOUT", "timeout_seconds 必须为正数且不超过 300 秒") from None
            if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > 300.0:
                raise core.LabError("INVALID_TIMEOUT", "timeout_seconds 必须为正数且不超过 300 秒")
            result = core.preview_recipe_plan(
                root,
                recipe_path,
                content=content,
                timeout_seconds=timeout_seconds,
            )
            return {"success": True, **result}
        if route == "/api/example-preflight":
            example_id = _text(params.get("example") or params.get("id"))
            if not example_id:
                raise core.LabError("EXAMPLE_REQUIRED", "请提供案例名称 example")
            mode = _text(params.get("mode") or params.get("execution_mode")) or None
            checks = core.example_preflight(root, example_id, mode)
            return {"success": True, **checks}
        if route == "/api/examples-catalog":
            tier = _text(params.get("tier") or params.get("readiness_tier")) or None
            distribution = _text(params.get("distribution")) or None
            maturity = _text(params.get("maturity")) or None
            source_root = core.example_source(root)
            try:
                from corsi.application.catalog.catalog import list_examples_with_tiers

                items = list_examples_with_tiers(
                    readiness_tier=tier,
                    distribution=distribution,
                    maturity=maturity,
                    root=source_root,
                )
            except ImportError:
                from copy import deepcopy

                allowed_tiers = ("zero_container", "local_venv", "container_image", "specialized_hw")
                if tier is not None and tier not in allowed_tiers:
                    allowed = ", ".join(allowed_tiers)
                    raise ValueError(f"Unknown readiness_tier: {tier!r} (expected one of: {allowed})") from None
                catalog = core.official_cases(source_root)
                items = []
                for key, entry in (catalog.get("examples") or {}).items():
                    if not isinstance(entry, dict):
                        continue
                    record = deepcopy(entry)
                    record.setdefault("name", key)
                    record["readiness_tier"] = record.get("readiness_tier")
                    record["default_execution_mode"] = record.get("default_execution_mode")
                    platforms = record.get("supported_platforms")
                    record["supported_platforms"] = list(platforms) if isinstance(platforms, list) else []
                    record["smoke_profile"] = record.get("smoke_profile")
                    probes = record.get("preflight_probes")
                    record["preflight_probes"] = deepcopy(probes) if isinstance(probes, list) else []
                    record["setup_command"] = record.get("setup_command")
                    raw_modes = record.get("execution_modes")
                    if isinstance(raw_modes, dict):
                        normalized_modes = {}
                        for mode_name, mode_cfg in raw_modes.items():
                            if not isinstance(mode_cfg, dict):
                                continue
                            mode_item = deepcopy(mode_cfg)
                            mode_platforms = mode_item.get("supported_platforms")
                            mode_item["supported_platforms"] = (
                                list(mode_platforms) if isinstance(mode_platforms, list) else []
                            )
                            mode_probes = mode_item.get("preflight_probes")
                            mode_item["preflight_probes"] = (
                                deepcopy(mode_probes) if isinstance(mode_probes, list) else []
                            )
                            normalized_modes[str(mode_name)] = mode_item
                        record["execution_modes"] = normalized_modes
                    if distribution and record.get("distribution") != distribution:
                        continue
                    if maturity and str(record.get("maturity", "")).lower() != maturity.lower():
                        continue
                    if tier is not None and record.get("readiness_tier") != tier:
                        continue
                    items.append(record)
            return {"success": True, "examples": items, "count": len(items)}
        if route == "/api/images":
            return {"success": True, "images": core.list_images(force=bool(params.get("force")))}
        if route == "/api/jobs":
            return {"success": True, "jobs": core.read_jobs(root).get("jobs", {})}
    except Exception as error:  # noqa: BLE001 - the page renders any failure
        return {
            "success": False,
            "code": getattr(error, "code", "RSI_LAB_ERROR"),
            "error": str(error) or error.__class__.__name__,
        }
    return {"success": False, "code": "ROUTE_UNKNOWN", "error": f"未知接口：{verb} {route}"}
