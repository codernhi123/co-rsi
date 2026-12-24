# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate and route a prepared JiuwenSwarm Broker task."""

import asyncio
import json
import math
import os
import sys
from dataclasses import asdict
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import time

from corsi.adapters.shared.task_entry import run_prepared_task
from corsi.adapters.shared.task_workspace import WORKSPACE_STOP_EVENT
from corsi.adapters.worker.jiuwenswarm import execute_worker
from corsi.harness.jiuwenswarm import runner as native
from corsi.harness.jiuwenswarm.task_policy import (
    AGENT_DECLARATION,
    ENVIRONMENT_RESPONSE_BYTES,
    WORKSPACE_MODE,
    WORKSPACE_SKILL_INSTRUCTION_BYTES,
    WORKSPACE_TOOLS,
    skill_path,
    system_prompt_path,
)
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.metering.external_usage import UsageStats, collect_usage, usage_is_complete
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.sandbox.gateways.local import TASK_MODEL_ADDRESS, TASK_MODEL_TOKEN

ENVIRONMENT = Path("/opt/corsi-backends/jiuwenswarm")


def remaining(deadline):
    value = deadline - time()
    if value <= 0:
        raise TimeoutError("Jiuwen Task deadline exceeded")
    return value


def checked_environment(deadline):
    """Bound the existing full environment check by the same Task deadline."""
    environment = Path(os.environ.get("CORSI_JIUWEN_BACKEND", ""))
    if not environment.is_absolute():
        raise ValueError("CORSI_JIUWEN_BACKEND must be an absolute image path")
    code = (
        "import json,sys; from corsi.harness.jiuwenswarm.environment import check_environment; "
        "print(json.dumps(check_environment(sys.argv[1])))"
    )

    async def check():
        run = ProcessRun()
        stdout, _ = await run.execute(
            [sys.executable, "-B", "-c", code, str(environment)],
            b"",
            cwd=environment.parent,
            env=dict(os.environ),
            timeout=remaining(deadline),
            output_limit=ENVIRONMENT_RESPONSE_BYTES,
            fail_on_output_limit=True,
        )
        if run.cleanup_error or run.process.returncode:
            raise RuntimeError("Jiuwen Task environment validation failed")
        return load_json_strict(stdout)

    metadata = asyncio.run(check())
    if not isinstance(metadata, dict) or metadata.get("ready") is not True:
        raise ValueError("Jiuwen Task environment is not ready")
    return metadata


def _validate_workspace_request(payload, source_build):
    transport = payload.get("workspace_transport", "cli")
    mode = payload.get("workspace_mode")
    native_harness = payload.get("native_harness", False)
    if not isinstance(native_harness, bool):
        raise ValueError("Invalid native_harness flag")
    if native_harness and (not source_build or transport != "agentos"):
        raise ValueError("Native Harness requires AgentOS source execution")
    if mode is None and transport == "cli":
        return False
    if transport not in ("cli", "agentos") or mode not in ("normal", "code"):
        raise ValueError("Invalid Jiuwen workspace mode or transport")
    if mode == "normal" and transport != "agentos":
        raise ValueError("Jiuwen standalone normal requires AgentOS")
    if "worker_operation" in payload or payload.get("prompt_profile") not in (None, "native"):
        raise ValueError("Jiuwen workspace options require a native Target")
    return True


