# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pre-launch static SpawnSpec assembly and fail-closed candidate binary overrides."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from corsi.contracts.acp import SpawnSpec


def build_acp_spawn_spec(
    backend: str,
    *,
    home_dir: Path,
    model_env: Mapping[str, str] | None = None,
    candidate_binary: Path | None = None,
    adapter_command: Sequence[str] = (),
    gateway_url: str | None = None,
) -> SpawnSpec:
    """Prepare isolated HOME config and SpawnSpec before launching an ACP Harness.

    When ``candidate_binary`` is supplied (source-evolution runs), verifies the
    binary exists and explicitly binds it in the environment—failing closed
    instead of falling back to a global binary on ``PATH``.
    """
    isolated_home = Path(home_dir).resolve()
    isolated_home.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {}
    if model_env:
        env.update({str(k): str(v) for k, v in model_env.items()})
    # Always guarantee HOME is present and bound to the isolated home directory.
    # Some ACP CLIs (e.g. jiuwenswarm-acp) exit silently on initialize if HOME is unset.
    env["HOME"] = str(isolated_home)

    if candidate_binary is not None:
        resolved_bin = Path(candidate_binary).resolve()
        if not resolved_bin.is_file() or not os.access(resolved_bin, os.X_OK):
            raise FileNotFoundError(
                f"Candidate binary missing or not executable for backend {backend!r}: {resolved_bin} "
                "(refusing PATH fallback)"
            )
        env["CORSI_CANDIDATE_BINARY"] = str(resolved_bin)
        base_path = env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
        env["PATH"] = f"{resolved_bin.parent}:{base_path}"

    if backend.startswith("liteagent"):
        command = tuple(adapter_command) if adapter_command else ("corsi", "liteagent-acp")
    elif backend.startswith("codex"):
        codex_dir = isolated_home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "config.toml").write_text(
            'sandbox_mode = "danger-full-access"\n',
            encoding="utf-8",
        )
        command = tuple(adapter_command) if adapter_command else ("codex-acp",)
    elif backend.startswith("claude"):
        claude_dir = isolated_home / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
        (claude_dir / "settings.json").write_text(
            json.dumps({"disableNonessentialTraffic": True}),
            encoding="utf-8",
        )
        if not env.get("ANTHROPIC_API_KEY") and not env.get("ANTHROPIC_AUTH_TOKEN") and env.get("OPENAI_API_KEY"):
            env["ANTHROPIC_API_KEY"] = env["OPENAI_API_KEY"]
        if not env.get("ANTHROPIC_BASE_URL") and env.get("OPENAI_BASE_URL"):
            env["ANTHROPIC_BASE_URL"] = env["OPENAI_BASE_URL"].rstrip("/").removesuffix("/v1")
        if not env.get("ANTHROPIC_MODEL"):
            fallback_model = env.get("OPENAI_MODEL") or env.get("MODEL_NAME")
            if fallback_model:
                env["ANTHROPIC_MODEL"] = fallback_model
        env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        env.setdefault("DISABLE_AUTOUPDATER", "1")
        command = tuple(adapter_command) if adapter_command else ("claude-agent-acp",)
    elif backend.startswith("dsh"):
        command = tuple(adapter_command) if adapter_command else ("dsh", "--profile", "acp")
    elif backend.startswith("pi"):
        command = tuple(adapter_command) if adapter_command else ("pi-acp",)
    elif backend.startswith("jiuwenswarm"):
        if adapter_command:
            command = tuple(adapter_command)
        elif gateway_url:
            command = ("jiuwenswarm-acp", "--gateway-url", gateway_url)
        else:
            command = ("jiuwenswarm-acp",)
    else:
        command = tuple(adapter_command) if adapter_command else (f"{backend}-acp",)

    return SpawnSpec(command=command, env=env, cwd=isolated_home)
