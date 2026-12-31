# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone Lab: explicit workspace registration, separate from environment discovery."""

import json
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from corsi.application.assistant_store import config_directory, config_lock
from corsi.harness.jiuwenswarm.environment import load_environment, setup_environment

BUILTIN = "liteagent"
ACP_COMMANDS = {
    "liteagent": ("corsi", "liteagent-acp"),
    "jiuwenswarm": ("jiuwenswarm-acp",),
    "codex": ("codex-acp",),
    "workswarm": ("jiuwenswarm-acp",),
    "dsh": ("dsh", "--profile", "acp"),
    "pi": ("pi-acp",),
    "claude": ("claude-agent-acp",),
}
GUIDES = {
    "liteagent": "内置零镜像 ACP 适配器（corsi liteagent-acp，开箱即用，零 openjiuwen 依赖）。",
    "jiuwenswarm": (
        "在 Lab 主机的仓库根目录运行（Linux x86_64，Python 3.12），然后选择受管目录并重检。\n"
        'uv run --locked corsi agent setup --backend jiuwenswarm --directory "$HOME/.local/share/corsi/jiuwenswarm"\n'
        'uv run --locked corsi agent check --backend jiuwenswarm --environment "$HOME/.local/share/corsi/jiuwenswarm"'
    ),
    "codex": "外部可选 ACP 适配器（codex-acp），默认零镜像 os_light 执行。",
    "claude": "外部可选 ACP 适配器（claude-agent-acp），默认零镜像 os_light 执行。",
    "dsh": "外部可选 ACP 适配器（dsh --profile acp），默认零镜像 os_light 执行。",
    "pi": "外部可选 ACP 适配器（pi-acp），默认零镜像 os_light 执行。",
    "workswarm": "仅适用于 agentic_mutator；需在 PATH 提供 jiuwenswarm-acp 或 jiuwenswarm-process。",
}


def managed_swarm():
    return Path.home() / ".local/share/corsi/jiuwenswarm"


def swarm_directory(value):
    """Only accept paths on the Lab host. Never evaluate shell expressions."""
    if not isinstance(value, str) or any(c in value for c in "\0\r\n:"):
        raise ValueError("请填写有效的 JiuwenSwarm 环境目录")
    value = value.strip()
    if not value:
        return ""
    if value.startswith("~/"):
        value = str(Path.home() / value[2:])
    if not Path(value).is_absolute():
        raise ValueError("请填写 Lab 主机上的绝对路径或 ~/ 开头的路径")
    return str(Path(value))


def swarm_runtime(directory):
    """Inspect metadata and executable bits without executing code from a proposed directory."""
    version = ""
    bin_dir = None
    if directory:
        root = Path(directory)
        if (root / "backend.json").exists():
            try:
                version = load_environment(root)["packages"]["workswarm"]
            except (OSError, ValueError) as exc:
                raise ValueError("受管环境校验失败，请用 corsi agent check 核验目录。") from exc
            root = root / "venv"
        if not (root / "pyvenv.cfg").is_file() or not shutil.which(str(root / "bin/python")):
            raise ValueError("请选择 corsi agent setup 的输出目录或已有 Python 虚拟环境根目录。")
        bin_dir = root / "bin"
    missing = [
        name
        for name in ("jiuwenswarm-app", "jiuwenswarm-acp")
        if not shutil.which(str(bin_dir / name) if bin_dir else name)
    ]
    if missing:
        raise ValueError("未检测到可执行命令 " + "、".join(missing))
    return bin_dir, version


def registry_path(root):
    path = config_directory() / "harnesses.json"
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Harness 接入记录不能指向其他位置")
    return path


def read(root):
    path = registry_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"revision": "", "profiles": {BUILTIN: ""}}
    except ValueError:
        raise ValueError("无法读取 Harness 接入记录，请检查 harnesses.json") from None
    if not isinstance(data, dict) or not isinstance(data.get("revision"), str):
        raise ValueError("Harness 接入版本无效")
    profiles = data.get("profiles")
    if (
        not isinstance(profiles, dict)
        or BUILTIN not in profiles
        or not all(key in ACP_COMMANDS and isinstance(value, str) for key, value in profiles.items())
    ):
        raise ValueError("Harness 接入记录无效")
    if "planner_environment" in data:
        data["planner_environment"] = swarm_directory(data["planner_environment"])
    return data


