# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated, tool-free JiuwenSwarm planning adapter for RSI Lab."""

from __future__ import annotations

import importlib
import importlib.resources
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_TIMEOUT_SECONDS = 180.0
AGENT_MODE = "agent.code.normal"
AGENT_NAME = "corsi_planner"
AGENT_INSTRUCTIONS = (
    "你是 Co-RSI 实验规划器。当前会话已禁用全部本地文件、终端、网络与子智能体工具。"
    "只根据输入文本中的技能说明、模板清单、历史方案与用户需求进行规划，不调用任何工具。"
    "先用 1～3 句简洁自然的中文说明你的理解与方案选择（或提出一个简短澄清问题），"
    "然后在回复末尾附上一个 ```json ... ``` 代码块，代码块内只放一个 JSON 对象。"
)
REQUIRED_MODULES = (
    "yaml",
    "openjiuwen.core.common.logging.log_config",
    "jiuwenswarm",
    "jiuwenswarm.channels.process_cli.machine",
    "jiuwenswarm.channels.process_cli.machine_entry",
    "jiuwenswarm.channels.process_cli.protocol",
    "jiuwenswarm.common.config",
    "jiuwenswarm.runtime",
)
DENIED_TOOLS = (
    "bash",
    "powershell",
    "mcp_exec_command",
    "create_terminal",
    "write",
    "write_file",
    "edit_file",
    "search_replace",
    "read_file",
    "read_pdf",
    "list_files",
    "glob",
    "grep",
    "ask_user",
    "acp_chat",
    "send_file_to_user",
    "web_free_search",
    "web_fetch_webpage",
    "web_paid_search",
    "mcp_free_search",
    "mcp_paid_search",
    "mcp_fetch_webpage",
    "write_memory",
    "edit_memory",
    "read_memory",
    "memory_search",
    "memory_get",
    "coding_memory_write",
    "coding_memory_edit",
    "coding_memory_read",
    "ltm_search",
    "ltm_search_summary",
    "mem0_profile",
    "mem0_search",
    "mem0_conclude",
    "viking_search",
    "viking_read",
    "viking_browse",
    "viking_remember",
    "viking_add_resource",
    "cron_list_jobs",
    "cron_get_job",
    "cron_create_job",
    "cron_update_job",
    "cron_delete_job",
    "cron_toggle_job",
    "cron_preview_job",
    "heartbeat_list_jobs",
    "heartbeat_get_job",
    "heartbeat_create_job",
    "heartbeat_update_job",
    "heartbeat_delete_job",
    "heartbeat_toggle_job",
    "heartbeat_preview_job",
    "heartbeat_run_now",
    "heartbeat_cancel_run",
)
INHERITED_ENV_PREFIXES = ("JIUWENSWARM_", "OPENJIUWEN_", "CORSI_JIUWEN_")
INHERITED_ENV_KEYS = (
    "API_KEY",
    "BASE_URL",
    "MODEL_NAME",
    "MODEL_PROVIDER",
    "OPENAI_API_KEY",
    "EMBED_API_KEY",
    "EMBED_API_BASE",
    "EMBED_MODEL",
    "TASK_MEMORY_API_KEY",
    "TASK_MEMORY_API_BASE",
    "TASK_MEMORY_LLM_MODEL",
    "TASK_MEMORY_EMBED_MODEL",
)
EVENT_PROGRESS_MESSAGES = {
    "run.started": "JiuwenSwarm · 已启动隔离规划会话",
    "chat.llm_call_start": "JiuwenSwarm · 正在调用模型规划",
    "chat.final": "JiuwenSwarm · 已生成候选方案",
}


def _template_config_text() -> str | None:
    try:
        resource = importlib.resources.files("jiuwenswarm.resources").joinpath("config.yaml")
        if resource.is_file():
            return resource.read_text(encoding="utf-8")
    except (ImportError, OSError, AttributeError):
        return None
    return None


def available() -> bool:
    """Return True only when a compatible JiuwenSwarm SDK and protocol contract are installed."""
    for module_name in REQUIRED_MODULES:
        try:
            if importlib.util.find_spec(module_name) is None:
                return False
        except (ImportError, ValueError):
            return False
    if _template_config_text() is None:
        return False
    try:
        protocol = importlib.import_module("jiuwenswarm.channels.process_cli.protocol")
        agent_spec_cls = protocol.AgentSpec
        run_input_cls = protocol.OneShotRunInput
        workspace_spec_cls = protocol.WorkspaceSpec
        single_mode_cls = protocol.SingleAgentMode
        if single_mode_cls.CODE_NORMAL.value != AGENT_MODE:
            return False
        agent = agent_spec_cls(name=AGENT_NAME, instructions="plan", tools=(), skills=(), max_iterations=1)
        run_input_cls(
            input="ping",
            mode=AGENT_MODE,
            agent=agent,
            skills=(),
            mcp=(),
            permissions={"tools": {"bash": "deny"}},
            workspace=workspace_spec_cls(cwd=".", project_dir="."),
            max_turns=1,
            timeout_seconds=10.0,
        )
    except Exception:
        return False
    return True


