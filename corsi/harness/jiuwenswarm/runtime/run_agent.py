# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configure upstream logging before its CLI changes cwd to the edit workspace."""

import importlib.util
import os
import sys
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path


def configure_filesystem_locks(lock_manager):
    # Pinned Core evicts closed locks from a subclass registry, while filelock
    # caches them in the base class. Core's manager already shares live leases
    # by path, so leave locking to it and SQLite without caching closed handles.
    lock_manager.HybridAsyncReadWriteLock = partial(lock_manager.HybridAsyncReadWriteLock, is_singleton=False)


def configure_filesystem_read_coverage(read_file_tool):
    """Feed Core the numbered text window before adding empty-read diagnostics."""
    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.harness.tools.filesystem import MaxFileReadTokenExceededError

    invoke = read_file_tool.invoke

    def empty_read_message(offset):
        if offset == 0:
            return "Warning: the file exists but the contents are empty."
        return (
            f"Error: The file exists but no content was returned at offset {offset}. "
            "Use a smaller offset or read from the beginning."
        )

    class CountableReadFileTool(read_file_tool):
        async def read_countable_text(self, file_path, offset, limit, apply_size_cap=True):
            # Pinned Core replaces whitespace-only windows with an EOF message after
            # formatting. Keep its read bounds and limits, and return the numbered rows.
            start = max(0, offset) + 1
            result = await self.operation.fs().read_file(file_path, line_range=(start, start + max(0, limit) - 1))
            if result.code != StatusCode.SUCCESS.code:
                raise RuntimeError(result.message)
            content = result.data.content or ""
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            if apply_size_cap:
                size = len(content.encode("utf-8", errors="replace"))
                if size > self.MAX_SIZE_BYTES:
                    raise RuntimeError(
                        f"Error: File content ({size // 1024} KB) exceeds maximum allowed size "
                        f"({self.MAX_SIZE_BYTES // 1024} KB). "
                        "Use grep for specific content or read a smaller offset/limit range."
                    )
            tokens = self._estimate_tokens(content)
            if tokens > self.MAX_TOKENS:
                raise MaxFileReadTokenExceededError(tokens, self.MAX_TOKENS)
            return self._cat_n(content)

        async def invoke_with_empty_read_message(self, inputs, **kwargs):
            result = await invoke(self, inputs, **kwargs)
            if (
                result.success
                and result.data["content"] == ""
                and self._is_text_read_for_edit(result.data["file_path"])
            ):
                result.data["content"] = empty_read_message(int(inputs.get("offset", 0)))
            return result

    # The upstream CLI constructs the pinned class directly. Install the
    # subclass implementations on that class to preserve its normal entry point.
    method_name = "_read_text"
    setattr(read_file_tool, method_name, CountableReadFileTool.read_countable_text)
    read_file_tool.invoke = CountableReadFileTool.invoke_with_empty_read_message


def verify_origins():
    """Verify loaded execution modules before starting the upstream runtime."""
    roots = {
        "jiuwenswarm": Path(os.environ["CORSI_JIUWEN_SOURCE"]).resolve(),
        "openjiuwen.core": Path(os.environ["CORSI_CORE_SOURCE"]).resolve(),
    }
    if os.environ.get("CORSI_JIUWEN_SOURCE_ARTIFACT"):
        roots["openjiuwen"] = Path(os.environ["CORSI_CORE_SOURCE"]).resolve()
    for name, module in tuple(sys.modules.items()):
        for prefix, root in roots.items():
            if name == prefix or name.startswith(prefix + "."):
                origins = list(getattr(module, "__path__", ()))
                if getattr(module, "__file__", None):
                    origins.append(module.__file__)
                if not origins or any(not Path(origin).resolve().is_relative_to(root) for origin in origins):
                    raise RuntimeError("Unexpected upstream module origin: " + name)


