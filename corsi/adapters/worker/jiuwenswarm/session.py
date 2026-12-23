# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned Jiuwen Process CLI sessions with durable native history and stop receipts."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import stat
import sys
import uuid
from pathlib import Path

import yaml

from corsi.adapters.worker.agentic.workspace import scan
from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, read_json, write_json
from corsi.harness.jiuwenswarm import runner as upstream
from corsi.harness.jiuwenswarm.runtime import ENTRY, PROCESS_FILES
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.telemetry.log_redaction import redact_text

MODEL_ID = "corsi_continuous"
AGENT_INSTRUCTIONS = (
    "Improve only the editable files identified by the current CO-RSI task. "
    "The current task workspace and parent supersede earlier file versions. "
    "Follow the platform delivery rules in each task; never run formal graders "
    "or make promotion decisions. Deliver complete source changes and finish."
)
TOOLS = ["read_file", "write_file", "list_files"]


class JiuwenSwarmSessionDriver(SessionDriver):
    backend = "jiuwenswarm"
    # Isolated workspace means separate source/metadata trees, not an OS sandbox.
    # Native compaction may occur, so full_required is intentionally unsupported.
    capabilities = DriverCapabilities(True, False, False, True)

    @staticmethod
    def normalize_config(config):
        defaults = dict(
            python_executable=sys.executable,
            timeout=900,
            max_turns=30,
            max_tokens=4096,
            preflight_timeout=60,
            env_names=[],
            tools=TOOLS,
            trusted_dirs=[],
            allow_local_execution=False,
            shell_type="auto",
            instructions=AGENT_INSTRUCTIONS,
        )
        required = {"source_dir", "core_source_dir", "api_key_env", "base_url_env"}
        if not isinstance(config, dict) or set(config) - (required | defaults.keys()) or not required <= set(config):
            raise ValueError("Invalid Jiuwen session driver fields")
        result = dict(defaults, **config)
        if not isinstance(result["allow_local_execution"], bool) or result["shell_type"] not in ("auto", "bash"):
            raise ValueError("Expected explicit local execution flag and auto/bash shell")
        for key in ("source_dir", "core_source_dir", "python_executable"):
            value = result.get(key)
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError(f"{key} must be an absolute path")
            result[key] = str(Path(value).absolute())
        for key in ("timeout", "preflight_timeout"):
            value = result.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key} must be a finite positive duration")
        for key in ("max_turns", "max_tokens"):
            if result[key] is None:
                continue
            if type(result[key]) is not int or result[key] < 1:
                raise ValueError(f"{key} must be a positive integer")
        if result["max_turns"] is not None and result["max_turns"] > 1000:
            raise ValueError("max_turns must be at most 1000, matching the pinned Process CLI schema")
        if not isinstance(result["instructions"], str) or not result["instructions"].strip():
            raise ValueError("Session instructions must be non-empty")
        tools = result["tools"]
        if (
            not isinstance(tools, list)
            or any(tool not in (*TOOLS, "bash") for tool in tools)
            or len(set(tools)) != len(tools)
        ):
            raise ValueError("Session tools must be explicit native file tools or bash")
        if not isinstance(result["trusted_dirs"], list) or any(
            not isinstance(path, str) or not Path(path).is_absolute() for path in result["trusted_dirs"]
        ):
            raise ValueError("Native trusted_dirs must be absolute paths")
        for key in ("api_key_env", "base_url_env"):
            if not isinstance(result[key], str) or not result[key].isidentifier():
                raise ValueError(f"{key} accepts an environment variable name, not a value")
        names = result["env_names"]
        if not isinstance(names, list) or any(not isinstance(name, str) or not name.isidentifier() for name in names):
            raise ValueError("env_names accepts environment variable names only")
        result["env_names"] = sorted(set(names + [result["api_key_env"], result["base_url_env"]]))
        if "instructions" not in config:
            result.pop("instructions")  # Preserve existing default session bindings.
        return result

    @staticmethod
    def implementation_files():
        process = Path(sys.modules[ProcessRun.__module__].__file__)
        return (
            Path(upstream.__file__),
            *PROCESS_FILES,
            process,
            process.with_name("_parent_guard.py"),
        )

    def run_turn(self, turn, workspace, prompt_file, state_dir):
        self.capabilities.validate_policy(turn.get("history_policy", "best_effort"))
        return asyncio.run(_run_turn(self.normalize_config(turn["driver"]), turn, workspace, prompt_file, state_dir))

    async def arun_turn(self, turn, workspace, prompt_file, state_dir):
        self.capabilities.validate_policy(turn.get("history_policy", "best_effort"))
        return await _run_turn(self.normalize_config(turn["driver"]), turn, workspace, prompt_file, state_dir)


