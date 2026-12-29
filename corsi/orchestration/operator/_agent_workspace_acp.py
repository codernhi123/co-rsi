# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""In-process ACP and Worker execution routing, session pump, and artifact collection."""

from __future__ import annotations

import inspect
import json
import os
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from corsi.adapters.worker.agentic.workspace import scan
from corsi.adapters.worker.continuous_session import turn as session_worker
from corsi.contracts.models import to_plain_data
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator._agent_workspace_config import _DIRECT_ACP_ONLY_BACKENDS, _owner_uid
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_SAFE_ACP_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "PYTHONPATH")
_DEFAULT_ACP_COMMANDS: dict[str, tuple[str, ...]] = {
    "claude": ("claude-agent-acp",),
    "dsh": ("dsh", "--profile", "acp"),
    "jiuwenswarm": ("jiuwenswarm-acp",),
}


def _normalize_backend_alias(name: str) -> str:
    return "jiuwenswarm" if name == "workswarm" else name


def _completed_result(
    code: int = 0,
    *,
    output: str = "",
    transport: str = "acp",
    status: str | None = None,
    termination_reason: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    from corsi.kernel.dispatch.worker import encode

    succeeded = code == 0 and error is None and (status is None or status == "completed")
    resolved_status = status if status is not None else ("completed" if succeeded else "failed")
    resolved_reason = termination_reason if termination_reason is not None else resolved_status
    execution: dict[str, Any] = {
        "ended_at": time.time(),
        "returncode": code,
        "termination_reason": resolved_reason,
    }
    result: dict[str, Any] = {
        "status": resolved_status,
        "value": encode({"code": code}),
        "transport": transport,
        "output": output,
        "execution": execution,
    }
    if error is not None:
        result["error"] = error
    return result


def _scope_spec_from_access(before, access_fn):
    from corsi.contracts.models import ScopeSpec

    editable = sorted(p for p in before if access_fn(p) == "editable")
    readonly = sorted(p for p in before if access_fn(p) != "editable")
    return ScopeSpec(editable_globs=tuple(editable), readonly_globs=tuple(readonly))


def _resolve_direct_acp_driver(config):
    session = session_worker.session_options(config)
    if not session:
        return None
    if config["sandbox"]["profile"] == "container":
        return None
    from corsi.adapters.worker.continuous_session.acp_driver import AcpSessionDriver
    from corsi.adapters.worker.continuous_session.registry import resolve_driver

    driver, _ = resolve_driver(session["backend"], session.get("adapter"))
    return driver if isinstance(driver, AcpSessionDriver) else None


def _is_metered_external_agent(agent: Any) -> bool:
    seen: set[int] = set()
    current = agent
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "usage_protocol", None) == "corsi.external-agent.v1":
            return True
        inner = getattr(current, "client", None)
        if inner is None:
            inner = getattr(current, "_client", None)
        current = inner
    return False


def _ctx_agent_conflicts_with_config(agent_cfg: Mapping[str, Any], ctx_agent: Any) -> bool:
    if agent_cfg.get("args") or agent_cfg.get("env"):
        return True
    cfg_backend = _normalize_backend_alias(str(agent_cfg.get("backend") or ""))
    agent_backend = (
        getattr(ctx_agent, "backend_key", None)
        or getattr(ctx_agent, "backend", None)
        or getattr(ctx_agent, "name", None)
    )
    if isinstance(agent_backend, str) and agent_backend.strip():
        if _normalize_backend_alias(agent_backend.strip()) != cfg_backend:
            return True
    cfg_model = str(agent_cfg.get("model") or "").strip()
    if cfg_model:
        llm_cfg = getattr(ctx_agent, "llm_config", None)
        agent_model = llm_cfg.get("model_name") if isinstance(llm_cfg, Mapping) else getattr(ctx_agent, "model", None)
        if isinstance(agent_model, str) and agent_model.strip():
            if agent_model.strip() != cfg_model:
                return True
        else:
            return True
    return False


def _select_execution_route(owner, config, ctx):
    if config["sandbox"]["profile"] == "container":
        return "cli", None
    if _owner_uid(owner) is not None:
        return "cli", None
    if session_worker.session_options(config):
        driver = _resolve_direct_acp_driver(config)
        if driver is not None:
            return "acp_session", driver
        return "cli", None
    agent_cfg = config["agent"]
    if ctx.agent is not None and agent_cfg["backend"] != "command" and not agent_cfg["command"]:
        if not _ctx_agent_conflicts_with_config(agent_cfg, ctx.agent):
            return "ctx_agent", ctx.agent
    if not agent_cfg["command"] and agent_cfg["backend"] in _DIRECT_ACP_ONLY_BACKENDS:
        return "constructed_acp", None
    return "cli", None