def preflight(payload, *, source_build=False):
    required = {
        "backend",
        "config",
        "max_turns",
        "max_calls",
        "deadline",
        "timeout",
        "enable_file_tools",
        "upstream_stream",
        "runtime_identity",
    }
    optional = {
        "workspace_mode",
        "workspace_transport",
        "prompt_profile",
        "prompt_profile_identity",
        "worker_operation",
    }
    if source_build:
        optional.update(("source_artifact", "native_harness"))
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - optional:
        raise ValueError("Invalid Jiuwen Task payload fields")
    if payload.get("runtime_identity") is not None:
        from corsi.harness.jiuwenswarm import release_identity

    _validate_workspace_request(payload, source_build)
    if payload["runtime_identity"] != release_identity():
        raise ValueError("Jiuwen Task runtime identity differs from its controller")
    if source_build and ("source_artifact" not in payload or "worker_operation" in payload):
        raise ValueError("Jiuwen source Task requires an artifact and cannot provide a Worker")
    if payload.get("prompt_profile") not in (None, "native", "qa_text_v1", "qa_skill_v1"):
        raise ValueError("Unsupported Jiuwen Task prompt_profile")
    if payload.get("prompt_profile") in ("qa_text_v1", "qa_skill_v1"):
        if payload.get("prompt_profile_identity") != native.prompt_profile_identity(payload["prompt_profile"]):
            raise ValueError("Jiuwen Task image prompt profile identity differs from its controller")
    elif payload.get("prompt_profile_identity") is not None:
        raise ValueError("Native Jiuwen Task cannot carry a text profile identity")
    expected_backend = "jiuwenswarm-source" if source_build else "jiuwenswarm"
    if payload["backend"] != expected_backend or payload["enable_file_tools"] is not False:
        raise ValueError("Unsupported Jiuwen Task profile")
    if not isinstance(payload["upstream_stream"], bool):
        raise ValueError("Invalid Jiuwen Task transport policy")
    for name in ("max_turns", "max_calls"):
        if type(payload[name]) is not int or payload[name] <= 0:
            raise ValueError(name + " must be a positive integer")
    for name in ("deadline", "timeout"):
        if type(payload[name]) not in (int, float) or not math.isfinite(payload[name]) or payload[name] <= 0:
            raise ValueError("Invalid Jiuwen Task " + name)
    config = payload["config"]
    fields = {"api_key", "base_url", "model_name", "max_tokens"}
    gateway_error = "Jiuwen Task must use the trusted model gateway"
    if not isinstance(config, dict) or config.keys() - fields - {"reasoning_effort"} or not fields <= config.keys():
        raise ValueError(gateway_error)
    if config["api_key"] != TASK_MODEL_TOKEN or config["base_url"] != TASK_MODEL_ADDRESS:
        raise ValueError(gateway_error)
    deadline = min(payload["deadline"], time() + payload["timeout"])
    remaining(deadline)
    metadata = checked_environment(deadline)
    operation = payload.get("worker_operation")
    if operation is not None:
        profile = payload.get("prompt_profile")
        if source_build or operation not in ("ask", "edit") or profile not in (None, "native"):
            raise ValueError("Invalid Jiuwen Worker operation or profile")
    return {name: config[name] for name in fields}, metadata, deadline


def execute(
    payload,
    question,
    source,
    working,
    private,
    checked,
    *,
    source_build=False,
    allowed_tools=None,
    compact_observations=False,
    runs_root=None,
):
    """Run a prepared JiuwenSwarm task with optional caller-owned resource settings."""
    workspace_task = allowed_tools == WORKSPACE_TOOLS
    if _validate_workspace_request(payload, source_build) and not workspace_task:
        raise ValueError("Jiuwen workspace options require a repository Task")
    native_config, metadata, deadline = checked
    if payload.get("worker_operation") is not None:
        return execute_worker(payload, question, working, metadata, remaining(deadline))

    profile = payload.get("prompt_profile")
    allowed = ("read_file",) if profile == "qa_skill_v1" else ()
    adapter_type = native.JiuwenSwarmAdapter
    runtime_options = dict(source_dir=metadata["source_dir"])
    if source_build:
        from corsi.harness.jiuwenswarm.source import task_tools
        from corsi.harness.jiuwenswarm.source.task import source_runtime

        allowed = task_tools(source, profile)
        adapter_type, runtime_options = source_runtime(payload["source_artifact"], private, metadata)
    if allowed_tools is not None:
        allowed = allowed_tools
    if workspace_task:
        runtime_options.update(
            workspace_task=True,
            workspace_mode=payload.get("workspace_mode"),
            workspace_transport=payload.get("workspace_transport", "cli"),
            native_harness=payload.get("native_harness", False),
        )
    if runs_root is not None:
        runtime_options["runs_root"] = runs_root

    native.load_agent_resources(source, allowed)
    adapter = adapter_type(
        native_config,
        **runtime_options,
        python_executable=metadata["python_executable"],
        max_turns=payload["max_turns"],
        timeout=remaining(deadline),
        allowed_tools=allowed,
        prompt_profile=profile,
    )
    output, steps, usage, error = adapter.run_task(
        source,
        question,
        working,
        ctx={"deadline": deadline, "compact_observations": compact_observations},
    )
    if source_build:
        adapter.verify_artifact_tree()
        steps.append(dict(type="source_artifact", artifact=payload["source_artifact"]))
    return dict(output=output, steps=steps, usage=asdict(usage), error=error)