def _redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _validate_inputs(
    *,
    workspace: Path,
    prompt: str,
    model: str,
    base_url: str,
    api_key: str,
    progress: Callable[[str], None],
    timeout_seconds: float,
) -> tuple[Path, str, str, str, str]:
    if not callable(progress):
        raise TypeError("progress 必须是可调用对象。")
    if not isinstance(workspace, (Path, str)):
        raise TypeError("workspace 必须是路径。")
    ws_path = Path(workspace)
    if ws_path.is_symlink():
        raise ValueError("规划工作区不能是符号链接。")
    resolved_ws = ws_path.resolve(strict=True)
    if not resolved_ws.is_dir():
        raise ValueError("规划工作区必须是已存在的目录。")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("规划提示词不能为空。")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("模型名称不能为空。")
    if "\r" in model or "\n" in model or "\x00" in model:
        raise ValueError("模型名称包含非法控制字符。")
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("模型 API 地址不能为空。")
    cleaned_url = base_url.strip()
    parsed = urlsplit(cleaned_url)
    invalid_scheme = parsed.scheme not in ("http", "https") or not parsed.hostname
    invalid_auth = parsed.username is not None or parsed.password is not None or parsed.port == 0
    invalid_extra = bool(parsed.query or parsed.fragment or any(ch.isspace() for ch in cleaned_url))
    if invalid_scheme or invalid_auth or invalid_extra:
        raise ValueError("模型 API 地址无效，必须是无认证信息的 HTTP(S) 基础地址。")
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("模型密钥不能为空。")
    if "\r" in api_key or "\n" in api_key or "\x00" in api_key:
        raise ValueError("模型密钥包含非法控制字符。")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise TypeError("timeout_seconds 必须是数字。")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds 必须大于 0。")
    return resolved_ws, prompt, model.strip(), cleaned_url, api_key.strip()


def _build_isolated_config(raw_template: str, *, timeout_seconds: float) -> str:
    yaml = importlib.import_module("yaml")
    config = yaml.safe_load(raw_template)
    if not isinstance(config, dict):
        raise RuntimeError("JiuwenSwarm 默认配置模板格式无效。")

    model_timeout = max(5.0, float(timeout_seconds))
    config["preferred_language"] = "zh"
    config["progressive_tool_enabled"] = False
    config["auto_memory_enabled"] = False
    config["tools"] = []
    config["mcp"] = {"servers": []}
    config["hooks"] = {"disable_all_hooks": True}
    config["models"] = {
        "defaults": [
            {
                "model_id": AGENT_NAME,
                "is_default": True,
                "model_client_config": {
                    "api_key": "${CORSI_SWARM_API_KEY}",
                    "api_base": "${CORSI_SWARM_BASE_URL}",
                    "model_name": "${CORSI_SWARM_MODEL}",
                    "client_provider": "OpenAI",
                    "timeout": model_timeout,
                    "stream_first_chunk_timeout": model_timeout * 0.9,
                    "stream_idle_timeout": model_timeout * 0.8,
                    "verify_ssl": True,
                },
                "model_config_obj": {},
            }
        ],
        "groups": [],
    }

    for section in ("setup_guide", "auto_recap", "a2ui", "a4p", "rsi", "task_memory", "updater"):
        sub = config.get(section)
        if isinstance(sub, dict):
            sub["enabled"] = False
    for section in ("team_observability", "agent_observability", "trajectory_ui"):
        sub = config.get(section)
        if isinstance(sub, dict):
            sub["enabled"] = False

    symphony = config.get("symphony")
    if isinstance(symphony, dict):
        symphony["enabled"] = False
        evo = symphony.get("evolution")
        if isinstance(evo, dict) and isinstance(evo.get("flow"), dict):
            evo["flow"]["enabled"] = False
        retrieval = symphony.get("skill_retrieval")
        if isinstance(retrieval, dict):
            retrieval["enabled"] = False

    react = config.get("react")
    if isinstance(react, dict):
        react["enable_task_loop"] = False
        react["enable_read_image_multimodal"] = False
        react["max_iterations"] = 1
        react["skill_mode"] = "none"
        if isinstance(react.get("evolution"), dict):
            react["evolution"]["skill_evolution"] = False
        if isinstance(react.get("ttse"), dict):
            react["ttse"].update(enabled=False, evolve_enabled=False, dream_enabled=False)
        if isinstance(react.get("subagent_runtime"), dict):
            react["subagent_runtime"]["enabled"] = False
        subagents = react.get("subagents")
        if isinstance(subagents, dict):
            react["subagents"] = {name: {"enabled": False} for name in subagents}
        ctx_cfg = react.get("context_engine_config")
        if isinstance(ctx_cfg, dict):
            ctx_cfg["enable_reload"] = False

    memory = config.get("memory")
    if isinstance(memory, dict):
        memory["engine"] = "none"
        ext = memory.get("external")
        if isinstance(ext, dict):
            ext["provider"] = ""
        forbidden = memory.get("forbidden_memory_definition")
        if isinstance(forbidden, dict):
            forbidden["enabled"] = True

    modes = config.get("modes")
    if isinstance(modes, dict):
        for mode_key in ("agent", "code"):
            mode_cfg = modes.get(mode_key)
            if not isinstance(mode_cfg, dict):
                continue
            if isinstance(mode_cfg.get("memory"), dict):
                mode_cfg["memory"]["enabled"] = False
            mode_cfg["tools"] = []
            mode_cfg["rails"] = []

    config["permissions"] = {
        "enabled": True,
        "schema": "tiered_policy",
        "permission_mode": "strict",
        "package_builtin_rules": True,
        "shell_guard": {"unknown_structure": True, "interpreter_sink": True},
        "mode": "manual",
        "defaults": {"*": "deny"},
        "tools": {name: "deny" for name in DENIED_TOOLS},
        "rules": [],
        "file_guard": {
            "enabled": True,
            "defaults": {"read": "deny", "write": "deny", "exec": "deny"},
            "workspace": {"read": "deny", "write": "deny", "exec": "deny"},
            "paths": [],
        },
        "external_directory": {"*": "deny"},
    }
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False)


