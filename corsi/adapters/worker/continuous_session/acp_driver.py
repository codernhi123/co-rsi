# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified ACP continuous session driver replacing legacy Process CLI drivers."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, write_json
from corsi.substrate.process.pythonpath import filtered_pythonpath_value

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
        pythonpath = filtered_pythonpath_value()
        if pythonpath:
            model_env.setdefault("PYTHONPATH", pythonpath)
        return model_env

    @staticmethod
    def _write_receipt(turn: Mapping[str, Any], **values: Any) -> None:
        receipt_path = turn.get("receipt_path")
        if not receipt_path:
            return
        identity = {key: turn[key] for key in TURN_IDENTITY if key in turn}
        write_json(Path(receipt_path), dict(identity, **values))

    def run_turn(
        self,
        turn: dict[str, Any],
        workspace: Path,
        prompt_file: Path,
        state_dir: Path,
        *,
        mcp_servers: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        from corsi.adapters.worker.agent import _run_sync

        return _run_sync(self.arun_turn(turn, workspace, prompt_file, state_dir, mcp_servers=mcp_servers))

    async def arun_turn(
        self,
        turn: dict[str, Any],
        workspace: Path,
        prompt_file: Path,
        state_dir: Path,
        *,
        mcp_servers: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        self.capabilities.validate_policy(turn.get("history_policy", "best_effort"))
        cfg = self.normalize_config(turn.get("driver", {}))
        prompt_text = Path(prompt_file).read_text(encoding="utf-8")
        previous_session_id = turn.get("previous_session_id")
        model_env = self._build_model_env(cfg, turn)
        extra_env = {
            name: os.environ[name]
            for name in cfg.get("env_names", ())
            if isinstance(name, str) and name in os.environ
        }
        adapter_command = tuple(cfg["adapter_command"] or ())
        candidate_binary = Path(cfg["candidate_binary"]) if cfg["candidate_binary"] else None
        llm_config: dict[str, Any] = {"timeout": cfg["timeout"]}
        if extra_env:
            llm_config["extra_env"] = extra_env
        if "OPENAI_API_KEY" in model_env:
            llm_config["api_key"] = model_env["OPENAI_API_KEY"]
        if "OPENAI_BASE_URL" in model_env:
            llm_config["base_url"] = model_env["OPENAI_BASE_URL"]
        if "OPENAI_MODEL" in model_env:
            llm_config["model_name"] = model_env["OPENAI_MODEL"]
        if "PYTHONPATH" in model_env:
            llm_config["pythonpath"] = model_env["PYTHONPATH"]

        from corsi.adapters.worker.agent import ACPWorker

        with ExitStack() as stack:
            raw_turn_dir = turn.get("directory")
            if raw_turn_dir:
                home_dir = Path(raw_turn_dir) / "home"
            elif state_dir is not None:
                home_dir = Path(state_dir) / "acp-home"
            else:
                home_dir = Path(stack.enter_context(TemporaryDirectory(prefix="corsi-acp-home-")))
            home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

            worker = ACPWorker(
                self.backend,
                llm_config,
                adapter_command=adapter_command,
                candidate_binary=candidate_binary,
                home_dir=home_dir,
                max_turns=cfg["max_turns"],
                gateway_url=cfg["gateway_url"],
                session_mode="continuous",
                mcp_servers=mcp_servers,
            )
            turn_result = await worker.aedit_staged(
                Path(workspace).resolve(),
                prompt_text,
                resume_session_id=previous_session_id,
                previous_safe_to_resume=True,
                timeout_sec=cfg["timeout"],
            )
        provider_name = turn_result.runtime_provider
        if turn_result.error is not None:
            self._write_receipt(
                turn,
                status="failed",
                dispatched=turn_result.dispatched,
                safe_to_resume=False,
                native_session_id=turn_result.native_session_id or previous_session_id,
                resumed=bool(previous_session_id),
                error=turn_result.error,
                lifecycle=[{"runtime_provider": provider_name, "closed": True}],
            )
            raise RuntimeError(turn_result.error)

        self._write_receipt(
            turn,
            status="completed",
            dispatched=True,
            safe_to_resume=bool(turn_result.safe_to_resume),
            native_session_id=turn_result.native_session_id,
            resumed=bool(previous_session_id),
            usage=turn_result.reported_usage,
            history_evidence={"transport": "acp", "stop_reason": turn_result.stop_reason},
            lifecycle=[{"runtime_provider": provider_name, "closed": True}],
        )
        return {
            "status": "completed",
            "native_session_id": turn_result.native_session_id,
            "answer": turn_result.output_text,
        }


SESSION_DRIVER = AcpSessionDriver.__name__