def _replace_workspace_system(messages, prompt):
    """Replace the single system message without touching tools or conversation history."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("Missing Jiuwen workspace messages")
    roles = [m.get("role") if isinstance(m, dict) else m.role for m in messages]
    if roles[0] != "system" or roles.count("system") != 1:
        raise ValueError("Expected a single leading Jiuwen system message")
    first = messages[0]
    if isinstance(first, dict):
        messages[0] = dict(first, content=prompt)
    else:
        messages[0] = first.model_copy(update={"content": prompt})


def _install_workspace_prompt(prompt):
    """Apply the candidate after native prompt assembly in this one-shot process."""
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.errors import AbortError
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("AgentOS requires a non-empty candidate system prompt")

    async def apply_prompt(messages, *args, **kwargs):
        try:
            _replace_workspace_system(messages, prompt)
        except Exception as error:
            raise AbortError("Invalid Jiuwen workspace system message", cause=error) from error

    for event in (LLMCallEvents.LLM_INVOKE_INPUT, LLMCallEvents.LLM_STREAM_INPUT):
        Runner.callback_framework.on(event, priority=-1000, namespace="corsi_workspace")(apply_prompt)


def _run_workspace_agentos(machine_entry):
    """Use Runtime chat.send with the pinned CLI's metering and event protocol."""
    import asyncio
    import json
    from dataclasses import fields
    from types import SimpleNamespace

    from jiuwenswarm.channels.process_cli import machine
    from jiuwenswarm.channels.process_cli.protocol import OneShotRunInput

    # Normal has no custom Agent definition or CLI host tools. RunLimits still
    # observes every model call; MinimalAdapter has no configure_process_cli_run.
    class WorkspaceClient(machine.InProcessRuntimeClient):
        def stream(self, request, *, on_agent_ready=None):
            if request.params["mode"] == "normal":
                return super().stream(request)
            return super().stream(request, on_agent_ready=on_agent_ready)

    with machine_entry.protocol_stdout() as output, machine_entry.command_signals() as signals:
        data = json.load(sys.stdin)
        mode = data.pop("mode")
        native_harness = data.pop("native_harness", False)
        if native_harness and not os.environ.get("CORSI_JIUWEN_SOURCE_ARTIFACT"):
            raise ValueError("Native Harness requires a verified source artifact")
        if not native_harness:
            prompt = data.pop("system_prompt")
        if mode not in ("normal", "agent.code.normal") or data.get("agent") or data.get("permissions"):
            raise ValueError("Invalid Jiuwen AgentOS workspace request")
        from io import BytesIO

        validated = machine_entry.read_run_input("-", stdin=BytesIO(json.dumps(data).encode()))
        if validated.host_tools or validated.session_id or validated.workspace is None:
            raise ValueError("Expected a fresh repository session")
        validated = machine_entry.prepare_workspace(validated)
        if not native_harness:
            _install_workspace_prompt(prompt)
        # The pinned CLI JSON schema exposes Work and Code only. The public
        # Runtime mode catalog additionally exposes normal, as used by AgentOS.
        params = {field.name: getattr(validated, field.name) for field in fields(OneShotRunInput)}
        params["mode"] = mode
        writer = machine_entry.OneShotWriter(output, request_id=validated.request_id)
        operation = machine.run_machine(SimpleNamespace(**params), writer, client_factory=WorkspaceClient)
        result = asyncio.run(signals.run(operation))
        writer.write_result(result)
        return result.exit_code


def main():
    # Core imports can emit diagnostics; stdout must remain the native JSONL pipe.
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
        from jiuwenswarm.channels.process_cli import machine_entry, machine_io
        from jiuwenswarm.channels.process_cli.main import main as upstream_main
        from jiuwenswarm.channels.process_cli.protocol import OneShotEvent
        from jiuwenswarm.channels.process_cli.protocol.contracts import public_event_payload
        from jiuwenswarm.channels.process_cli.protocol.jsonl import encode_jsonl_record
        from jiuwenswarm.runtime.events import RuntimeEvent

        projecting_writer = importlib.import_module(".output", __package__ or "runtime").projecting_writer
    verify_origins()
    configure_filesystem_locks(_rw_lock_manager)
    configure_filesystem_read_coverage(ReadFileTool)
    manifest = os.environ.get("CORSI_JIUWEN_PROMPT_PROFILE_MANIFEST")
    if manifest:
        # This independent SDK guard is required even if the native optional
        # UserRail loader logs a profile-loading failure and continues.
        install_guard = importlib.import_module(".prompt_guard", __package__ or "runtime").install_guard

        install_guard(manifest, os.environ.get("CORSI_JIUWEN_PROMPT_PROFILE_AUDIT"))
        verify_origins()
    # The locked 241c9a42 Process CLI has no event-filter option. Its writer
    # binding is a deliberately pin-specific C output seam: Runtime.run,
    # summary/limits, signal handling and terminal results remain upstream.
    if machine_entry.OneShotWriter is not machine_io.OneShotWriter:
        raise RuntimeError("Unexpected pinned Process CLI writer binding")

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
            channel_id="process_cli",
            session_id=writer.session_id,
            payload=dict(payload, event_type="corsi.output_projection"),
        )

    machine_entry.OneShotWriter = projecting_writer(
        machine_io.OneShotWriter,
        measure_event=measure,
        make_observation=observation,
        compact_swebench=os.environ.get("CORSI_JIUWEN_COMPACT_OBSERVATIONS") == "1",
    )
    try:
        if sys.argv[1:] == ["--workspace-agentos"]:
            return _run_workspace_agentos(machine_entry)
        upstream_main()
        return 0
    finally:
        # Lazy imports must satisfy the same origin constraint as startup imports.
        verify_origins()


if __name__ == "__main__":
    if not __package__:
        # Run with the backend interpreter, which does not need CO-RSI installed.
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
    raise SystemExit(main())