def _select_workspace_tools(source):
    """Apply the task tool policy to the disposable candidate copy."""
    import yaml

    from corsi.harness.jiuwenswarm import validate_agent

    declaration = source / AGENT_DECLARATION
    selection = (
        validate_agent(declaration.read_bytes()) if declaration.is_file() else {"mode": WORKSPACE_MODE, "skills": []}
    )
    selection.update(mode=WORKSPACE_MODE, tools=list(WORKSPACE_TOOLS))
    declaration.write_text(yaml.safe_dump(selection), encoding="utf-8")


def _prepare_workspace_declaration(source):
    """Keep a frozen team declaration, and fill a missing agent.yaml before Skill binding."""
    import yaml

    from corsi.harness.jiuwenswarm import validate_agent

    source = Path(source)
    declaration = source / AGENT_DECLARATION
    if (source / "team.yaml").is_file():
        if declaration.is_file():
            return
        _, skills = native.load_agent_resources(source, WORKSPACE_TOOLS)
        selection = dict(
            mode="agent.work.normal",
            tools=["read_file"] if skills else [],
            skills=list(skills),
        )
        payload = yaml.safe_dump(selection).encode("utf-8")
        validate_agent(payload)
        declaration.write_bytes(payload)
        return
    _select_workspace_tools(source)


def _bind_skill_instructions(source, skills):
    """Load selected guidance without granting file access outside the repository."""
    if not skills:
        return None
    import yaml

    from corsi.harness.jiuwenswarm import validate_agent

    declaration = source / AGENT_DECLARATION
    selection = validate_agent(declaration.read_bytes())
    prompt = source / system_prompt_path(selection)
    instructions = [prompt.read_text(encoding="utf-8").rstrip()]
    files = {}
    for skill in skills:
        relative = skill_path(skill)
        content = (source / relative).read_bytes()
        if len(content) > WORKSPACE_SKILL_INSTRUCTION_BYTES:
            raise ValueError("Jiuwen workspace Skill exceeds the instruction limit: " + relative)
        files[relative] = sha256(content).hexdigest()
        body = content.decode("utf-8").split("---", 2)[2].strip()
        instructions.append(f"## Selected skill: {skill}\n\n{body}")
    assembled = ("\n\n".join(instructions) + "\n").encode("utf-8")
    prompt.write_bytes(assembled)
    selection["skills"] = []
    declaration.write_text(yaml.safe_dump(selection), encoding="utf-8")
    return dict(type="swebench_skill_instructions", files=files, instructions_sha256=sha256(assembled).hexdigest())


def validate_workspace_resources(root, *, prompt_profile=None):
    """Validate fixed Target resources before sending files to the workspace Task."""
    allowed_tools = () if prompt_profile == "qa_text_v1" else ("read_file",)
    native.load_agent_resources(root, allowed_tools)
    if (Path(root) / "team.yaml").is_file():
        from corsi.harness.jiuwenswarm.team_policy import load_team

        load_team(root)


def validate_source_workspace_resources(root, *, prompt_profile=None):
    """Validate source Target resources under its selected workspace tool policy."""
    from corsi.harness.jiuwenswarm.source import task_tools

    allowed_tools = WORKSPACE_TOOLS if prompt_profile in (None, "native") else task_tools(root, prompt_profile)
    native.load_agent_resources(root, allowed_tools)