class Registry:
    """One registry per Web server. Never infer registration from installed packages."""

    def __init__(self, root, core, planners, *, planners_enabled=True):
        self.root = root
        self.core = core
        self.planners = planners
        self.planners_enabled = planners_enabled
        self.available_commands = set()
        self.expires = 0
        self._preview = threading.local()

    def profile(self, backend):
        return read(self.root)["profiles"].get(backend, "")

    def revision(self):
        return read(self.root)["revision"]

    def probe_commands(self, force=False):
        if force or time.monotonic() >= self.expires:
            self.available_commands = {
                name
                for name, command in ACP_COMMANDS.items()
                if name != "jiuwenswarm" and shutil.which(command[0]) is not None
            }
            self.available_commands.add(BUILTIN)
            self.expires = time.monotonic() + 30
        return self.available_commands

    @contextmanager
    def planning_request(self):
        """Share discovery only within this HTTP request, never with a background planner or approval."""
        self._preview.snapshots = {}
        try:
            yield
        finally:
            del self._preview.snapshots

    def view(self, *, probe=False):
        data = read(self.root)
        snapshots = getattr(self._preview, "snapshots", None)
        revision = data["revision"]
        if not probe and snapshots is not None and revision in snapshots:
            return snapshots[revision]
        profiles = data["profiles"]
        environment = data.get("planner_environment", "")
        runtime = self.planners(environment) or {}
        planners = {item["id"]: item for item in runtime.get("runtimes", ())}
        available = self.probe_commands(probe) if probe or len(profiles) > 1 else self.available_commands
        items = []
        for name, label in self.core.models.LABELS.items():
            roles = [role for role, keys in self.core.models.BACKENDS.items() if name in keys]
            planner = planners.get(name, {})
            reasons = {}
            if "planner" in roles and not planner.get("available"):
                reasons["planner"] = planner.get("reason") or "未启用规划服务"
            command = ACP_COMMANDS.get(name)
            if name == "jiuwenswarm":
                try:
                    swarm_runtime(environment)
                except ValueError as exc:
                    reasons.update({role: str(exc) for role in roles if role != "planner"})
            elif name != BUILTIN and command and name not in available:
                cmd_text = " ".join(command)
                reason = f"未检测到 ACP 命令 {cmd_text}" if self.expires else f"请检测本地 ACP 命令 {cmd_text}"
                reasons.update({role: reason for role in roles if role != "planner"})
            default_cmd = " ".join(command) if command else f"{name}-acp"
            items.append(
                dict(
                    id=name,
                    label=label,
                    builtin=name == BUILTIN,
                    connected=name in profiles,
                    profile=profiles.get(name, ""),
                    **(
                        dict(
                            planner_environment=environment,
                            managed_installed=(managed_swarm() / "backend.json").is_file(),
                        )
                        if name == "jiuwenswarm"
                        else {}
                    ),
                    version=planner.get("version", ""),
                    roles=roles,
                    ready=[role for role in roles if role not in reasons],
                    reasons=reasons,
                    guide=GUIDES.get(name, f"外部可选 ACP 适配器（{default_cmd}），默认零镜像 os_light 执行。"),
                )
            )
        snapshot = dict(revision=revision, items=items)
        if snapshots is not None:
            snapshots[revision] = snapshot
        return snapshot

    def install_swarm(self, params):
        """Only the pinned backend and the Lab user's fixed directory can be installed."""
        if params.get("id") != "jiuwenswarm" or params.get("confirm") is not True:
            raise ValueError("请确认安装并接入 JiuwenSwarm")
        if set(params) - {"id", "action", "confirm", "revision", "profile", "root"}:
            raise ValueError("自动安装仅支持默认受管目录")
        data = read(self.root)
        if params.get("revision") != data["revision"]:
            raise ValueError("Harness 接入记录已更新，请重新检测")
        directory = managed_swarm()
        try:
            result = setup_environment(directory)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ValueError(f"JiuwenSwarm 安装或校验失败：{str(exc)[:500]}") from exc
        action = "update" if "jiuwenswarm" in data["profiles"] else "connect"
        snapshot = self.change(dict(params, action=action, planner_environment=str(directory)))
        return dict(snapshot, reused=result["reused"])

    def change(self, params):
        action, key = params.get("action"), params.get("id")
        if action == "install":
            return self.install_swarm(params)
        directory = None
        if key == "jiuwenswarm" and "planner_environment" in params and action in ("check", "connect", "update"):
            directory = swarm_directory(params["planner_environment"])
            if action == "check" and (directory or read(self.root).get("planner_environment")):
                # Draft checks must never change the active planner or its advertised capabilities.
                _, version = swarm_runtime(directory)
                snapshot = self.view(probe=True)
                item = next(row for row in snapshot["items"] if row["id"] == key)
                roles = [role for role in item["roles"] if role != "planner" or self.planners_enabled]
                return dict(snapshot, checked_environment=directory, checked_version=version, checked_roles=roles)
        if action == "check":
            return self.view(probe=True)
        if action not in ("connect", "disconnect", "update") or key not in self.core.models.LABELS:
            raise ValueError("不支持的 Harness 操作")
        snapshot = self.view(probe=True) if action != "disconnect" else None
        with self.core.models.LOCK, config_lock(config_directory()):
            data = read(self.root)
            if params.get("revision") != data["revision"]:
                raise ValueError("Harness 接入记录已更新，请重新检测")
            profiles = data["profiles"]
            if (action == "connect") == (key in profiles):
                raise ValueError("Harness 接入状态已变化，请重新检测")
            config = self.core.models.read(self.root)
            if action == "disconnect":
                if key == BUILTIN:
                    raise ValueError("内置 Harness 不能断开")
                if any(role.get("backend") == key for role in config["roles"].values()):
                    raise ValueError("请先在角色配置中更换此 Harness 并保存")
                del profiles[key]
                if key == "jiuwenswarm":
                    data.pop("planner_environment", None)
            else:
                item = next(row for row in snapshot["items"] if row["id"] == key)
                if directory is not None and (directory or data.get("planner_environment")):
                    swarm_runtime(directory)
                    if directory:
                        data["planner_environment"] = directory
                    else:
                        data.pop("planner_environment", None)
                elif not item["ready"]:
                    raise ValueError("尚无可用角色，请按接入说明准备环境并重新检测")
                profile = params.get("profile", "")
                if profile != "" and profile not in {row["id"] for row in config["profiles"]}:
                    raise ValueError("请先保存所选模型连接")
                profiles[key] = profile
            data["revision"] = uuid.uuid4().hex
            self.core.write_managed_json(registry_path(self.root), data)
            return self.view()

    def require(self, role, key):
        if not key or key == "inherit":
            return
        item = next((row for row in self.view()["items"] if row["id"] == key), None)
        label = item["label"] if item else str(key)
        if not item or not item["connected"]:
            raise ValueError(f"{label} 尚未接入，请前往「环境配置 → Harness 管理」完成接入")
        if role not in item["ready"]:
            reason = item["reasons"].get(role, "不支持此角色")
            raise ValueError(f"{label} 的 {role} 不可用：{reason}。请在 Harness 管理中重新检测")

    def validate_settings(self, data):
        roles = data.get("roles")
        if isinstance(roles, dict):
            for role, value in roles.items():
                if isinstance(value, dict):
                    self.require(role, value.get("backend"))
        ids = {row.get("id") for row in data.get("profiles", []) if isinstance(row, dict)}
        if any(key and key not in ids for key in read(self.root)["profiles"].values()):
            raise ValueError("请先在 Harness 管理中更换仍在使用此模型的默认连接")

    def validate_experiment(self, config) -> str | None:
        """Check the active roles and capture their shared JiuwenSwarm bin directory for host execution."""
        target = config.get("target") or {}
        legacy = config.get("agent") or {}
        backend = target.get("backend") or legacy.get("backend")
        if not backend:
            return None
        self.require("target", backend)
        selected = {backend}
        flow = config.get("orchestrator") or {}
        if (config.get("loop") or {}).get("max_attempts") == 0 or flow.get("use") == "evaluation":
            return self._swarm_bin(selected)
        optimize = (config.get("operators") or flow.get("operators") or {}).get("optimize") or {}
        if isinstance(optimize, dict):
            agent = (optimize.get("config") or {}).get("agent") or {}
            self.require("worker", agent.get("backend"))
            selected.add(agent.get("backend"))
        worker = self.core.models.worker_backend(config) or (legacy.get("worker") or {}).get("backend")
        self.require("worker", worker)
        selected.add(worker)
        return self._swarm_bin(selected)

    def _swarm_bin(self, selected):
        if "jiuwenswarm" not in selected:
            return None
        directory = read(self.root).get("planner_environment")
        if directory:
            binaries, _ = swarm_runtime(directory)
            return str(binaries)
        return None
