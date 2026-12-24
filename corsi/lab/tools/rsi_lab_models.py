# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-private model connections and role bindings for RSI Lab."""

import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

LOCK = threading.RLock()
# Set only while dispatching a standalone request. Embedded hosts own their environment.
registry = ContextVar("rsi_lab_registry", default=None)
BACKENDS = {
    "planner": ("", "liteagent", "jiuwenswarm", "codex"),
    "target": ("", "liteagent", "jiuwenswarm", "codex", "dsh", "pi", "claude"),
    "worker": ("", "liteagent", "jiuwenswarm", "codex", "workswarm", "dsh", "pi", "claude"),
}
LABELS = {"liteagent": "LiteAgent", "jiuwenswarm": "JiuwenSwarm", "codex": "Codex", "workswarm": "WorkSwarm"}
LABELS.update(dsh="DeepSeek Harness", pi="Pi", claude="Claude")
TARGET_ENV = dict(api_key_env="OPENAI_API_KEY", base_url_env="OPENAI_BASE_URL", model_env="MODEL_NAME")
WORKER_ENV = dict(api_key_env="WORKER_API_KEY", base_url_env="WORKER_BASE_URL", model_env="WORKER_MODEL_NAME")


def directory(root):
    folder = root / "local_runs/.rsi_lab/model-connections"
    if folder.resolve() != folder:
        raise ValueError("模型设置目录不能指向其他位置")
    return folder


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


def legacy(root, settings):
    """Offer a pre-existing Lab connection for migration, never import an ambient key."""
    path = directory(root).parent / "model.env"
    if not path.is_file() or path.is_symlink():
        return None
    values = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    fields = {key: values.get(name) for key, name in settings["env_names"].items()}
    if not all(fields.values()) or fields["base_url"] != settings["base_url"]:
        return None
    return dict(id="legacy", name="Lab 默认连接", **fields)


def settings_view(root, settings):
    config = read(root)
    prior = None if config["revision"] else legacy(root, settings)
    if prior:
        config.update(profiles=[prior], default_id="legacy")
    return public(config)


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
    with LOCK:
        current = read(root)
        if data.get("revision") != current["revision"]:
            raise ValueError("设置已被其他页面更新，请重新打开设置")
        if registry.get():
            registry.get().validate_settings(data)
        prior = {item["id"]: item for item in current["profiles"]}
        old = None if current["revision"] else legacy(root, settings)
        if old:
            prior["legacy"] = old
        config = normalize(data, prior)
        folder = directory(root)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        default = selected(config, "")
        write_environment(default_path(root, config), default, default)
        write_json(folder / "connections.json", config)
        return public(config)


def default_path(root, config):
    return directory(root) / config["revision"] / "default.env"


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
        broker_policy(root, path, target, editor, not confirmed)
    if confirmed and not path.exists():
        write_environment(path, target, editor)
    return path


def check_broker_policy(root, config, *, inherit=False):
    """Validate Compose-backed tasks against the checkout's trusted service limits."""
    import yaml

    path = root / "corsi/substrate/sandbox/broker.yaml"
    if not path.is_file():
        return
    policy = yaml.safe_load(path.read_text(encoding="utf-8"))
    target = config.get("target") or {}
    for role, options in (("Target", target.get("runtime")), ("Worker", active_worker(config))):
        if not isinstance(options, dict) or not options.get("container_image"):
            continue
        image = options["container_image"]
        if image not in policy["images"]:
            raise ValueError(f"{role} 的 container_image {image} 未获 Broker 授权，请选择已授权的镜像。")
        model = policy.get("model") or (policy.get("model_bindings") or {}).get(options.get("gateway_binding"))
        if not model:
            continue  # A model selected by the environment is resolved by the Broker.
        effort = model.get("reasoning_effort")
        if inherit and effort is not None:
            options.setdefault("reasoning_effort", effort)
        if options.get("reasoning_effort") != effort:
            raise ValueError(f"{role} 的 reasoning_effort 与 Broker 不一致，请从模板重新生成或设为 {effort}。")
        cap = model.get("max_calls")
        if type(cap) is int and ("max_calls" in options or "max_turns" in options):
            from corsi.application.broker_environment import check_task_budget
            from corsi.substrate.sandbox.options import TaskCallBudgetError

            worker = role == "Worker"
            backend = options.get("backend") if worker else target.get("backend")
            try:
                check_task_budget(dict(options, worker=worker, backend=backend), cap)
            except TaskCallBudgetError as exc:
                raise ValueError(f"{role} 调用预算与 Broker 不匹配：{exc}。请核对模板预算。") from exc
        tokens, limit = options.get("max_tokens"), model.get("max_tokens")
        if isinstance(tokens, int) and isinstance(limit, int) and tokens > limit:
            raise ValueError(f"{role} 的 max_tokens 需要 {tokens}，超过 Broker 上限 {limit}，请核对模板预算。")


def broker_policy(root, path, target, editor, dry_run):
    """Preserve the trusted image allowlist and service caps; only change named model references."""
    import yaml

    names = (target["model"], editor["model"])
    if names[0] == names[1] or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name) for name in names):
        raise ValueError("隔离服务按模型名分流。不同连接需使用不同的有效模型名，或共用同一连接。")
    base_policy = root / "corsi/substrate/sandbox/broker.yaml"
    if not base_policy.is_file():
        legacy_policy = root / "config/broker.yaml"
        if legacy_policy.is_file():
            base_policy = legacy_policy
        else:
            pkg_policy = Path(__file__).resolve().parents[2] / "substrate/sandbox/broker.yaml"
            if pkg_policy.is_file():
                base_policy = pkg_policy
    policy = yaml.safe_load(base_policy.read_text(encoding="utf-8"))
    if not isinstance(policy.get("model"), dict) or "model_bindings" in policy:
        raise ValueError("当前隔离服务有专用模型策略，不支持自动分流")
    if dry_run:
        return
    limits = policy.pop("model")
    policy["model_bindings"] = {names[0]: dict(limits, **TARGET_ENV), names[1]: dict(limits, **WORKER_ENV)}
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    policy_path = folder / "broker.yaml"
    override = folder / "compose.yaml"
    if override.exists():
        return
    policy_path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    mount = dict(type="bind", source=str(policy_path), target="/opt/corsi-build/config/broker.yaml", read_only=True)
    override.write_text(yaml.safe_dump({"services": {"broker": {"volumes": [mount]}}}), encoding="utf-8")
