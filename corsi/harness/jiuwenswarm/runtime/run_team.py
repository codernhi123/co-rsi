# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Start a frozen Jiuwen team session and emit the existing one-shot JSONL contract."""

import asyncio
import ctypes
import hashlib
import importlib.util
import json
import logging
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

CHANNEL_ID = "process_cli"
TEAM_MODE = "team.work.normal"
INTERACTION_EVENTS = frozenset({"chat.ask_user_question", "plan.approval_required", "harness.activate_interaction"})
CLEANUP_TIMEOUT_SECONDS = 5
PROTOCOL_STDOUT = sys.stdout
LOG = logging.getLogger(__name__)
_USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
_TRUSTED_FAILURES = {
    "This command cannot answer interactions; no approval was granted.": (
        "INTERACTION_REJECTED",
        "This command cannot answer interactions; no approval was granted.",
    ),
    "Runtime stream ended without a completion event.": (
        "INCOMPLETE_RUN",
        "Runtime stream ended without a completion event.",
    ),
    "Run exceeded max_turns.": (
        "TURN_LIMIT_EXCEEDED",
        "Run exceeded max_turns.",
    ),
}


def _load_request():
    raw = sys.stdin.buffer.read()
    if not raw.strip():
        raise ValueError("Missing team run request")
    request = json.loads(raw.decode("utf-8"))
    if not isinstance(request, dict):
        raise ValueError("Team run request must be an object")
    for key in ("request_id", "input", "cwd"):
        value = request.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Team run request requires {key}")
    _require_max_turns(request)
    return request


def _require_max_turns(request):
    value = request.get("max_turns")
    if type(value) is not int or value <= 0:
        raise ValueError("Team run request requires a positive max_turns")
    return value


def _observe_max_turns(event, model_calls, max_turns):
    """Count billed model calls and stop once the recipe turn budget is exceeded."""
    if getattr(event, "event_type", None) != "chat.usage_metadata":
        return model_calls
    model_calls += 1
    if model_calls > max_turns:
        raise RuntimeError("Run exceeded max_turns.")
    return model_calls


def _public_failure(error):
    """Keep trusted team-run messages; hide unknown exception text from the protocol."""
    trusted = _TRUSTED_FAILURES.get(str(error)) if isinstance(error, RuntimeError) else None
    if trusted is not None:
        return trusted
    code = getattr(error, "code", None)
    if isinstance(code, str) and code.strip():
        return code, "Runtime operation failed."
    return "RUNTIME_FAILED", "Runtime operation failed."


def _is_terminal_team_event(event):
    payload = event.payload if isinstance(event.payload, dict) else {}
    return (
        event.event_type == "chat.processing_status"
        and payload.get("is_processing") is False
        and payload.get("is_complete") is True
    )


def _complete_usage(usage):
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if type(input_tokens) is not int or input_tokens < 0:
        return None
    if type(output_tokens) is not int or output_tokens < 0:
        return None
    values = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }
    model_calls = usage.get("model_calls")
    if type(model_calls) is int and model_calls >= 0:
        values["model_calls"] = model_calls
    return values


def _usage_from_events(events):
    """Prefer a cumulative summary; otherwise sum per-call usage_metadata."""
    calls, summary, starts = [], None, 0
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.event_type == "chat.llm_call_start":
            starts += 1
        usage = None
        if event.event_type == "chat.usage_summary":
            usage = payload.get("usage") or payload
        elif event.event_type == "chat.usage_metadata":
            metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            usage = metadata.get("usage_metadata") or payload.get("usage_metadata")
        values = _complete_usage(usage)
        if values is None:
            continue
        if event.event_type == "chat.usage_summary":
            summary = values
        elif event.event_type == "chat.usage_metadata":
            calls.append(values)
    if summary is not None:
        billed = dict(summary)
    elif calls:
        billed = {key: sum(call.get(key) for call in calls) for key in _USAGE_FIELDS}
    else:
        billed = {}
    reported = billed.get("model_calls")
    count = max(starts, len(calls), reported if type(reported) is int else 0)
    if count:
        billed["model_calls"] = count
    input_tokens = billed.get("input_tokens")
    output_tokens = billed.get("output_tokens")
    if type(input_tokens) is int and type(output_tokens) is int:
        billed["total_tokens"] = input_tokens + output_tokens
    return billed


