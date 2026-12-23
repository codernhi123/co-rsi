# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Supervised native file-editing Worker; task rules and probes are file inputs.

Exit zero means files can be collected after verified shutdown, not that the
model completed or improved them. Ordinary model failure preserves the latest
complete files. Scope validation and quality admission remain with CO-RSI.
"""

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from corsi.contracts.models import validate_relative_path
from corsi.substrate.json_io import write_json_record
from corsi.substrate.process.slots import resource_slot
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.telemetry.log_redaction import redact


async def call_backend(backend, prompt, workspace, resources, editable, seconds, *, max_tokens=32000):
    model = dict(
        api_key=os.environ["OPENAI_API_KEY"],
        base_url=os.environ["OPENAI_BASE_URL"],
        model_name=os.environ["MODEL_NAME"],
        max_tokens=max_tokens,
    )
    if backend == "liteagent":
        from corsi.harness.liteagent import LiteAgent, materialize_benchmark

        root = materialize_benchmark(resources / "mini", profile="text")
        result = await LiteAgent(
            dict(
                source_dir=str(root),
                llm=dict(model, model_api="chat_completions"),
                editable_paths=editable,
                timeout=seconds,
                max_turns=1000000,
            )
        ).run(prompt, working_dir=workspace, enable_file_tools=True)
        if result.error_message and "cleanup" in result.error_message.lower():
            raise RuntimeError("Native Worker cleanup unconfirmed")
        return result.output, dict(
            status=result.status, error=result.error_message, usage=result.usage, trace_events=result.trace_events
        )
    if backend == "codex":
        from corsi.harness.codex import SEED
        from corsi.harness.codex.runner import CodexAdapter
        from corsi.harness.liteagent import materialize

        root = materialize(resources / "codex", SEED)
        (root / "AGENTS.md").write_text(
            "Edit only the explicitly authorized files in WORKSPACE. "
            "This is an optimization role. Never access other agents session storage.\n"
        )
        answer, steps, usage, error = await CodexAdapter(
            dict(model, model_api="responses"), timeout=seconds, max_calls=1000, _isolated_task=True
        ).arun_task(root, prompt, workspace)
        if error and ("cleanup" in error.lower() or "terminal protocol" in error.lower()):
            raise RuntimeError("Native Codex Worker cleanup/protocol unconfirmed")
        return answer, dict(status="error" if error else "finished", error=error, usage=asdict(usage), steps=steps)
    if backend != "jiuwenswarm":
        raise ValueError("Unknown native Worker backend")
    import yaml

    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter

    root = resources / "jiuwen"
    (root / "config").mkdir(parents=True)
    (root / "prompts").mkdir()
    (root / "agent.yaml").write_text(
        yaml.safe_dump(dict(mode="agent.work.normal", tools=["read_file", "write_file", "list_files"], skills=[]))
    )
    (root / "prompts/system.md").write_text(
        "Follow the supplied task and platform file permissions. Deliver complete files."
    )
    (root / "config/config.yaml").write_text(
        yaml.safe_dump(
            dict(
                permissions=dict(file_guard=dict(enabled=False)),
                progressive_tool_enabled=False,
                progressive_tool_optimize=False,
            )
        )
    )
    backend_root = Path(os.environ.get("CORSI_JIUWEN_BACKEND", "/opt/corsi-backends/jiuwenswarm"))
    adapter = JiuwenSwarmAdapter(
        model,
        source_dir=backend_root / "sources/jiuwenswarm",
        python_executable=backend_root / "venv/bin/python",
        max_turns=1000,
        timeout=seconds,
        run_timeout=seconds,
        preflight_timeout=min(60, seconds),
        allowed_tools=("read_file", "write_file", "list_files"),
        runs_root=resources / "runs",
    )
    answer, steps, usage, error = await adapter.arun_task(root, prompt, workspace)
    lifecycle = [step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle"]
    if (error and "cleanup" in error.lower()) or any(not r.get("scope_closed") for r in lifecycle):
        raise RuntimeError("Native Worker cleanup unconfirmed")
    return answer, dict(status="error" if error else "finished", error=error, steps=steps, usage=asdict(usage))


async def edit(args):
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        raise ValueError("seconds must be positive and finite")
    for path in args.editable:
        validate_relative_path(path)
    if args.tools_file:
        validate_relative_path(args.tools_file)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    workspace, state = args.workspace.resolve(strict=True), args.state_dir.resolve(strict=True)
    prompt = args.prompt_file.read_text(encoding="utf-8")
    options = json.loads((workspace / args.tools_file).read_text()) if args.tools_file else {}
    if set(options) - {"probe_command", "max_tokens"}:
        raise ValueError("Worker task settings support probe_command and max_tokens")
    cap = options.get("max_tokens", 32000)
    if cap is not None and (type(cap) is not int or cap < 1):
        raise ValueError("Worker max_tokens must be null or a positive integer")
    command = options.get("probe_command")
    if command is not None:
        if not isinstance(command, list) or not command or any(not isinstance(v, str) or not v for v in command):
            raise ValueError("probe_command must be an argument list")
    deadline, turns = time.monotonic() + args.seconds, []
    feedback = None
    prompt += (
        "\nWrite complete intermediate versions early and"
        " repeatedly; later writes replace earlier ones. "
        "After verified shutdown the platform collects current"
        " files even on ordinary model failure or deadline. "
        "You do not need to finish a conversation to submit"
        " files. To request the task-owned local probe, "
        'return only {"probe":true}; to finish return {"done":true}. Probing is optional. '
        "Mini file tools use relative path/content; Jiuwen uses absolute file_path/content. "
        "Never invoke a formal grader or access other agents session storage.\n"
    )
    prompt += (
        "Codex may use native shell/apply_patch only for the declared editable files.\n"
        if args.backend == "codex"
        else "Never call tool_search or shell.\n"
    )
    while deadline > time.monotonic():
        with tempfile.TemporaryDirectory(prefix="corsi-native-edit-") as temporary:
            answer, audit = await call_backend(
                args.backend,
                prompt + "\nLOCAL FEEDBACK:\n" + json.dumps(feedback),
                workspace,
                Path(temporary),
                args.editable,
                deadline - time.monotonic(),
                **({"max_tokens": cap} if "max_tokens" in options else {}),
            )
        turns.append(audit)
        secrets = tuple(os.environ.get(key, "") for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL"))
        (state / "native-worker.json").write_text(
            json.dumps(
                redact(dict(backend=args.backend, delivery="current_files", stopped=True, turns=turns), secrets),
                ensure_ascii=False,
            )
        )
        if audit.get("error"):
            break
        try:
            request = json.loads(answer.strip().removeprefix("```json").removesuffix("```").strip())
        except (ValueError, AttributeError):
            break
        if not isinstance(request, dict) or request.get("probe") is not True or command is None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        run = ProcessRun()
        try:
            with resource_slot(
                getattr(args, "resource_directory", None), getattr(args, "resource_slots", 1), deadline=deadline
            ):
                remaining = deadline - time.monotonic()
                argv = [sys.executable if arg == "{python}" else arg for arg in command]
                stdout, _ = await run.execute(
                    argv,
                    b"",
                    cwd=workspace,
                    env=dict(os.environ, CORSI_ACTIVE_AGENT=args.agent_id),
                    timeout=remaining,
                    output_limit=2 * 1024 * 1024,
                    merge_stderr=True,
                )
            feedback = dict(exit_code=run.process.returncode, output=stdout.decode(errors="replace"))
        except TimeoutError as exc:
            if run.cleanup_error:
                raise RuntimeError("Task probe cleanup unconfirmed") from exc
            break
    write_json_record(sys.stdout, dict(delivery="current_files", backend=args.backend, turns=len(turns)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", required=True, choices=["liteagent", "jiuwenswarm", "codex"])
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--prompt-file", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--editable", action="append", required=True)
    parser.add_argument("--seconds", type=float, default=1800)
    parser.add_argument("--tools-file")
    parser.add_argument("--resource-directory")
    parser.add_argument("--resource-slots", type=int, default=1)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("seconds must be positive")
    asyncio.run(edit(args))


if __name__ == "__main__":
    main()
