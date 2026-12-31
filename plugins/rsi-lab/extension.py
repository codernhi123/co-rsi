# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Application entry for the CO-RSI sidebar workbench.

JiuwenSwarm's extension loader imports this file inside the Gateway process and
calls ``register_extensions``. The workbench page talks to this adapter over the
host WebSocket, which forwards every ``/api/*`` call to the platform layer.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
from pathlib import Path
from typing import Any

from jiuwenswarm.extensions.sdk import (
    ApplicationPluginExtension,
    FrontendContribution,
)

PLUGIN_ID = "rsi-lab"
RPC_PREFIX = "plugin.rsi_lab."
ALLOWED_METHODS = ("GET", "POST")


class RsiLabApplicationPlugin(ApplicationPluginExtension):
    """Serve the CO-RSI page and bridge its requests to the CO-RSI platform."""

    plugin_id = PLUGIN_ID

    def __init__(self) -> None:
        self._channel: Any = None
        self._logger: Any = None
        self._enabled = True
        self._default_root = ""
        self._api: Any = None
        self._services: Any = None

    async def initialize(self, config: Any) -> None:
        """Load enablement and the default platform directory from ``config.yaml``."""
        self._logger = getattr(config, "logger", None)
        settings = self._load_config_from_yaml()
        self._enabled = settings.get("enabled", True) is not False
        self._default_root = str(settings.get("platform_root") or "").strip()

    async def shutdown(self) -> None:
        """Drop the channel handle; the platform layer holds no resources."""
        self._channel = None
        self._api = None
        self._services = None

    def is_enabled(self) -> bool:
        """Report whether the workbench page should stay reachable."""
        return self._enabled

    def frontend_contributions(self) -> tuple[FrontendContribution, ...]:
        """Expose the workbench as one sidebar entry declared in ``extension.yaml``."""
        contributions: list[FrontendContribution] = []
        for index, raw in enumerate(self.metadata.frontend):
            payload = dict(raw)
            contributions.append(
                FrontendContribution(
                    id=str(payload.get("id") or f"{PLUGIN_ID}-page"),
                    nav_key=str(payload.get("nav_key") or f"app:{PLUGIN_ID}"),
                    title=str(payload.get("title") or self.metadata.name or PLUGIN_ID),
                    title_i18n_key=str(payload.get("title_i18n_key") or ""),
                    render_mode=str(payload.get("render_mode") or "iframe"),
                    component=str(payload.get("component") or ""),
                    entrypoint=str(payload.get("entrypoint") or "index.html"),
                    position=int(payload.get("position", 100 + index)),
                )
            )
        return tuple(contributions)

    def bind_web_channel(self, channel: Any, services: Any) -> None:
        """Register the workbench RPC methods on the host WebSocket channel."""
        self._services = services
        self._channel = channel
        channel.register_method(RPC_PREFIX + "meta", self.handle_meta, local_only=True)
        channel.register_method(RPC_PREFIX + "http", self.handle_http, local_only=True)

    def _load_api(self) -> Any:
        if self._api is not None:
            return self._api
        root = self._get_extension_dir()
        if root is None:
            raise RuntimeError("无法定位 CO-RSI插件目录，请重新加载插件。")
        path = Path(root) / "tools" / "rsi_lab_api.py"
        name = "rsi_lab_api_" + hashlib.sha256(str(path).encode()).hexdigest()[:8]
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载 {path}")
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        self._api = loaded
        return loaded

    def _resolve_default_root(self) -> str:
        checkout_root = Path(__file__).resolve().parents[2]
        for candidate in (self._default_root, os.environ.get("CO_RSI_ROOT"), checkout_root):
            text = str(candidate or "").strip()
            if not text:
                continue
            path = Path(text).expanduser()
            if path.is_absolute() and (path / "corsi").is_dir():
                return str(path)
        return self._default_root

    async def handle_meta(self, ws: Any, req_id: Any, params: Any, session_id: Any) -> None:
        """Report the default platform directory and pipeline steps to the page."""
        del params, session_id
        try:
            api = self._load_api()
            payload = {
                "success": True,
                "plugin": PLUGIN_ID,
                "version": self.metadata.version,
                "default_root": self._resolve_default_root(),
                "steps": list(api.load_core().PIPELINE_STEPS),
                "capabilities": {
                    "assistant": True,
                    "dataset_agent": True,
                    "planners": {
                        "default": "jiuwenswarm",
                        "runtimes": [
                            {
                                "id": "jiuwenswarm",
                                "label": "JiuwenSwarm",
                                "available": True,
                                "version": self.metadata.version,
                                "reason": "",
                            }
                        ],
                    },
                },
            }
        except Exception as error:  # noqa: BLE001 - host RPC must never raise
            payload = self._failure(error)
        await self._respond(ws, req_id, payload)

    async def handle_http(self, ws: Any, req_id: Any, params: Any, session_id: Any) -> None:
        """Forward one page request to the platform layer off the event loop."""
        del session_id
        try:
            request = params if isinstance(params, dict) else {}
            method = str(request.get("method") or "GET").upper()
            path = str(request.get("path") or "")
            if method not in ALLOWED_METHODS:
                payload: dict[str, Any] = {
                    "success": False,
                    "code": "METHOD_INVALID",
                    "error": f"不支持的请求方法：{method}",
                }
            else:
                query = request.get("query") if isinstance(request.get("query"), dict) else {}
                body = request.get("body") if isinstance(request.get("body"), dict) else {}
                bind = (getattr(ws, "scope", None) or {}).get("server") or getattr(ws, "local_address", None)
                gateway_port = (
                    bind[1]
                    if isinstance(bind, (tuple, list)) and len(bind) >= 2 and isinstance(bind[1], int)
                    else 19000
                )
                api = self._load_api()
                native_agent = None
                action = body.get("action") or query.get("action")
                needs_native = (path == "/api/experiment-assistant" and action == "plan") or (
                    path == "/api/dataset-import" and action not in ("apply", "inspect")
                )
                if needs_native and method == "POST":
                    if self._services is None:
                        raise RuntimeError("Jiuwen SDK 服务尚未绑定")
                    user_id = self._channel.connection_user_id(ws) or None
                    native_agent = api.build_native_launcher(
                        self._services.require_agent_client(), asyncio.get_running_loop(), user_id
                    )
                identity = api.load_core().models.owner
                token = identity.set("workswarm:" + str(self._channel.connection_user_id(ws) or ""))
                try:
                    payload = await asyncio.to_thread(
                        api.dispatch,
                        method,
                        path,
                        query,
                        body,
                        default_root=self._resolve_default_root(),
                        gateway_port=gateway_port,
                        native_agent=native_agent,
                    )
                finally:
                    identity.reset(token)
        except Exception as error:  # noqa: BLE001 - host RPC must never raise
            payload = self._failure(error)
        await self._respond(ws, req_id, payload)

    def _failure(self, error: Exception) -> dict[str, Any]:
        if self._logger is not None:
            self._logger.warning("CO-RSI request failed: %s", type(error).__name__)
        return {
            "success": False,
            "code": getattr(error, "code", "RSI_LAB_UNAVAILABLE"),
            "error": str(error) or error.__class__.__name__,
        }

    async def _respond(self, ws: Any, req_id: Any, payload: dict[str, Any]) -> None:
        if self._channel is None:
            return
        await self._channel.send_response(ws, req_id, ok=True, payload=payload)


async def register_extensions(registry: Any) -> list[RsiLabApplicationPlugin]:
    """Create and register the workbench plugin with the host registry."""
    plugin = RsiLabApplicationPlugin()
    registry.register_application_plugin(plugin)
    return [plugin]