async def _bounded(awaitable, timeout=CLEANUP_TIMEOUT_SECONDS):
    task = asyncio.ensure_future(awaitable)
    done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        task.cancel()
        LOG.warning("team cleanup: TimeoutError")
        return
    error = task.exception() if not task.cancelled() else None
    if error is not None:
        LOG.warning("team cleanup: %s", type(error).__name__)


async def _drain_pending_tasks():
    current = asyncio.current_task()
    pending = [task for task in asyncio.all_tasks() if task is not current]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=CLEANUP_TIMEOUT_SECONDS)


def _bind_work_project(project_dir):
    """Register the SWE-bench checkout as a work project.

    Process CLI sessions otherwise stay on the default project. Runtime then
    repairs that default binding back to an empty directory and strips the
    chat ``project_dir``, so team members never see the git workspace.
    """
    from jiuwenswarm.server.runtime.session.project_store import (
        ProjectNameConflict,
        create_project_checked,
        get_project_by_dir_and_mode,
    )

    existing = get_project_by_dir_and_mode(project_dir, "work", cache_bust=True)
    if existing is not None:
        return existing
    name = Path(project_dir).name or "corsi"
    try:
        project, _restored = create_project_checked(name=name, project_dir=project_dir, work_mode="work")
    except ProjectNameConflict:
        suffix = hashlib.sha1(project_dir.encode("utf-8", errors="replace")).hexdigest()[:6]
        project, _restored = create_project_checked(
            name=f"{name}-{suffix}", project_dir=project_dir, work_mode="work"
        )
    return project


def _final_text(events):
    deltas, final = "", ""
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.event_type == "chat.tool_call":
            deltas, final = "", ""
            continue
        text = next(
            (
                payload[key]
                for key in ("delta", "content", "text", "message", "answer")
                if isinstance(payload.get(key), str) and payload[key]
            ),
            "",
        )
        if event.event_type == "chat.delta":
            deltas += text
        elif event.event_type == "chat.final" and text:
            final = text
    if final and final.startswith(deltas):
        return final
    if final and final not in deltas:
        return deltas + final
    return deltas or final or ""


