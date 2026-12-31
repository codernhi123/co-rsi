# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""User-private model connections and role bindings for RSI Lab."""

import hashlib
import importlib.util
import json
import os
import re
import tempfile
import threading
import uuid
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit


def _bundled(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if Path(__file__).with_name("_corsi_assistant_store.py").is_file():
    storage = _bundled("_corsi_assistant_store")
    assistant_service = _bundled("_corsi_assistant_service")
    verify_review = None
else:
    from corsi.application import assistant_service as assistant_service
    from corsi.application import assistant_store as storage
    from corsi.application.assistant_recipes import verify_review as verify_review

owner = ContextVar("assistant_owner", default="standalone")

LOCK = threading.RLock()
# Set only while dispatching a standalone request. Embedded hosts own their environment.
registry = ContextVar("rsi_lab_registry", default=None)
BACKENDS = {
    "planner": ("", "liteagent", "jiuwenswarm", "codex", "dsh", "pi", "claude"),
    "target": ("", "liteagent", "jiuwenswarm", "codex", "dsh", "pi", "claude"),
    "worker": ("", "liteagent", "jiuwenswarm", "codex", "workswarm", "dsh", "pi", "claude"),
}
LABELS = {"liteagent": "LiteAgent", "jiuwenswarm": "JiuwenSwarm", "codex": "Codex", "workswarm": "WorkSwarm"}
LABELS.update(dsh="DeepSeek Harness", pi="Pi", claude="Claude")
TARGET_ENV = dict(api_key_env="OPENAI_API_KEY", base_url_env="OPENAI_BASE_URL", model_env="MODEL_NAME")
WORKER_ENV = dict(api_key_env="WORKER_API_KEY", base_url_env="WORKER_BASE_URL", model_env="WORKER_MODEL_NAME")


def directory(root):
    return storage.config_directory(owner.get())


def read(root):
    path = directory(root) / "connections.json"
    if not path.exists():
        return {"revision": "", "profiles": [], "default_id": "", "roles": {}}
    if path.is_symlink():
        raise ValueError("模型连接文件不能为链接")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("无法读取模型连接，请核对本地设置文件") from None


def selected(config, role, override="", backend=""):
    if not isinstance(override, str):
        raise ValueError("模型连接标识无效")
    key = override or config["roles"].get(role, {}).get("profile")
    if not key and backend and registry.get():
        key = registry.get().profile(backend)
    key = key or config["default_id"]
    if not key:
        return None
    for row in config["profiles"]:
        if row["id"] == key:
            return row
    raise ValueError("所选模型连接已不可用，请重新选择")


def public(config):
    rows = [
        {**{k: row[k] for k in ("id", "name", "base_url", "model")}, "has_key": bool(row.get("api_key"))}
        for row in config["profiles"]
    ]
    roles = {name: config["roles"].get(name, {"backend": "", "profile": ""}) for name in BACKENDS}
    return dict(profiles=rows, roles=roles, default_id=config["default_id"], revision=config["revision"])


def settings_view(root, settings):
    return public(read(root))


def profile(row, previous):
    if not isinstance(row, dict):
        raise ValueError("模型连接格式无效")
    values = {}
    for key, size in (("id", 64), ("name", 64), ("base_url", 1024), ("model", 160), ("api_key", 8192)):
        value = row.get(key, "")
        if not isinstance(value, str) or len(value) > size or not value.isprintable():
            raise ValueError("模型连接含有非法字符或超长字段")
        values[key] = value.strip()
    profile_id = values.get("id", "")
    name = values.get("name", "")
    model_name = values.get("model", "")
    url = values.get("base_url", "").rstrip("/")
    api_key = values.get("api_key", "")
    if not re.fullmatch(r"[A-Za-z][\w-]*", profile_id) or not name:
        raise ValueError("请为连接填写有效名称和标识")
    if not re.fullmatch(r"[\w.:/@+-]+", model_name):
        raise ValueError("模型名无效")
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme in ("https", "http") and parsed.hostname and parsed.port != 0
    except ValueError:
        valid = False
    if not valid or re.search(r"""[\s'"\\?#@$]""", url):
        raise ValueError("请使用不含认证信息、查询或片段的 HTTP(S) 服务地址")
    values["base_url"] = url
    old = previous.get(profile_id, {})
    if not api_key:
        old_key = old.get("api_key", "")
        if old.get("base_url", "").rstrip("/") != url or not old_key:
            raise ValueError("新建连接或更换服务地址时，请重新填写密钥")
        api_key = old_key
        values["api_key"] = api_key
    if re.search(r"""[\s'"\\#$]""", api_key):
        raise ValueError("密钥包含模型环境文件不支持的字符")
    unchanged = all(values.get(k) == old.get(k) for k in ("base_url", "api_key", "model"))
    values["version"] = old.get("version") if unchanged and old.get("version") else uuid.uuid4().hex
    return values


def normalize(data, prior):
    rows, roles = data.get("profiles"), data.get("roles")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32 or not isinstance(roles, dict):
        raise ValueError("请配置 1 至 32 个模型连接及对应角色")
    profiles = [profile(row, prior) for row in rows]
    ids = {row["id"] for row in profiles}
    if len(ids) != len(rows) or len({row["name"] for row in profiles}) != len(rows):
        raise ValueError("连接名称和标识不能重复")
    if not isinstance(data.get("default_id"), str) or data["default_id"] not in ids:
        raise ValueError("请选择默认模型连接")
    bindings = {}
    for name, choices in BACKENDS.items():
        value = roles.get(name, {})
        if not isinstance(value, dict) or value.get("backend", "") not in choices:
            raise ValueError("不支持的角色后端")
        key = value.get("profile", "")
        if not isinstance(key, str) or (key != "" and key not in ids):
            raise ValueError("请先切换仍在使用已删除连接的角色")
        bindings[name] = {"backend": value.get("backend", ""), "profile": key}
    return dict(profiles=profiles, roles=bindings, default_id=data["default_id"], revision=uuid.uuid4().hex)


def save(root, settings, data, write_json):
    with LOCK, storage.config_lock(directory(root)):
        current = read(root)
        if data.get("revision") != current["revision"]:
            raise ValueError("设置已被其他页面更新，请重新打开设置")
        if registry.get():
            registry.get().validate_settings(data)
        prior = {item["id"]: item for item in current["profiles"]}
        config = normalize(data, prior)
        folder = directory(root)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        default = selected(config, "")
        write_environment(default_path(root, config), default, default)
        write_json(folder / "connections.json", config)
        return public(config)


def default_path(root, config):
    return directory(root) / config["revision"] / "default.env"


def pipeline_environment(env_file):
    """The host CLI normally loads .env from its cwd and prefers inherited values."""
    managed = set(TARGET_ENV.values()) | set(WORKER_ENV.values())
    managed.update({
        "OPENAI_MODEL", "OPENAI_API_BASE", "API_KEY", "BASE_URL", "UV_ENV_FILE", "CORSI_MODEL_ENV_FILE",
        "CORSI_MODEL_API_KEY", "CORSI_MODEL_BASE_URL", "CORSI_MODEL_NAME",
        "CORSI_JUDGE_API_KEY", "CORSI_JUDGE_BASE_URL", "CORSI_JUDGE_MODEL",
    })
    env = {key: value for key, value in os.environ.items() if key not in managed}
    # Skip implicit .env discovery even on an offline or CLI-only run.
    env["CORSI_MODEL_ENV_FILE"] = str(env_file or os.devnull)
    return env


def needs_connection(target, worker):
    return target in ("liteagent", "jiuwenswarm") or worker in ("liteagent", "jiuwenswarm")


def _environment_values(target, worker):
    return {
        name: item[field.removesuffix("_env")]
        for names, item in ((TARGET_ENV, target), (WORKER_ENV, worker))
        for field, name in names.items()
    }


def write_environment(path, target, worker):
    """Each immutable runner file contains only the two selected connections."""
    if path.resolve() != path:
        raise ValueError("模型运行环境路径无效")
    values = _environment_values(target, worker)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        temporary = Path(stream.name)
        for name, value in values.items():
            stream.write(f"{name}={value}\n")
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def planner_binding(root, runtime, key):
    if runtime not in ("liteagent", "jiuwenswarm"):
        if key:
            raise ValueError("该规划后端自行管理模型连接")
        return {}
    config = read(root)
    if not config["revision"] and key in ("", "legacy"):
        return {}
    row = selected(config, "planner", key, runtime)
    return dict(planner_profile=row["id"], planner_version=row["version"], planner_default=row["model"])


def active_worker(config):
    flow = config.get("orchestrator") or {}
    if flow.get("use") == "evaluation" or (config.get("loop") or {}).get("max_attempts") == 0:
        return None
    return config.get("worker")


def worker_backend(config):
    worker = active_worker(config)
    if not isinstance(worker, dict) or "client" in worker or not config.get("target", {}).get("backend"):
        return ""
    if "backend" not in worker and "orchestrator" not in config:
        return ""
    optimize = ((config.get("orchestrator") or {}).get("operators") or {}).get("optimize") or {}
    editor = optimize.get("use") == "ahe_liteagent_mutator" or optimize.get("name") == "AHELiteAgentMutator"
    return worker.get("backend") or ("liteagent" if editor else config["target"]["backend"])


def bind_experiment(root, config, payload):
    """Bind references before the existing schema/Scope check; never add keys or URLs to YAML."""
    target = config.get("target") or {}
    if target.get("kind") != "agent" or not target.get("backend"):
        return
    saved = read(root)
    if "connection_revision" in payload and payload["connection_revision"] != saved["revision"]:
        raise ValueError("模型设置已更新，请重新核对方案")
    worker = active_worker(config)
    change = payload.get("worker_backend", "")
    if change:
        if not isinstance(worker, dict) or change not in BACKENDS["target"]:
            raise ValueError("模板不支持该 Worker 后端")
        worker["backend"] = change
    if not saved["revision"]:
        return
    if isinstance(worker, dict) and "client" not in worker:
        worker.update(WORKER_ENV)
    target.setdefault("runtime", {}).update(TARGET_ENV)


def pair(config, overrides, frozen=False, experiment=None):
    if not isinstance(overrides, dict):
        raise ValueError("角色连接格式无效")
    experiment = experiment or {}
    target_backend = (experiment.get("target") or experiment.get("agent") or {}).get("backend")
    target = selected(config, "target", overrides.get("target", ""), target_backend)
    worker = target if frozen else selected(config, "worker", overrides.get("worker", ""), worker_backend(experiment))
    return target, worker


def artifact_worker(manifest):
    fields = manifest.get("recipe_environment") or {}
    return any(path.startswith("worker.") and ref == "MODEL_NAME" for path, ref in fields.items())


def _artifact_binding(root, payload, manifest):
    if payload.get("env_file") or not artifact_worker(manifest):
        return None, None
    config = read(root)
    if payload.get("connection_revision", config["revision"]) != config["revision"]:
        raise ValueError("模型设置已更新，请重新核对方案")
    if not config["revision"]:
        return None, None
    worker = selected(config, "worker", payload.get("role_profiles", {}).get("worker", ""))
    if worker["id"] == config["default_id"]:
        return default_path(root, config), None
    path = directory(root) / config["revision"] / f"artifact-{worker['version']}.env"
    return path, worker


def preview_artifact_environment(root, manifest):
    """Resolve the same worker as launch without writing a credential file."""
    path, worker = _artifact_binding(root, {}, manifest)
    if worker and not path.exists():
        return None, _environment_values(worker, worker)
    return path, {}


def artifact_environment(root, payload, manifest):
    path, worker = _artifact_binding(root, payload, manifest)
    if worker and not path.exists():
        write_environment(path, worker, worker)
    return path


def run_environment(root, payload, experiment, broker):
    """Pin runner/Broker inputs to a revision. Resume uses the job's previous env path."""
    config = read(root)
    if "connection_revision" in payload and payload["connection_revision"] != config["revision"]:
        raise ValueError("模型设置已更新，请重新核对方案")
    if not config["revision"] or payload.get("env_file"):
        return None
    runtime = (experiment.get("target") or {}).get("runtime") or {}
    worker = active_worker(experiment)
    target, editor = pair(config, payload.get("role_profiles", {}), worker is None, experiment)
    split = target["id"] != editor["id"]
    if worker and split and any(worker.get(k) != v for k, v in WORKER_ENV.items()):
        raise ValueError("当前配方共享模型变量，请从模板重新生成支持独立 Worker 连接的配置")
    if any(runtime.get(k, v) != v for k, v in TARGET_ENV.items()):
        raise ValueError("当前模板使用专用模型变量，请通过模板生成配置或显式提供环境文件")
    if not split and target["id"] == config["default_id"]:
        return default_path(root, config)
    token = hashlib.sha256(json.dumps([target["id"], editor["id"], broker]).encode()).hexdigest()[:20]
    path = directory(root) / config["revision"] / token / "model.env"
    confirmed = not payload.get("dry_run", True) and payload.get("confirm") is True
    if split and broker:
        if runtime.get("gateway_binding") not in (None, target["model"]):
            raise ValueError("此模板固定了网关绑定，不能自动拆分模型连接")
    if confirmed and not path.exists():
        write_environment(path, target, editor)
    return path