def _record_agent_usage(
    ctx,
    agent_cfg,
    parent_snapshot_id,
    prompt,
    *,
    argv=(),
    session_id="",
    metered_by_client: bool = False,
):
    ctx.record(
        "agentic-input",
        dict(
            prompt=prompt,
            backend=agent_cfg["backend"],
            objective=None,
            argv=list(argv),
            session_id=session_id,
        ),
    )
    usage_receipt: dict[str, Any] = dict(
        backend=agent_cfg["backend"],
        model=agent_cfg["model"] or "agent-default",
        attempt_id=ctx.call_id,
        parent_snapshot=parent_snapshot_id,
        complete=False,
    )
    if metered_by_client:
        usage_receipt["metered_by_client"] = True
    ctx.record("agentic-usage", usage_receipt)


def _collect_state_artifacts(
    state: Path,
    max_log_bytes: int,
    *,
    max_files: int = 64,
    secret_values: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not state.exists():
        return records
    resolved_state = state.resolve()
    for path in sorted(state.rglob("*")):
        if path.is_symlink():
            continue
        rel = path.relative_to(state)
        cur = state
        has_symlink_parent = False
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                has_symlink_parent = True
                break
        if has_symlink_parent or not path.is_file() or not path.resolve().is_relative_to(resolved_state):
            continue
        with path.open("rb") as stream:
            data = stream.read(max_log_bytes)
        records.append(
            dict(
                path=f"state/{rel.as_posix()}",
                text=redact_text(data.decode("utf-8", "replace"), secret_values),
                truncated=path.stat().st_size > len(data),
            )
        )
        if len(records) == max_files:
            break
    return records


@contextmanager
def _run_session_service_pump(service, state: Path, *, poll_interval: float = 0.05):
    if service is None or not callable(service):
        yield
        return
    stop_event = threading.Event()
    errors: list[BaseException] = []

    def _pump():
        while not stop_event.is_set():
            try:
                service(state)
            except Exception as exc:
                errors.append(exc)
                return
            stop_event.wait(poll_interval)

    thread = threading.Thread(target=_pump, name="corsi-session-service-pump", daemon=True)
    thread.start()
    active_error = False
    try:
        yield
    except BaseException:
        active_error = True
        raise
    finally:
        stop_event.set()
        thread.join(timeout=5.0)
        if not active_error and errors:
            raise errors[0]


def _build_acp_llm_config(config: Mapping[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    agent_cfg = config["agent"]
    backend = _normalize_backend_alias(str(agent_cfg["backend"]))
    llm_config: dict[str, Any] = {"timeout": config["timeout"]}
    if agent_cfg.get("model"):
        llm_config["model_name"] = agent_cfg["model"]

    extra_env: dict[str, str] = {}
    for key in _SAFE_ACP_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            extra_env[key] = val
    for key in agent_cfg.get("env") or ():
        val = os.environ.get(key)
        if val is not None:
            extra_env[key] = val
    if backend == "claude":
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL"):
            val = os.environ.get(key)
            if val is not None and key not in extra_env:
                extra_env[key] = val
    for key in ("OPENAI_API_KEY", "CORSI_MODEL_API_KEY"):
        if os.environ.get(key):
            llm_config["api_key"] = os.environ[key]
            break
    for key in ("OPENAI_BASE_URL", "CORSI_MODEL_BASE_URL"):
        if os.environ.get(key):
            llm_config["base_url"] = os.environ[key]
            break
    if extra_env:
        llm_config["extra_env"] = extra_env

    raw_args = tuple(agent_cfg.get("args") or ())
    adapter_command: tuple[str, ...] = ()
    if raw_args:
        base_cmd = _DEFAULT_ACP_COMMANDS.get(backend) or (f"{backend}-acp",)
        adapter_command = (*base_cmd, *raw_args)
    return llm_config, adapter_command


def construct_acp_worker(config: Mapping[str, Any]):
    from corsi.adapters.worker.agent import AgentWorker

    agent_cfg = config["agent"]
    llm_config, adapter_command = _build_acp_llm_config(config)
    options: dict[str, Any] = {"transport": "acp", "inherit_env": False}
    if adapter_command:
        options["adapter_command"] = adapter_command
    return AgentWorker.for_backend(
        agent_cfg["backend"],
        llm_config,
        **options,
    )


def _classify_edit_turn_failure(turn) -> tuple[str, str]:
    error_text = str(getattr(turn, "error", "") or "")
    stop_reason = str(getattr(turn, "stop_reason", "") or "").lower()
    if "timeout" in stop_reason or "timed out" in error_text.lower() or "timeout" in error_text.lower():
        return "timeout", "timeout"
    if not getattr(turn, "dispatched", True):
        return "not_dispatched", "not_dispatched"
    return "failed", "failed"


def _edit_worker_supported_kwargs(worker) -> set[str]:
    try:
        params = inspect.signature(worker.edit).parameters
    except (TypeError, ValueError):
        return set()
    return {
        name
        for name, param in params.items()
        if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


def run_via_worker(
    config,
    worker,
    workspace,
    state,
    prompt,
    endpoint,
    ctx,
    parent_snapshot_id,
    log: Path,
    *,
    candidate=None,
    before=None,
):
    from corsi.adapters.worker.agentic.benchmark_tools import stage_tools_mcp_spec

    mcp_servers = (stage_tools_mcp_spec(endpoint),) if endpoint is not None else ()
    secret_values = secrets_from(config, os.environ)
    metered = _is_metered_external_agent(worker)
    _record_agent_usage(ctx, config["agent"], parent_snapshot_id, prompt, metered_by_client=metered)
    if callable(getattr(worker, "edit_staged", None)):
        turn = worker.edit_staged(
            workspace,
            prompt,
            state_dir=state,
            mcp_servers=mcp_servers,
            timeout_sec=config["timeout"],
        )
        redacted_output = redact_text(turn.output_text or "", secret_values)
        log.write_text(redacted_output, encoding="utf-8")
        if getattr(turn, "usage", None) is not None and not getattr(turn.usage, "usage_unknown", True):
            ctx.record("native-usage", to_plain_data(turn.usage))
        if turn.error is None:
            result = _completed_result(0, output=redacted_output, transport="acp")
        else:
            redacted_error = redact_text(str(turn.error), secret_values)
            status, reason = _classify_edit_turn_failure(turn)
            result = _completed_result(
                1,
                output=redacted_output,
                transport="acp",
                status=status,
                termination_reason=reason,
                error=redacted_error,
            )
        files = _collect_state_artifacts(state, config["max_log_bytes"], secret_values=secret_values)
        ctx.record(
            "agentic-session",
            dict(
                result=result,
                files=files,
                max_files=64,
                transport="acp",
                native_session_id=turn.native_session_id,
            ),
        )
        return result

    accepted = _edit_worker_supported_kwargs(worker)
    if (mcp_servers or config["delivery_policy"] == "platform") and "mcp_servers" not in accepted:
        raise InvalidOperatorOutput(
            "Selected ctx.agent worker lacks edit_staged and does not accept mcp_servers required "
            "for stage tools or platform checkpoint delivery"
        )
    paths = before if before is not None else scan(workspace, config["max_product_bytes"])
    if candidate is None:
        raise InvalidOperatorOutput("Fallback worker.edit requires candidate access metadata to enforce Scope")
    scope_spec = _scope_spec_from_access(paths, candidate.access)
    edit_kwargs: dict[str, Any] = {"scope": scope_spec}
    if "mcp_servers" in accepted:
        edit_kwargs["mcp_servers"] = mcp_servers
    if "state_dir" in accepted:
        edit_kwargs["state_dir"] = state
    if "timeout_sec" in accepted:
        edit_kwargs["timeout_sec"] = config["timeout"]
    out = worker.edit(workspace, prompt, **edit_kwargs)
    raw_out = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
    redacted_out = redact_text(raw_out, secret_values)
    log.write_text(redacted_out, encoding="utf-8")
    error_val = out.get("error") if isinstance(out, Mapping) else None
    if error_val:
        redacted_error = redact_text(str(error_val), secret_values)
        result = _completed_result(1, output=redacted_out, transport="acp", error=redacted_error)
    else:
        result = _completed_result(0, output=redacted_out, transport="acp")
    files = _collect_state_artifacts(state, config["max_log_bytes"], secret_values=secret_values)
    ctx.record("agentic-session", dict(result=result, files=files, max_files=64, transport="acp"))
    return result


def run_via_acp_session(
    config,
    driver,
    workspace,
    state,
    prompt_file,
    prompt,
    endpoint,
    ctx,
    parent_snapshot_id,
    log: Path,
):
    from corsi.adapters.worker.agentic.benchmark_tools import stage_tools_mcp_spec
    from corsi.adapters.worker.continuous_session.manager import read_json

    mcp_servers = (stage_tools_mcp_spec(endpoint),) if endpoint is not None else ()
    secret_values = secrets_from(config, os.environ)
    _record_agent_usage(ctx, config["agent"], parent_snapshot_id, prompt)
    turn_payload = read_json(state / "session-turn.json")
    try:
        outcome = driver.run_turn(turn_payload, workspace, prompt_file, state, mcp_servers=mcp_servers)
    except Exception as exc:
        redacted_error = redact_text(str(exc), secret_values)
        log.write_text(redacted_error, encoding="utf-8")
        lowered_error = redacted_error.lower()
        is_timeout = isinstance(exc, TimeoutError) or "timeout" in lowered_error or "timed out" in lowered_error
        result = _completed_result(
            1,
            output=redacted_error,
            transport="acp",
            status="timeout" if is_timeout else "failed",
            termination_reason="timeout" if is_timeout else "failed",
            error=redacted_error,
        )
        files = _collect_state_artifacts(state, config["max_log_bytes"], secret_values=secret_values)
        ctx.record("agentic-session", dict(result=result, files=files, max_files=64, transport="acp"))
        if config["delivery_policy"] == "platform":
            return result
        raise
    text_out = redact_text(str(outcome.get("answer") or ""), secret_values)
    log.write_text(text_out, encoding="utf-8")
    result = _completed_result(0, output=text_out, transport="acp")
    files = _collect_state_artifacts(state, config["max_log_bytes"], secret_values=secret_values)
    ctx.record(
        "agentic-session",
        dict(
            result=result,
            files=files,
            max_files=64,
            transport="acp",
            native_session_id=outcome.get("native_session_id"),
        ),
    )
    return result