async def _run(request, writer_cls, result_cls, status, error_info):
    from jiuwenswarm.channels.process_cli.client import InProcessRuntimeClient
    from jiuwenswarm.channels.process_cli.display_context import resolve_cli_work_mode
    from jiuwenswarm.common.schema.agent import AgentRequest
    from jiuwenswarm.common.schema.message import ReqMethod
    from jiuwenswarm.runtime.session_provisioner import (
        SessionCreateInput,
        SessionProvisionCommitContext,
        SessionProvisionCommitTiming,
    )

    writer = writer_cls(PROTOCOL_STDOUT, request_id=request["request_id"])
    client = InProcessRuntimeClient()
    prepared = None
    events = []
    cwd = str(Path(request["cwd"]).resolve())
    project_dir = str(Path(request.get("project_dir") or cwd).resolve())
    timeout = request.get("timeout_seconds")
    max_turns = _require_max_turns(request)
    model_calls = 0
    code = 1
    try:
        await client.start()
        project = _bind_work_project(project_dir)
        prepared = await client.prepare_session_create(
            SessionCreateInput(
                channel_id=CHANNEL_ID,
                create_token=f"corsi-team:{request['request_id']}",
                mode=TEAM_MODE,
                is_swarm=True,
                team_hint=True,
                project_id=project.project_id,
                project_dir=project.project_dir or project_dir,
                cwd=cwd,
                work_mode=resolve_cli_work_mode(TEAM_MODE, None),
            )
        )
        session_id = prepared.result.session_id
        writer.session_id = session_id
        await client.commit_session_provision(
            prepared,
            timing=SessionProvisionCommitTiming.AFTER_RESULT_DELIVERY,
            context=SessionProvisionCommitContext(
                foreground_scope_id=f"corsi-team:{os.getpid()}:{request['request_id']}"
            ),
        )
        prepared = None
        chat = AgentRequest(
            request_id=request["request_id"],
            channel_id=CHANNEL_ID,
            session_id=session_id,
            req_method=ReqMethod.CHAT_SEND,
            is_stream=True,
            timestamp=time.time(),
            params={
                "query": request["input"],
                "content": request["input"],
                "mode": TEAM_MODE,
                "work_mode": resolve_cli_work_mode(TEAM_MODE, None),
                "cwd": cwd,
                "project_id": project.project_id,
                "project_dir": project.project_dir or project_dir,
                "trusted_dirs": [project.project_dir or project_dir],
                "supports_user_interaction": False,
                "supports_permission_approval": False,
            },
        )

        async def consume():
            nonlocal model_calls
            completed = False
            stream = client.stream(chat)
            try:
                async for event in stream:
                    events.append(event)
                    writer.write_event(event)
                    if event.event_type in INTERACTION_EVENTS:
                        raise RuntimeError("This command cannot answer interactions; no approval was granted.")
                    if not event.ok or event.event_type == "runtime.error":
                        LOG.error("Jiuwen team runtime event failed: %s", event.event_type)
                        raise RuntimeError("Runtime operation failed.")
                    model_calls = _observe_max_turns(event, model_calls, max_turns)
                    if _is_terminal_team_event(event):
                        return True
                    if event.ok and (event.is_complete or event.event_type == "chat.final"):
                        completed = True
            finally:
                close_stream = getattr(stream, "aclose", None)
                if callable(close_stream):
                    await _bounded(close_stream())
            return completed

        if type(timeout) in (int, float) and timeout > 0:
            completed = await asyncio.wait_for(consume(), timeout=timeout)
        else:
            completed = await consume()
        if not completed:
            raise RuntimeError("Runtime stream ended without a completion event.")
        writer.write_result(
            result_cls(
                sequence=0,
                request_id=request["request_id"],
                session_id=writer.session_id,
                status=status.COMPLETED.value,
                exit_code=0,
                output=_final_text(events),
                usage=_usage_from_events(events),
            )
        )
        code = 0
        return 0
    except TimeoutError:
        LOG.warning("Jiuwen team runtime timed out.")
        if writer.session_id is None:
            writer.session_id = "unprovisioned"
        writer.write_result(
            result_cls(
                sequence=0,
                request_id=request["request_id"],
                session_id=writer.session_id,
                status=status.TIMED_OUT.value,
                exit_code=124,
                error=error_info(code="TIMEOUT", message="Team run timed out."),
                usage=_usage_from_events(events),
            )
        )
        code = 124
        return 124
    except Exception as error:
        LOG.exception("Jiuwen team runtime failed.")
        public_code, public_message = _public_failure(error)
        if writer.session_id is None:
            writer.session_id = "unprovisioned"
        writer.write_result(
            result_cls(
                sequence=0,
                request_id=request["request_id"],
                session_id=writer.session_id,
                status=status.FAILED.value,
                exit_code=1,
                error=error_info(code=public_code, message=public_message),
                usage=_usage_from_events(events),
            )
        )
        code = 1
        return 1
    finally:
        if prepared is not None:
            await _bounded(client.abort_session_provision(prepared))
        if writer.session_id not in (None, "unprovisioned"):
            await _bounded(client.cleanup_session(channel_id=CHANNEL_ID, session_id=writer.session_id))
        await _bounded(client.close())
        await _drain_pending_tasks()
        # Runtime shutdown can wait forever on team tasks that ignore cancel.
        _halt(_verified_exit_code(code))