def _receipt(turn, **values):
    identity = {key: turn[key] for key in TURN_IDENTITY if key in turn}
    write_json(Path(turn["receipt_path"]), dict(identity, **values))


def _stopped(run):
    state = run.state
    return (
        state.get("process_exited") is True
        and state.get("scope_assigned") is True
        and state.get("scope_closed") is True
        and state.get("cleanup_error") is None
    )


def _config(source, cfg):
    template = source / "jiuwenswarm/resources/config.yaml"
    config = yaml.safe_load(template.read_text(encoding="utf-8"))
    config["models"] = {
        "defaults": [
            {
                "model_id": MODEL_ID,
                "alias": MODEL_ID,
                "is_default": True,
                "model_client_config": {
                    "api_key": "${CORSI_JIUWEN_KEY}",
                    "api_base": "${CORSI_JIUWEN_BASE}",
                    "model_name": "${CORSI_JIUWEN_MODEL}",
                    "client_provider": "OpenAI",
                    "timeout": cfg["timeout"],
                    "verify_ssl": True,
                },
                "model_config_obj": {} if cfg["max_tokens"] is None else {"max_tokens": cfg["max_tokens"]},
            }
        ]
    }
    config["rsi"]["enabled"] = False
    config["symphony"]["enabled"] = False
    config["symphony"]["evolution"]["flow"]["enabled"] = False
    config["react"]["evolution"]["skill_evolution"] = False
    config["react"]["ttse"].update(enabled=False, evolve_enabled=False, dream_enabled=False)
    config["memory"]["engine"] = "none"
    config["task_memory"]["enabled"] = False
    config["modes"]["agent"]["memory"]["enabled"] = False
    config["auto_recap"]["enabled"] = False
    if cfg["max_turns"] is None:
        config["react"]["max_iterations"] = None
    config["progressive_tool_enabled"] = False
    config["progressive_tool_optimize"] = False
    if cfg["allow_local_execution"]:
        if not Path("/.dockerenv").is_file():
            raise ValueError("Local execution permission requires a dedicated experiment container")
        # Native host configuration, explicitly opted into by the container Recipe.
        # Tool allowlists and the outer supervised container remain authoritative.
        config["permissions"]["file_guard"]["enabled"] = False
    return yaml.safe_dump(config, allow_unicode=True)


def _session_from_query(stdout, code, request_id):
    lines = stdout.decode("utf-8", "strict").splitlines()
    if len(lines) != 1:
        raise ValueError("Expected one native session query result")
    row = load_json_strict(lines[0])
    expected = dict(
        schema_version="0.1",
        type="query_result",
        sequence=0,
        request_id=request_id,
        operation="session.get",
        status="completed",
        exit_code=0,
    )
    if not isinstance(row, dict) or code != 0:
        raise ValueError("Native session query failed or had inconsistent identity")
    if any(row.get(key) != value for key, value in expected.items()) or row.get("error") is not None:
        raise ValueError("Native session query failed or had inconsistent identity")
    data = row.get("data")
    session = data.get("session") if isinstance(data, dict) else None
    if not isinstance(session, dict):
        raise ValueError("Native session checkpoint is missing")
    if type(session.get("message_count")) is not int or session["message_count"] <= 0:
        raise ValueError("Native session has no persisted message history")
    return session


