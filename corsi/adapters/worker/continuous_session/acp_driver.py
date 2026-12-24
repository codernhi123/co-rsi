# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified ACP continuous session driver replacing legacy Process CLI drivers."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, write_json

_DEFAULT_TIMEOUT = 900.0
_DEFAULT_MAX_TURNS = 30
_DEFAULT_DRIVER_CONFIG: dict[str, Any] = {
    "api_key_env": "OPENAI_API_KEY",
    "base_url_env": "OPENAI_BASE_URL",
    "model_env": "MODEL_NAME",
    "timeout": _DEFAULT_TIMEOUT,
    "max_turns": _DEFAULT_MAX_TURNS,
    "env_names": [],
    "gateway_url": None,
    "adapter_command": None,
    "candidate_binary": None,
}


def _validate_gateway_url(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("gateway_url must be a non-empty ws:// or wss:// URL")
    cleaned = value.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise ValueError(f"gateway_url must use ws:// or wss:// scheme, got {value!r}")
    return cleaned


def _validate_adapter_command(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("adapter_command must be a non-empty list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ValueError("adapter_command entries must be non-empty NUL-free strings")
        result.append(item)
    return result


class AcpSessionDriver(SessionDriver):
    """SessionDriver backed by unified ACPTransport and RuntimeProviders."""

    capabilities = DriverCapabilities(
        native_resume=True,
        observable_model_messages=False,
        compaction_control=False,
        isolated_workspace=True,
    )

    def __init__(self, backend: str = "jiuwenswarm") -> None:
        self.backend = backend

    @staticmethod
    def normalize_config(config: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(config, Mapping):
            raise ValueError("Invalid ACP session driver config")
        unknown = set(config) - _DEFAULT_DRIVER_CONFIG.keys()
        if unknown:
            raise ValueError(f"Invalid ACP session driver fields: {sorted(unknown)}")
        result: dict[str, Any] = dict(_DEFAULT_DRIVER_CONFIG)
        result.update(config)

        for key in ("api_key_env", "base_url_env", "model_env"):
            value = result.get(key)
            if not isinstance(value, str) or not value.isidentifier():
                raise ValueError(f"{key} accepts an environment variable name, not a value")

        timeout = result.get("timeout")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive duration")
        result["timeout"] = float(timeout)

        max_turns = result.get("max_turns")
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer or None")

        result["gateway_url"] = _validate_gateway_url(result.get("gateway_url"))
        result["adapter_command"] = _validate_adapter_command(result.get("adapter_command"))

        candidate_binary = result.get("candidate_binary")
        if candidate_binary is not None:
            if not isinstance(candidate_binary, str) or not candidate_binary.strip() or "\x00" in candidate_binary:
                raise ValueError("candidate_binary must be a non-empty NUL-free string")

        names = result.get("env_names")
        if not isinstance(names, list) or any(not isinstance(name, str) or not name.isidentifier() for name in names):
            raise ValueError("env_names accepts environment variable names only")
        result["env_names"] = sorted(
            set(names + [result.get("api_key_env"), result.get("base_url_env"), result.get("model_env")])
        )
        return result

    @staticmethod
    def _build_model_env(cfg: Mapping[str, Any], turn: Mapping[str, Any]) -> dict[str, str]:
        model_env: dict[str, str] = {}
        for dst, key_name in (
            ("OPENAI_API_KEY", "api_key_env"),
            ("OPENAI_BASE_URL", "base_url_env"),
            ("OPENAI_MODEL", "model_env"),
        ):
            env_key = cfg.get(key_name)
            val = os.environ.get(env_key) if env_key else None
            if val:
                model_env[dst] = val
        turn_model = turn.get("model")
        if isinstance(turn_model, str) and turn_model.strip() and "OPENAI_MODEL" not in model_env:
            model_env["OPENAI_MODEL"] = turn_model.strip()
        pythonpath = os.environ.get("PYTHONPATH")
        if pythonpath:
            model_env.setdefault("PYTHONPATH", pythonpath)
        return model_env

    def _select_provider(
        self,
        cfg: Mapping[str, Any],
        *,
        home_dir: Path,
        model_env: Mapping[str, str],
        adapter_command: tuple[str, ...],
        candidate_binary: Path | None,
    ) -> tuple[Any, str]:
        from corsi.harness.registry import HARNESSES

        entry = HARNESSES.get(self.backend)
        provider_kind = entry.runtime_provider if entry is not None else "direct_cli"
        gateway_url = cfg["gateway_url"]
        if gateway_url:
            from corsi.harness.runtime.jiuwenswarm import RemoteGatewayRuntimeProvider

            return (
                RemoteGatewayRuntimeProvider(
                    gateway_url,
                    backend=self.backend,
                    home_dir=home_dir,
                    model_env=model_env or None,
                    adapter_command=adapter_command,
                ),
                "remote_gateway",
            )
        if provider_kind == "jiuwenswarm" and not adapter_command:
            from corsi.harness.runtime.jiuwenswarm import JiuwenSwarmRuntimeProvider

            return (
                JiuwenSwarmRuntimeProvider(
                    backend=self.backend,
                    home_dir=home_dir,
                    model_env=model_env or None,
                ),
                "jiuwenswarm",
            )
        from corsi.harness.runtime.direct_cli import DirectCliRuntimeProvider

        return (
            DirectCliRuntimeProvider(
                self.backend,
                home_dir=home_dir,
                candidate_binary=candidate_binary,
                adapter_command=adapter_command,
                model_env=model_env or None,
            ),
            "direct_cli",
        )

    @staticmethod
    def _write_receipt(turn: Mapping[str, Any], **values: Any) -> None:
        receipt_path = turn.get("receipt_path")
        if not receipt_path:
            return
        identity = {key: turn[key] for key in TURN_IDENTITY if key in turn}
        write_json(Path(receipt_path), dict(identity, **values))

    def run_turn(self, turn: dict[str, Any], workspace: Path, prompt_file: Path, state_dir: Path) -> dict[str, Any]:
        return asyncio.run(self.arun_turn(turn, workspace, prompt_file, state_dir))

    async def arun_turn(
        self, turn: dict[str, Any], workspace: Path, prompt_file: Path, state_dir: Path
    ) -> dict[str, Any]:
        del state_dir
        self.capabilities.validate_policy(turn.get("history_policy", "best_effort"))
        cfg = self.normalize_config(turn.get("driver", {}))
        prompt_text = Path(prompt_file).read_text(encoding="utf-8")
        previous_session_id = turn.get("previous_session_id")
        turn_dir = Path(turn.get("directory") or workspace)
        home_dir = turn_dir / "home"
        home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        model_env = self._build_model_env(cfg, turn)
        adapter_command = tuple(cfg["adapter_command"] or ())
        candidate_binary = Path(cfg["candidate_binary"]) if cfg["candidate_binary"] else None
        provider, provider_name = self._select_provider(
            cfg,
            home_dir=home_dir,
            model_env=model_env,
            adapter_command=adapter_command,
            candidate_binary=candidate_binary,
        )

        from corsi.harness.transport import ACPTransport
        from corsi.substrate.acp import AllowAllPermissionHandler

        transport = ACPTransport(session_mode="continuous", max_turns=cfg["max_turns"])
        runtime_handle = None
        session = None
        dispatched = False
        try:
            runtime_handle = await provider.start(
                working_dir=Path(workspace).resolve(),
                home_dir=home_dir,
                model_env=model_env or None,
                candidate_binary=candidate_binary,
                adapter_command=adapter_command,
            )
            session = await transport.open_session(
                runtime_handle.spawn_spec,
                cwd=Path(workspace).resolve(),
                permission_handler=AllowAllPermissionHandler(),
                resume_session_id=previous_session_id,
                previous_safe_to_resume=True,
            )
            if previous_session_id and session.session_id != previous_session_id:
                raise RuntimeError(
                    f"ACP peer did not resume session {previous_session_id!r} "
                    f"(got {session.session_id!r}; loadSession may be unsupported)"
                )
            dispatched = True
            turn_result = await session.prompt(prompt_text, timeout_sec=cfg["timeout"])
            if turn_result.stop_reason not in ("end_turn", "max_turns"):
                raise RuntimeError(f"ACP continuous turn failed with stop_reason={turn_result.stop_reason!r}")
        except BaseException as exc:
            self._write_receipt(
                turn,
                status="failed",
                dispatched=dispatched,
                safe_to_resume=False,
                native_session_id=session.session_id if session is not None else previous_session_id,
                resumed=bool(previous_session_id),
                error=str(exc),
                lifecycle=[{"runtime_provider": provider_name, "closed": True}],
            )
            raise
        finally:
            if session is not None:
                await session.close()
            if runtime_handle is not None:
                await provider.stop(runtime_handle)

        self._write_receipt(
            turn,
            status="completed",
            dispatched=True,
            safe_to_resume=bool(session.safe_to_resume),
            native_session_id=session.session_id,
            resumed=bool(previous_session_id),
            usage=turn_result.reported_usage,
            history_evidence={"transport": "acp", "stop_reason": turn_result.stop_reason},
            lifecycle=[{"runtime_provider": provider_name, "closed": True}],
        )
        return {
            "status": "completed",
            "native_session_id": session.session_id,
            "answer": turn_result.output_text,
        }


SESSION_DRIVER = AcpSessionDriver.__name__