def main():
    global PROTOCOL_STDOUT
    PROTOCOL_STDOUT = sys.stdout
    with redirect_stdout(sys.stderr):
        from openjiuwen.core.common.logging.log_config import configure_log_config
        from openjiuwen.core.sys_operation.local import _rw_lock_manager
        from openjiuwen.harness.tools.filesystem import ReadFileTool

        configure_log_config(
            {
                "backend": "default",
                "level": "WARNING",
                "log_path": os.environ["CORSI_JIUWEN_LOG_DIR"],
                "output": ["console", "file"],
            }
        )
        from jiuwenswarm.channels.process_cli.protocol import (
            OneShotEvent,
            OneShotRunResult,
            RunStatus,
            RuntimeErrorInfo,
        )
        from jiuwenswarm.channels.process_cli.protocol.contracts import public_event_payload
        from jiuwenswarm.channels.process_cli.protocol.jsonl import encode_jsonl_record
        from jiuwenswarm.runtime.events import RuntimeEvent

        run_agent = importlib.import_module(".run_agent", __package__ or "runtime")
        output = importlib.import_module(".output", __package__ or "runtime")
        writer_cls = importlib.import_module("jiuwenswarm.channels.process_cli.machine_io").OneShotWriter
    run_agent.verify_origins()
    run_agent.configure_filesystem_locks(_rw_lock_manager)
    run_agent.configure_filesystem_read_coverage(ReadFileTool)
    request = _load_request()

    def measure(writer, event, sequence):
        record = OneShotEvent(
            sequence=sequence,
            request_id=writer.request_id,
            session_id=writer.session_id,
            event_type=event.event_type or "runtime.event",
            payload=public_event_payload(event.event_type or "runtime.event", event.payload),
        )
        return len(encode_jsonl_record(record).encode("utf-8"))

    def observation(writer, payload):
        return RuntimeEvent(
            request_id=writer.request_id,
            channel_id=CHANNEL_ID,
            session_id=writer.session_id,
            payload=dict(payload, event_type="corsi.output_projection"),
        )

    writer_cls = output.projecting_writer(
        writer_cls,
        measure_event=measure,
        make_observation=observation,
        compact_swebench=os.environ.get("CORSI_JIUWEN_COMPACT_OBSERVATIONS") == "1",
    )
    protocol = sys.stdout
    try:
        with redirect_stdout(sys.stderr):
            asyncio.run(_run(request, writer_cls, OneShotRunResult, RunStatus, RuntimeErrorInfo))
    finally:
        sys.stdout = protocol
    _halt(1)


def _verified_exit_code(code):
    """Re-check loaded module origins after the team run, before the process exits."""
    try:
        run_agent = importlib.import_module(".run_agent", __package__ or "runtime")
        run_agent.verify_origins()
    except Exception:
        LOG.exception("Jiuwen team runtime origin verification failed.")
        return 1
    return code


def _halt(code):
    """Leave immediately so hung team tasks cannot block process shutdown."""
    PROTOCOL_STDOUT.flush()
    sys.stderr.flush()
    logging.shutdown()
    # POSIX _exit skips interpreter cleanup; the C symbol is not a Python private member.
    symbol = "_exit"
    immediate_exit = getattr(ctypes.CDLL(None), symbol)
    immediate_exit(int(code))


if __name__ == "__main__":
    if not __package__:
        directory = Path(__file__).resolve().parent
        if sys.path and Path(sys.path[0]).resolve() == directory:
            sys.path.pop(0)
        spec = importlib.util.spec_from_file_location(
            "runtime", directory / "__init__.py", submodule_search_locations=[str(directory)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load JiuwenSwarm runtime from {directory}")
        package = importlib.util.module_from_spec(spec)
        sys.modules["runtime"] = package
        spec.loader.exec_module(package)
    main()