def _workspace_closed(steps):
    return any(step.get("type") == "process_lifecycle" and _lifecycle_closed(step["lifecycle"]) for step in steps)


def _settled_stop(error):
    """Classify native terminal errors after the process has closed."""
    if not isinstance(error, str):
        return None
    try:
        detail = json.loads(error)
    except ValueError:
        return None
    if not isinstance(detail, dict):
        return None
    if detail.get("code") == "TURN_LIMIT_EXCEEDED":
        return "turn_limit"
    if (
        detail.get("code") == "RUNTIME_ERROR"
        and isinstance(detail.get("message"), str)
        and detail["message"].startswith("Agent tool allowlist denied: ")
    ):
        return "tool_denied"
    message = detail.get("message")
    if detail.get("code") != "RUNTIME_ERROR" or not isinstance(message, str):
        return None
    generation_limit = all(
        marker in message
        for marker in ("BadRequestError: Error code: 400", "generation_limit", "Model output limit reached")
    )
    if message.endswith("APIError: Incomplete model response") or generation_limit:
        # Only the Broker can confirm a gateway stop from trusted observations.
        return "pending_gateway_stop"
    return None


def _run_in_workspace(options, question, source, working, private, *, source_build):
    if "worker_operation" in options:
        raise ValueError("Jiuwen workspace execution requires a Target")
    checked = preflight(options, source_build=source_build)
    skill_event = None
    allowed_tools = None
    if options.get("prompt_profile") in (None, "native"):
        _prepare_workspace_declaration(source)
        allowed_tools = WORKSPACE_TOOLS
        _, skills = native.load_agent_resources(source, allowed_tools)
        if options.get("native_harness"):
            if skills:
                raise ValueError("Native Harness does not accept peripheral Skills")
        else:
            skill_event = _bind_skill_instructions(source, skills)
    result = execute(
        options,
        question,
        source,
        working,
        private,
        checked,
        source_build=source_build,
        allowed_tools=allowed_tools,
        compact_observations=True,
        runs_root=private / "runs",
    )
    steps = result["steps"]
    if skill_event is not None:
        steps.append(skill_event)
    closed = _workspace_closed(steps)
    stop = _settled_stop(result["error"]) if closed else None
    if stop == "pending_gateway_stop":
        steps.append(dict(type="jiuwen_workspace_settled", reason=stop))
    elif stop is not None:
        steps.append(dict(type=WORKSPACE_STOP_EVENT, reason=stop))
        result["settled_error"] = True
    result["ready_for_result"] = closed and (result["error"] is None or stop is not None)
    return result


def run_in_workspace(options, question, source, working, private):
    """Run the fixed Jiuwen Target in a prepared checkout."""
    return _run_in_workspace(options, question, source, working, private, source_build=False)


def run_source_in_workspace(options, question, source, working, private):
    """Run the candidate Jiuwen source artifact in a prepared checkout."""
    return _run_in_workspace(options, question, source, working, private, source_build=True)


def workspace_patch_stop(steps, audit, _max_calls):
    """Recognize a native generation stop corroborated by the trusted gateway."""
    if audit["violations"]:
        return None
    if not any(
        step.get("type") == "jiuwen_workspace_settled" and step.get("reason") == "pending_gateway_stop"
        for step in steps
    ):
        return None
    records = audit["records"]
    if not records or not all(record.get("usage") for record in records):
        return None
    last = records[-1]
    finish = last.get("finish_reason")
    if any(record.get("error") for record in records[:-1]):
        return None
    if (
        last.get("status_code") == 200
        and finish in ("length", "max_output_tokens")
        and last.get("error") == f"Model generation did not complete: {finish}"
    ):
        return "output_limit"
    return None


def workspace_retry(error, trace, *, usage_complete):
    """Retry only after the native process and Broker confirm settlement."""
    if usage_complete and _settled_native_kill(error, trace):
        return True
    return _settled_pre_model_timeout(error, trace) or any(
        _verified_timeout_records(error, trace, broker=broker) is not None for broker in (False, True)
    )