def _prepare_runtime_env(
    *,
    workspace: Path,
    model: str,
    base_url: str,
    api_key: str,
    timeout_seconds: float,
) -> tuple[Path, Path, dict[str, str]]:
    template_text = _template_config_text()
    if template_text is None:
        raise RuntimeError("JiuwenSwarm 默认配置模板不存在。")

    runtime_dir = workspace / ".jiuwenswarm" / f"run-{uuid.uuid4().hex[:12]}"
    data_dir = runtime_dir / "data"
    config_dir = data_dir / "config"
    log_dir = runtime_dir / "logs"
    sandbox_ws = runtime_dir / "ws"
    (data_dir / "agent" / "workspace").mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    sandbox_ws.mkdir(parents=True, exist_ok=True)

    (config_dir / ".env").write_text("", encoding="utf-8")
    (config_dir / "config.yaml").write_text(
        _build_isolated_config(template_text, timeout_seconds=timeout_seconds),
        encoding="utf-8",
    )

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(INHERITED_ENV_PREFIXES) and key not in INHERITED_ENV_KEYS
    }
    env.update(
        {
            "JIUWENSWARM_DATA_DIR": str(data_dir),
            "JIUWENSWARM_CONFIG_DIR": str(config_dir),
            "JIUWENSWARM_HOME": str(runtime_dir),
            "OPENJIUWEN_RUNTIME_LOG_DIR": str(log_dir),
            "OPENJIUWEN_RUNTIME_LOG_FILE": str(log_dir / "runtime.log"),
            "CORSI_SWARM_LOG_DIR": str(log_dir),
            "CORSI_SWARM_API_KEY": api_key,
            "CORSI_SWARM_BASE_URL": base_url,
            "CORSI_SWARM_MODEL": model,
            # Running this file directly would otherwise shadow stdlib http
            # with Lab's sibling http.py during SDK bootstrap.
            "PYTHONSAFEPATH": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return runtime_dir, sandbox_ws, env


def _build_run_request(
    *,
    prompt: str,
    model: str,
    sandbox_ws: Path,
    timeout_seconds: float,
) -> dict[str, Any]:
    return {
        "schema_version": "0.1",
        "type": "run",
        "request_id": uuid.uuid4().hex,
        "input": prompt,
        "mode": AGENT_MODE,
        "model": model,
        "skills": [],
        "mcp": [],
        "agent": {
            "name": AGENT_NAME,
            "instructions": AGENT_INSTRUCTIONS,
            "tools": [],
            "skills": [],
            "max_iterations": 1,
        },
        "permissions": {"tools": {name: "deny" for name in DENIED_TOOLS}},
        "workspace": {
            "cwd": str(sandbox_ws),
            "project_dir": str(sandbox_ws),
            "trusted_dirs": [],
        },
        "max_turns": 1,
        "timeout_seconds": float(timeout_seconds),
    }


def _extract_event_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("delta", "content", "text", "message", "answer"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _assemble_answer(deltas: str, final: str) -> str:
    if final and final.startswith(deltas):
        return final
    if final and final not in deltas:
        return deltas + final
    return deltas or final


def _drain_stderr(stream: Any, chunks: list[str]) -> None:
    try:
        for line in stream:
            chunks.append(line)
            if len(chunks) > 200:
                del chunks[:100]
    except (OSError, ValueError):
        return


def _terminate_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return


def _extract_reasoning_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _emit_swarm_event(on_event: Callable[[dict[str, Any]], None] | None, payload: dict[str, Any]) -> None:
    if on_event is not None:
        on_event(payload)


def _run_subprocess(
    *,
    runtime_dir: Path,
    env: dict[str, str],
    request_json: str,
    timeout_seconds: float,
    progress: Callable[[str], None],
    api_key: str,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[int, dict[str, Any] | None, str, str]:
    worker_script = str(Path(__file__).resolve())
    # Keep the venv interpreter path: resolving its symlink loses the SDK on Unix.
    python_bin = sys.executable
    process = subprocess.Popen(
        [python_bin, "-B", worker_script],
        cwd=str(runtime_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stderr_chunks: list[str] = []
    stderr_thread = threading.Thread(
        target=_drain_stderr,
        args=(process.stderr, stderr_chunks),
        daemon=True,
    )
    stderr_thread.start()

    timed_out = False

    def mark_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _terminate_process(process)

    deadline = time.monotonic() + float(timeout_seconds) + 15.0
    hard_timer = threading.Timer(float(timeout_seconds) + 15.0, mark_timeout)
    hard_timer.daemon = True
    hard_timer.start()

    terminal_result: dict[str, Any] | None = None
    deltas: list[str] = []
    final_text = ""
    emitted_events: set[str] = set()
    try:
        if process.stdin is not None:
            try:
                process.stdin.write(request_json)
                process.stdin.close()
            except BrokenPipeError:
                pass
        if process.stdout is not None:
            for raw_line in process.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                record_type = record.get("type")
                if record_type == "event":
                    event_type = str(record.get("event_type") or "")
                    payload = record.get("payload")
                    if event_type in EVENT_PROGRESS_MESSAGES and event_type not in emitted_events:
                        emitted_events.add(event_type)
                        msg = EVENT_PROGRESS_MESSAGES.get(event_type, "")
                        progress(msg)
                        if event_type == "run.started":
                            _emit_swarm_event(
                                on_event,
                                {"type": "step", "id": "swarm-run", "kind": "model", "label": msg, "status": "done"},
                            )
                        elif event_type == "chat.llm_call_start":
                            _emit_swarm_event(
                                on_event,
                                {"type": "step", "id": "swarm-llm", "kind": "model", "label": msg, "status": "running"},
                            )
                        elif event_type == "chat.final":
                            _emit_swarm_event(
                                on_event,
                                {
                                    "type": "step",
                                    "id": "swarm-llm",
                                    "kind": "model",
                                    "label": EVENT_PROGRESS_MESSAGES.get("chat.llm_call_start", msg),
                                    "status": "done",
                                },
                            )
                    reasoning_text = _extract_reasoning_text(payload)
                    if reasoning_text:
                        _emit_swarm_event(on_event, {"type": "reasoning", "delta": _redact(reasoning_text, api_key)})
                    text = _extract_event_text(payload)
                    if event_type in ("chat.reasoning_delta", "chat.thinking_delta", "reasoning.delta") and text:
                        _emit_swarm_event(on_event, {"type": "reasoning", "delta": _redact(text, api_key)})
                    elif event_type == "chat.delta" and text:
                        deltas.append(text)
                        _emit_swarm_event(on_event, {"type": "text", "delta": _redact(text, api_key)})
                    elif event_type == "chat.final" and text:
                        final_text = text
                        if not deltas:
                            _emit_swarm_event(on_event, {"type": "text", "delta": _redact(text, api_key)})
                elif record_type == "result":
                    terminal_result = record
                    if "chat.llm_call_start" in emitted_events and "chat.final" not in emitted_events:
                        emitted_events.add("chat.final")
                        _emit_swarm_event(
                            on_event,
                            {
                                "type": "step",
                                "id": "swarm-llm",
                                "kind": "model",
                                "label": EVENT_PROGRESS_MESSAGES.get("chat.llm_call_start", "正在调用模型规划"),
                                "status": "done" if record.get("status") == "completed" else "error",
                            },
                        )
        remaining = max(1.0, deadline - time.monotonic())
        return_code = process.wait(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        _terminate_process(process)
        raise TimeoutError("JiuwenSwarm 规划进程超时。") from exc
    finally:
        hard_timer.cancel()
        _terminate_process(process)
        stderr_thread.join(timeout=1.0)

    if timed_out:
        raise TimeoutError("JiuwenSwarm 规划进程超时。")
    fallback = _assemble_answer("".join(deltas), final_text)
    stderr_tail = _redact("".join(stderr_chunks)[-2000:], api_key)
    return return_code, terminal_result, fallback, stderr_tail


def plan(
    *,
    workspace: Path,
    prompt: str,
    model: str,
    base_url: str,
    api_key: str,
    progress: Callable[[str], None],
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """Run one isolated, tool-free JiuwenSwarm planning turn in a child process."""
    if not available():
        raise RuntimeError("JiuwenSwarm SDK 不可用或版本不兼容，请检查运行时依赖。")

    resolved_ws, clean_prompt, clean_model, clean_url, clean_key = _validate_inputs(
        workspace=workspace,
        prompt=prompt,
        model=model,
        base_url=base_url,
        api_key=api_key,
        progress=progress,
        timeout_seconds=timeout_seconds,
    )
    init_msg = "JiuwenSwarm · 初始化隔离规划环境"
    progress(init_msg)
    _emit_swarm_event(
        on_event,
        {"type": "step", "id": "swarm-init", "kind": "model", "label": init_msg, "status": "running"},
    )
    # The SDK appends long per-session paths. On Windows a nested Lab task can
    # exceed MAX_PATH before the first turn. Only disposable SDK state goes here.
    scratch = tempfile.TemporaryDirectory(prefix="rsi-") if os.name == "nt" else nullcontext(resolved_ws)
    with scratch as folder:
        runtime_dir, sandbox_ws, env = _prepare_runtime_env(
            workspace=Path(folder),
            model=clean_model,
            base_url=clean_url,
            api_key=clean_key,
            timeout_seconds=timeout_seconds,
        )
        _emit_swarm_event(
            on_event,
            {"type": "step", "id": "swarm-init", "kind": "model", "label": init_msg, "status": "done"},
        )
        request = _build_run_request(
            prompt=clean_prompt,
            model=clean_model,
            sandbox_ws=sandbox_ws,
            timeout_seconds=timeout_seconds,
        )
        return_code, terminal_result, fallback, stderr_tail = _run_subprocess(
            runtime_dir=runtime_dir,
            env=env,
            request_json=json.dumps(request, ensure_ascii=False),
            timeout_seconds=timeout_seconds,
            progress=progress,
            api_key=clean_key,
            on_event=on_event,
        )

    if terminal_result is None:
        detail = f"（{stderr_tail.strip()}）" if stderr_tail.strip() else ""
        raise RuntimeError(f"JiuwenSwarm 未返回规划结果{detail}")
    status = terminal_result.get("status")
    result_code = terminal_result.get("exit_code")
    if status != "completed" or return_code != 0 or result_code != 0:
        err = terminal_result.get("error")
        err_msg = ""
        if isinstance(err, dict):
            err_msg = str(err.get("message") or err.get("code") or "")
        safe_msg = _redact(err_msg or f"status={status}", clean_key)
        raise RuntimeError(f"JiuwenSwarm 规划失败：{safe_msg}")

    output = terminal_result.get("output")
    answer = output if isinstance(output, str) and output.strip() else fallback
    if not answer or not answer.strip():
        raise RuntimeError("JiuwenSwarm 返回了空的规划内容。")
    return answer.strip()


def _worker_main() -> int:
    """Child-process entrypoint: isolate openjiuwen logs and run Process CLI once."""
    script_dir = Path(__file__).resolve().parent
    if sys.path and Path(sys.path[0]).resolve() == script_dir:
        sys.path.pop(0)
    with redirect_stdout(sys.stderr):
        from openjiuwen.core.common.logging.log_config import configure_log_config

        log_dir = os.environ.get("CORSI_SWARM_LOG_DIR", "")
        if log_dir:
            configure_log_config(
                {
                    "backend": "default",
                    "level": "WARNING",
                    "log_path": log_dir,
                    "output": ["console", "file"],
                }
            )
        from jiuwenswarm.channels.process_cli.machine_entry import execute_source

    return int(execute_source("-", conflicting_arguments=False))


if __name__ == "__main__":
    sys.exit(_worker_main())