def _validate_session(session, sid, *, model, project_dir=None):
    if (
        session.get("session_id") != sid
        or session.get("channel_id") != "process_cli"
        or session.get("mode") != "agent.work.normal"
    ):
        raise ValueError("Native session identity, channel or mode changed")
    if session.get("model") != model:
        raise ValueError("Native session model identity changed")
    if project_dir is not None and session.get("project_dir") != str(project_dir):
        raise ValueError("Native session did not bind the run-owned stable workspace")


def _replace_product(root, files):
    """Replace a stopped, scanned product from bytes, never following delivered links."""
    if root.is_symlink():
        raise ValueError("Native product workspace must not be a symlink")
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(mode=0o700)
    for name, data in files.items():
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)


def _scan_product(root, limit):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Native product workspace must be a regular directory")
    return scan(root, limit)


def _discard_unstarted_native(root, claimed_identity):
    """Only discard a directory claimed empty by this turn before native dispatch."""
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            return False
        if claimed_identity is None:
            return not any(root.iterdir())
        if (info.st_dev, info.st_ino) != claimed_identity:
            return False
        shutil.rmtree(root)
        return not root.exists() and not root.is_symlink()
    except FileNotFoundError:
        return not root.exists() and not root.is_symlink()
    except OSError:
        return False