_BROKER_TASK_FAILURE = "Sandbox task failed or timed out"
_GATEWAY_REJECTION = "Invalid request or trusted model budget exhausted"
_CLOSED_GATEWAY_ERRORS = {
    "Model request unsettled after Worker exit": "worker_exit",
    "Model request unsettled after Target exit": "target_exit",
}


def _removed_at_broker_deadline(row):
    return row.get("removed") is True and row.get("timed_out") is True and row.get("exit_code") == 137


def _completed_gateway_request(row):
    return row.get("status_code") == 200 and row.get("finish_reason") in ("stop", "tool_calls") and not row.get("error")


def _accounted_output_limit(row, error):
    finish = row.get("finish_reason")
    expected_error = f"Model generation did not complete: {finish}"
    return (
        finish in ("length", "max_output_tokens")
        and error == expected_error
        and row.get("error") == expected_error
        and row.get("status_code") == 200
        and not any(row.get(key) for key in ("error_kind", "error_code"))
        and usage_is_complete(collect_usage([row]))
    )


def _closed_gateway_request(row, error):
    stage = _CLOSED_GATEWAY_ERRORS.get(error)
    expected = dict(finish_reason=None, usage=None, error=error, error_kind="unsettled", error_stage=stage)
    return (
        stage is not None
        and row.get("status_code") in (None, 200)
        and all(row.get(key) == value for key, value in expected.items())
    )


def _verified_timeout_records(error, trace, *, broker, allow_accounted_output_limit=False):
    if not isinstance(error, str) or not isinstance(trace, list):
        return None
    failure, _, gateway_error = error.partition("; TrustedModelGateway: ")
    if broker:
        containers = [row for row in trace if row.get("type") == "task_container"]
        if failure != _BROKER_TASK_FAILURE or len(containers) != 1:
            return None
        if not _removed_at_broker_deadline(containers[0]):
            return None
    elif not _native_timeout_response(failure) or not _settled_native_exit(trace, 124):
        return None
    gateways = [row for row in trace if row.get("type") == "trusted_model_gateway"]
    if len(gateways) != 1 or gateways[0].get("violations") != []:
        return None
    records = gateways[0].get("records")
    if not isinstance(records, list) or not records or not all(isinstance(row, dict) for row in records):
        return None
    successful = records
    if gateway_error:
        final = records[-1]
        accounted_limit = allow_accounted_output_limit and _accounted_output_limit(final, gateway_error)
        if not accounted_limit and not _closed_gateway_request(final, gateway_error):
            return None
        successful = records[:-1]
        if accounted_limit and not successful:
            return records
    if not usage_is_complete(collect_usage(successful)) or not all(
        _completed_gateway_request(row) for row in successful
    ):
        return None
    return records


def _matches_timeout_usage(records, usage):
    if records is None:
        return False
    if isinstance(usage, UsageStats):
        usage = asdict(usage)
    if not isinstance(usage, dict):
        return False
    observed = asdict(collect_usage(records))
    observed.pop("latency_ms")
    return all(usage.get(key) == value for key, value in observed.items())


def retryable_jiuwen_native_timeout(error, trace, usage):
    """Verify a closed native timeout from its archived gateway audit and usage."""
    records = _verified_timeout_records(error, trace, broker=False)
    if records is None and isinstance(trace, list) and _settled_pre_model_timeout(error, trace):
        if sum(row.get("type") == "trusted_model_gateway" for row in trace) == 1:
            records = []
    return _matches_timeout_usage(records, usage)


def retryable_jiuwen_broker_timeout(error, trace, usage):
    """Verify a removed Broker timeout from its archived gateway audit and usage."""
    return _matches_timeout_usage(_verified_timeout_records(error, trace, broker=True), usage)


def scoreable_jiuwen_execution_timeout(error, trace, usage, *, run_id, execution_id):
    """Verify this managed Task timed out without an independent gateway or cleanup failure."""
    if not error or not execution_id or not isinstance(trace, list):
        return False
    containers = [row for row in trace if row.get("type") == "task_container"]
    gateways = [row for row in trace if row.get("type") == "trusted_model_gateway"]
    if len(containers) != 1 or len(gateways) != 1:
        return False
    container, audit = containers[0], gateways[0]
    if container.get("run_id") != run_id or container.get("execution_id") != execution_id:
        return False
    if container.get("removed") is not True or container.get("cleanup_error"):
        return False
    artifacts = container.get("execution_artifacts")
    if artifacts and artifacts["manifest"]["complete"] is not True:
        return False
    broker = container.get("timed_out") is True
    if broker:
        if container.get("failure_kind") not in (None, "execution_timeout"):
            return False
    else:
        if container.get("timed_out") is not False or container.get("exit_code") != 0 or container.get("failure_kind"):
            return False
        if sum(row.get("type") == "process_lifecycle" for row in trace) != 1:
            return False
    if any(audit.get(key) for key in ("budget_exhausted", "role_budget_rejections", "task_budget_rejections")):
        return False
    records = audit.get("records")
    limit = audit.get("max_calls")
    if not isinstance(records, list) or type(limit) is not int or not 0 < len(records) <= limit:
        return False
    if any(isinstance(row, dict) and row.get("error_code") for row in records):
        return False
    verified = _verified_timeout_records(error, trace, broker=broker, allow_accounted_output_limit=True)
    return _matches_timeout_usage(verified, usage)


def _settled_pre_model_timeout(error, trace):
    return _native_timeout_response(error) and _settled_native_exit(trace, 124, require_empty_audit=True)


def _native_timeout_response(error):
    try:
        native_error = json.loads(error or "")
    except (TypeError, ValueError):
        return False
    return isinstance(native_error, dict) and native_error.get("code") == "TIMEOUT"


def _settled_native_kill(error, trace):
    if not error or not error.startswith(
        "RuntimeError: Invalid upstream response: Expected exactly one terminal result at the end;"
    ):
        return False
    return _settled_native_exit(trace, -9)


def _lifecycle_closed(lifecycle):
    return (
        lifecycle.get("process_exited") is True
        and lifecycle.get("scope_closed") is True
        and not lifecycle.get("cleanup_error")
    )


def _settled_native_exit(trace, returncode, *, require_empty_audit=False):
    def closed_with_returncode(row):
        if row.get("type") != "process_lifecycle":
            return False
        lifecycle = row.get("lifecycle", {})
        return lifecycle.get("returncode") == returncode and _lifecycle_closed(lifecycle)

    closed = any(closed_with_returncode(row) for row in trace)
    return (
        closed
        and any(
            row.get("type") == "trusted_model_gateway"
            and row.get("violations") == []
            and (not require_empty_audit or row.get("records") == [])
            for row in trace
        )
        and any(row.get("type") == "task_container" and row.get("removed") is True for row in trace)
    )


def workspace_round_interrupted(error, trace, last):
    """Recognize a closed Jiuwen round that could not continue interactively."""
    if last.get("agent_id") != "trusted-gateway" or last.get("status_code") != 200:
        return False
    if last.get("error") or not last.get("usage"):
        return False
    try:
        native_error = json.loads(error)
    except ValueError:
        return False
    if not isinstance(native_error, dict) or native_error.get("code") != "INCOMPLETE_RUN":
        return False
    audited = any(row.get("type") == "trusted_model_gateway" and row.get("violations") == [] for row in trace)
    settled = any(
        row.get("type") == "process_lifecycle" and _lifecycle_closed(row.get("lifecycle", {})) for row in trace
    )
    if not audited or not settled:
        return False
    denied = False
    for row in trace:
        if row.get("type") != "upstream_record":
            continue
        record = row.get("record", {})
        if record.get("event_type") == "interaction.auto_denied":
            denied = True
        if (
            denied
            and record.get("event_type") == "execution.error"
            and (record.get("payload") or {}).get("code") == "round_execution_error"
        ):
            return True
    return False


def main(*, source_build=False):
    run_prepared_task(
        partial(execute, source_build=source_build),
        preflight=partial(preflight, source_build=source_build),
        error_label="JiuwenTaskSetupError",
    )


def run_source_task():
    main(source_build=True)