async def _run_turn(cfg, turn, workspace, prompt_file, state_dir):
    dispatched = False
    claimed_native = None
    previous = turn.get("previous_session_id")
    # The pinned catalog persists the resolved selection key, not the request
    # alias. _config installs exactly one model at global index zero.
    selection_key = f"{turn['model']}#0"
    native = Path(turn["directory"]) / "native"
    product = native / "workspace"
    checkpoint = native / "checkpoint.json"
    lifecycles = []
    try:
        source = Path(cfg["source_dir"]).resolve(strict=True)
        core = Path(cfg["core_source_dir"]).resolve(strict=True)
        # Source checks precede all Agent/model dispatch; use the existing pinned verifier.
        await upstream.verify_source(
            source,
            upstream.SWARM_PIN,
            ["pyproject.toml", "jiuwenswarm", "gateway"],
            timeout=cfg["preflight_timeout"],
        )
        await upstream.verify_source(
            core,
            upstream.CORE_PIN,
            ["pyproject.toml", "openjiuwen"],
            timeout=cfg["preflight_timeout"],
        )
        key, base = os.environ.get(cfg["api_key_env"]), os.environ.get(cfg["base_url_env"])
        if not key or not base:
            raise ValueError("Required Jiuwen model environment is missing")
        if not workspace.is_dir() or not prompt_file.is_file():
            raise ValueError("Missing current workspace or task prompt")
        limit = turn["max_product_bytes"]
        if type(limit) is not int or limit <= 0:
            raise ValueError("max_product_bytes must be a positive integer")
        parent_files = _scan_product(workspace, limit)
        if native.is_symlink() or checkpoint.is_symlink():
            raise ValueError("Native session storage must not be a symlink")
        if not previous and native.exists() and any(native.iterdir()):
            raise ValueError("Refusing to reuse unclaimed native session storage")
        native.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not previous:
            info = native.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Native session storage must be a regular directory")
            claimed_native = info.st_dev, info.st_ino
        data, logs = native / "data", native / "logs"
        for directory in (data, data / "config", logs):
            if directory.is_symlink():
                raise ValueError("Native runtime directory must not be a symlink")
            directory.mkdir(exist_ok=True, mode=0o700)
        config_text = _config(source, cfg)
        config_path = data / "config/config.yaml"
        if config_path.is_symlink():
            raise ValueError("Native runtime configuration must not be a symlink")
        if config_path.exists() and config_path.read_text(encoding="utf-8") != config_text:
            raise ValueError("Native configuration changed; start a new session scope")
        config_path.write_text(config_text, encoding="utf-8")
        env = dict(os.environ)
        # SWE-bench opts into compact traces through its Target launch context.
        env.pop("CORSI_JIUWEN_COMPACT_OBSERVATIONS", None)
        env.update(
            JIUWENSWARM_DATA_DIR=str(data),
            JIUWENSWARM_CONFIG_DIR=str(data / "config"),
            JIUWENSWARM_HOME=str(native),
            CORSI_JIUWEN_LOG_DIR=str(logs),
            OPENJIUWEN_RUNTIME_LOG_DIR=str(logs),
            OPENJIUWEN_RUNTIME_LOG_FILE=str(logs / "runtime.log"),
            CORSI_JIUWEN_SOURCE=str(source),
            CORSI_CORE_SOURCE=str(core),
            PYTHONPATH=os.pathsep.join((str(source), str(core))),
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
            CORSI_JIUWEN_KEY=key,
            CORSI_JIUWEN_BASE=base,
            CORSI_JIUWEN_MODEL=turn["model"],
        )
        secrets = [key, base]

        async def execute(kind, request, timeout):
            run = ProcessRun()
            try:
                stdout, stderr = await run.execute(
                    [cfg["python_executable"], "-B", str(ENTRY), f"--{kind}-json", "-"],
                    json.dumps(request).encode(),
                    cwd=native,
                    env=env,
                    timeout=timeout,
                    output_limit=32 * 1024 * 1024,
                    fail_on_output_limit=True,
                )
                if not _stopped(run):
                    raise RuntimeError("Native process shutdown was not verified")
                return stdout, run
            finally:
                lifecycles.append(dict(kind=kind, **run.state))
                # Bound and redact before the shared AgenticMutator archives sidecar files.
                for name, content in (("stdout", run.stdout), ("stderr", run.stderr)):
                    text = redact_text(content.decode("utf-8", "replace"), secrets)
                    (state_dir / f"jiuwen-{len(lifecycles)}-{kind}-{name}.txt").write_text(text, encoding="utf-8")

        async def query(sid):
            request_id = uuid.uuid4().hex
            payload = dict(
                schema_version="0.1",
                type="query",
                operation="session.get",
                params=dict(session_id=sid),
                request_id=request_id,
                timeout_seconds=cfg["preflight_timeout"],
            )
            stdout, run = await execute("query", payload, cfg["preflight_timeout"] + 10)
            return _session_from_query(stdout, run.process.returncode, request_id)

        before_count = 0
        if previous:
            frozen = read_json(checkpoint)
            if frozen.get("session_id") != previous or frozen.get("model") != turn["model"]:
                raise ValueError("Native checkpoint disagrees with the operator session")
            before = await query(previous)
            _validate_session(before, previous, model=selection_key, project_dir=product)
            before_count = before["message_count"]
            if before_count != frozen.get("message_count"):
                raise ValueError("Native message history changed outside this operator")
        elif checkpoint.exists():
            raise ValueError("Unexpected existing native checkpoint")
        if product.is_symlink():
            raise ValueError("Native product workspace must not be a symlink")
        if product.exists():
            _scan_product(product, limit)
        # Native project_dir is immutable after the first turn. Keep its path stable,
        # but reset every byte from the current CO-RSI parent, including deletions.
        _replace_product(product, parent_files)
        prompt = prompt_file.read_text(encoding="utf-8").replace(str(workspace), str(product))
        trusted_dirs = [str(product), *cfg["trusted_dirs"]]
        if "bash" in cfg["tools"]:
            scratch = native / "state"
            if scratch.is_symlink():
                raise ValueError("Native scratch directory must not be a symlink")
            scratch.mkdir(exist_ok=True, mode=0o700)
            trusted_dirs.append(str(scratch))
            prompt += (
                f"\nManaged persistent scratch directory: {scratch}. "
                "Store training jobs and models here; deliver source only in WORKSPACE.\n"
            )
        request_id = uuid.uuid4().hex
        agent_instructions = cfg.get("instructions", AGENT_INSTRUCTIONS)
        if cfg["shell_type"] == "bash":
            agent_instructions += (
                ' Set shell_type="bash" explicitly on every bash tool call; '
                "use the native tool parameter, never the auto shell."
            )
        request = dict(
            schema_version="0.1",
            type="run",
            request_id=request_id,
            input=prompt,
            mode="agent.work.normal",
            model=MODEL_ID,
            skills=[],
            mcp=[],
            agent=dict(
                name="corsi_continuous",
                instructions=agent_instructions,
                tools=cfg["tools"],
                skills=[],
                max_iterations=cfg["max_turns"],
            ),
            permissions=dict(tools={name: "allow" for name in cfg["tools"]}),
            workspace=dict(cwd=str(product), project_dir=str(product), trusted_dirs=trusted_dirs),
            timeout_seconds=cfg["timeout"],
            max_turns=cfg["max_turns"],
        )
        if previous:
            request["session_id"] = previous
        dispatched = True
        stdout, native_run = await execute("run", request, cfg["timeout"] + 15)
        result, _records, _usage = upstream.parse_response(
            stdout.decode("utf-8", "strict"), native_run.process.returncode, request_id
        )
        if result["status"] != "completed" or result.get("error") is not None:
            raise ValueError("Native Agent did not deliver a completed turn")
        sid = result["session_id"]
        if previous and sid != previous:
            raise ValueError("Native Agent resumed a different session")
        after = await query(sid)
        _validate_session(after, sid, model=selection_key, project_dir=product)
        if after["message_count"] <= before_count:
            raise ValueError("Native session did not persist this turn in history")
        delivered = _scan_product(product, limit)
        if _scan_product(workspace, limit) != parent_files:
            raise ValueError("Current parent workspace changed outside the native product")
        # Copy all files back, not just editable paths: the existing Scope must see
        # and reject observable/additional-path changes itself before any import.
        _replace_product(workspace, delivered)
        write_json(
            checkpoint,
            dict(
                session_id=sid,
                model=turn["model"],
                message_count=after["message_count"],
                last_request_id=request_id,
                parent_snapshot=turn["parent_snapshot"],
            ),
        )
        evidence = dict(
            prior_message_count=before_count,
            message_count=after["message_count"],
            native_history_persisted=True,
            full_history_verified=False,
        )
        _receipt(
            turn,
            status="completed",
            dispatched=True,
            safe_to_resume=True,
            native_session_id=sid,
            resumed=bool(previous),
            history_evidence=evidence,
            lifecycle=lifecycles,
            usage=dict(
                native_session_id=sid,
                sequence=turn["sequence"],
                input_tokens=_usage.prompt_tokens,
                output_tokens=_usage.completion_tokens,
                total_tokens=_usage.total_tokens,
                calls=_usage.llm_calls,
                complete=not _usage.usage_unknown,
                source="jiuwenswarm.process_cli",
            ),
        )
        return dict(
            status="completed", native_session_id=sid, resumed=bool(previous), answer=upstream.final_answer(_records)
        )
    except BaseException as error:
        # A synchronous first-turn failure is recoverable only after our local
        # initialization was removed. Never discard an existing/uncertain session.
        safe_to_resume = not dispatched and not previous and _discard_unstarted_native(native, claimed_native)
        _receipt(
            turn,
            status="failed",
            dispatched=dispatched,
            safe_to_resume=safe_to_resume,
            native_session_id=previous,
            resumed=bool(previous),
            reason=type(error).__name__,
            lifecycle=lifecycles,
        )
        raise


SESSION_DRIVER = JiuwenSwarmSessionDriver.__name__
