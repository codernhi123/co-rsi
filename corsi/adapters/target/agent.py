# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native Target: the complete managed Harness execution and usage flow."""

import asyncio
import json
import os
import sys
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory

from corsi.adapters.shared.backends import create_target
from corsi.adapters.shared.task_workspace import (
    LEGACY_WORKSPACE as LEGACY_WORKSPACE,
)
from corsi.adapters.shared.task_workspace import WORKSPACE_STOP_EVENT, validate_workspace_harness
from corsi.adapters.target.base import Target
from corsi.contracts.benchmark import AdapterError, execution_spec, validate_execution_input
from corsi.harness.harness_options import native_llm, native_options, normalize_native_target
from corsi.substrate.configuration import number, text
from corsi.substrate.metering.external_usage import collect_usage, reported_token_counts, usage_is_complete
from corsi.substrate.process.pythonpath import filtered_pythonpath_value
from corsi.substrate.sandbox import git_workspace
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.substrate.telemetry.log_redaction import redact


class _TaskArtifacts:
    """Publish outputs without replaying the execution journal.

    The Runner validates references against the main run when recording results.
    """

    def __init__(self, directory, run_id):
        self.archive = Archive(Path(directory) / "agent-outputs", run_id)

    def write_json_artifact(self, relative, content):
        prefix = "agent-outputs/"
        if not relative.startswith(prefix):
            raise ValueError("Task artifacts must stay in agent-outputs")
        reference = self.archive.write_json_artifact(relative.removeprefix(prefix), content)
        return dict(reference, path=prefix + reference["path"])

    def write_patch(self, name, data):
        reference = self.archive.write_artifact(f"{name}.patch", data)
        return dict(reference, path=f"agent-outputs/{reference['path']}")


class UnsupportedWorkspaceOptions(ValueError):
    """A host ACP workspace cannot enforce these requested runtime guarantees."""

    def __init__(self, options):
        self.options = tuple(options)
        super().__init__("Local ACP Git workspace cannot enforce " + ", ".join(options))


class LocalTarget(Target):
    metering = "external"
    execution_timeout = 120
    retry_safe = False
    requires_usage = True

    @property
    def allow_failure_scores(self):
        return self.config["failure_policy"] == "score"

    @property
    def score_on_model_call_budget(self):
        return self.config.get("score_on_model_call_budget") is True

    @property
    def score_on_execution_timeout(self):
        return self.config.get("score_on_execution_timeout") is True

    @property
    def usage_metric(self):
        return "tokens" if self.allow_failure_scores else None

    @property
    def usage_provider(self):
        return self.config["provider"]

    @property
    def usage_model(self):
        return os.environ.get(self.config["model_env"], "")

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = normalize_native_target(config, base_dir)
        if value.get("upstream_stream") and not value.get("trusted_model_gateway"):
            raise ValueError("Target upstream streaming requires the trusted gateway")
        if "transport" in value and value["transport"] not in ("native", "acp"):
            raise ValueError(f"Unsupported LocalTarget transport: {value['transport']!r}")
        if value.get("container_image"):
            raise ValueError(
                "LocalTarget is host-only; use SandboxAgentTarget(transport='acp') for container_image runs"
            )
        return value

    @classmethod
    def validate_execution_spec(cls, config, spec):
        if "workspace" not in spec:
            return
        kind = spec["workspace"].get("kind")
        if kind == "git":
            from corsi.harness.registry import harness

            backend = config.get("backend", "liteagent")
            selected = harness(backend)
            custom_runtime = any(config.get(key) for key in ("gateway_url", "container_image", "acp_command"))
            local_acp = config.get("transport", selected.transport) == "acp" and not custom_runtime
            if (
                spec.get("result") != {"kind": "git_patch"}
                or not local_acp
                or config.get("acp_backend", backend) != backend
            ):
                raise ValueError(
                    "LocalTarget does not support workspace kind 'git' with this configuration; "
                    "use a local ACP repository Target with a git_patch result"
                )
            validate_workspace_harness(selected)
            unsupported = [
                key for key in ("trusted_model_gateway", "model_only_network", "max_calls", "upstream_stream")
                if config.get(key)
            ]
            if config.get("metering") == "gateway":
                unsupported.append("metering=gateway")
            if config.get("isolation_level") not in (None, "os_light"):
                unsupported.append("isolation_level")
            if unsupported:
                raise UnsupportedWorkspaceOptions(unsupported)
            return
        if kind == "interactive_env":
            from corsi.contracts.environment import InteractiveEnvironment
            from corsi.harness.registry import harness, resolve

            backend = config.get("backend", "liteagent")
            selected = harness(backend)
            if config.get("transport") != "acp" and "interactive_env" not in selected.task_kinds:
                raise ValueError(f"Harness {backend!r} does not support interactive_env execution")
            if config.get("container_image"):
                raise ValueError("interactive_env currently requires host execution")
            provider = resolve(spec["workspace"]["provider"])
            if not isinstance(provider, type) or not issubclass(provider, InteractiveEnvironment):
                raise ValueError("interactive_env provider must subclass InteractiveEnvironment")
            return
        raise ValueError(f"LocalTarget does not support workspace kind: {kind!r}")

    @classmethod
    def from_runtime(cls, config, runtime):
        target = cls(runtime["directory"], runtime["run_id"], config)
        conditions = runtime.get("conditions", {})
        cls.validate_execution_spec(target.config, execution_spec(conditions))
        target.execution.update(conditions)
        return target

    def _uses_acp_transport(self) -> bool:
        if self.config.get("transport") == "acp":
            return True
        if self.config.get("transport") is not None:
            return False
        from corsi.harness.registry import harness as resolve_harness

        return resolve_harness(self.config["backend"]).task == "corsi.adapters.target.agent:AgentTarget"

    def __init__(self, directory, run_id, config):
        self.directory, self.run_id = Path(directory), run_id
        self.config = self.normalize_config(config, base_dir=None)
        self.execution_timeout = self.config["timeout"]
        self.execution = {}
        if "requires_usage" in self.config:
            self.requires_usage = bool(self.config["requires_usage"])
        elif self._uses_acp_transport() and self.config.get("metering") != "gateway":
            self.requires_usage = False

    def execute(self, snapshot_id, task, *, timeout):
        return self.execute_with_recovery(snapshot_id, task, timeout=timeout, previous_failures=[])

    def execute_with_recovery(self, snapshot_id, task, *, timeout, previous_failures):
        number(timeout, "timeout")
        prompt = text(task.public_input.get("prompt"), "prompt")
        if self._uses_acp_transport():
            return self._execute_acp(snapshot_id, task, prompt, timeout=timeout)
        # Credentials are read only in the execution process, never serialized.
        llm = self._model_config()
        cap = self.config["max_retry_tokens"] or self.config["max_tokens"]
        for failure in previous_failures:
            prior = failure.get("output", {})
            requested = prior.get("request_max_tokens", llm["max_tokens"])
            if type(requested) is int and requested > 0:
                llm["max_tokens"] = min(
                    cap,
                    max(
                        llm["max_tokens"],
                        requested * (2 if prior.get("failure_kind") == "output_limit" else 1),
                    ),
                )
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "agent-snapshot"), create=False)
        snapshot = store.load(snapshot_id)
        archive = _TaskArtifacts(self.directory, self.run_id)
        adapter = self._adapter(llm, timeout)
        return self._execute(adapter, store, snapshot, archive, task, prompt, llm, previous_failures)

    def _model_config(self):
        return native_llm(self.config)

    def _execute_acp(self, snapshot_id, task, prompt, *, timeout):
        from corsi.adapters.benchmark.pinned_data import digest
        from corsi.contracts.acp import McpServerSpec, ProtocolHandshakeError, TransportInterruptedError
        from corsi.contracts.environment import EnvironmentHandle
        from corsi.harness.registry import HARNESSES, resolve
        from corsi.harness.transport import build_acp_spawn_spec, create_transport
        from corsi.substrate.acp import AllowAllPermissionHandler
        from corsi.substrate.acp.jsonrpc import JsonRpcError
        from corsi.substrate.process.supervision import ExecutionUncertain
        from corsi.substrate.storage._archive_storage import read_regular

        started = time.monotonic()
        spec = execution_spec(getattr(self, "execution", {}))
        workspace_kind = spec.get("workspace", {}).get("kind")
        git_mode = workspace_kind == "git"
        if git_mode:
            self.validate_execution_spec(self.config, spec)
        deadline = started + min(float(timeout), float(self.execution_timeout))

        def remaining():
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise TimeoutError("Git workspace execution deadline exceeded")
            return seconds

        workspace = validate_execution_input(spec, getattr(task, "execution_input", None))
        env_mode = workspace is not None and workspace_kind == "interactive_env"

        backend = str(self.config.get("acp_backend") or self.config.get("backend") or "liteagent")
        command = tuple(self.config.get("acp_command") or ())
        execution_id = os.environ.get("CORSI_EXECUTION_ID") or f"acp-{uuid.uuid4().hex[:12]}"
        home_dir = self.directory / "acp-homes" / execution_id
        model_env = {}
        for dst, key_name in (
            ("OPENAI_API_KEY", "api_key_env"),
            ("OPENAI_BASE_URL", "base_url_env"),
            ("OPENAI_MODEL", "model_env"),
        ):
            env_key = self.config.get(key_name)
            env_val = os.environ.get(env_key) if env_key else None
            if env_val:
                model_env[dst] = env_val
        filtered_pp = filtered_pythonpath_value()
        if filtered_pp:
            model_env["PYTHONPATH"] = filtered_pp
        api_key = model_env.get("OPENAI_API_KEY")
        extra_secrets = [api_key] if api_key else []

        def _build_token_usage(reported):
            model_name = model_env.get("OPENAI_MODEL") or self.config.get("model_name") or ""
            if isinstance(reported, Mapping):
                inp = reported.get("input_tokens", reported.get("prompt_tokens"))
                out = reported.get("output_tokens", reported.get("completion_tokens"))
                if all(type(v) is int and v >= 0 for v in (inp, out)):
                    return {
                        "provider": self.config.get("provider"),
                        "model": model_name,
                        "complete": True,
                        "usage_unknown": False,
                        "usage": {"input_tokens": inp, "output_tokens": out},
                        "granularity": "aggregate",
                    }
            return {
                "provider": self.config.get("provider"),
                "model": model_name,
                "complete": False,
                "usage_unknown": True,
                "usage": {},
                "granularity": "aggregate",
            }

        def _write_mcp_endpoint(endpoint_dir: Path, endpoint, *, server_name: str = "corsi-benchmark") -> McpServerSpec:
            ep_path = endpoint_dir / "benchmark-endpoint.json"
            payload = {
                "url": endpoint.url,
                "token": endpoint.token,
                "tools": [dict(t) for t in endpoint.tools],
                "timeout": float(endpoint.timeout),
                "server_name": server_name,
            }
            fd = os.open(ep_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            mcp_env = {}
            filtered_pythonpath = filtered_pythonpath_value()
            if filtered_pythonpath:
                mcp_env["PYTHONPATH"] = filtered_pythonpath
            return McpServerSpec(
                name=server_name,
                transport="stdio",
                command=(
                    sys.executable,
                    "-m",
                    "corsi.adapters.shared.mcp_services",
                    "benchmark-http",
                    "--endpoint-file",
                    str(ep_path),
                ),
                env=mcp_env,
            )

        with ExitStack() as stack:
            resources = None
            if (self.directory / "snapshots").is_dir():
                store = SnapshotStore(self.directory, FileRules(lambda _: True, "agent-snapshot"), create=False)
                snapshot = store.load(snapshot_id)
                resources = stack.enter_context(store.materialize(snapshot))
                model_env["CORSI_CANDIDATE_DIR"] = str(resources)
            working = Path(stack.enter_context(TemporaryDirectory(prefix="corsi-agent-acp-"))).resolve()
            if git_mode:
                try:
                    archive = Path(git_workspace.workspace_mounts(workspace)[0]["Source"])
                    working = git_workspace.stage_workspace(
                        workspace, working / "repository", timeout=remaining(), archive=archive
                    )
                except TimeoutError:
                    raise
                except (OSError, ValueError, SubprocessError) as exc:
                    raise AdapterError(f"Git workspace preparation failed: {exc}", fatal=True) from exc
            endpoint_dir = Path(stack.enter_context(TemporaryDirectory(prefix="corsi-mcp-ep-"))).resolve()
            gateway_url = self.config.get("gateway_url")
            selected_entry = HARNESSES.get(backend)
            uses_jiuwenswarm_runtime = bool(
                selected_entry is not None and selected_entry.runtime_provider == "jiuwenswarm"
            )
            jiuwen_repository = git_mode and uses_jiuwenswarm_runtime
            if jiuwen_repository:
                from corsi.harness.jiuwenswarm.repository import repository_prompt, session_usage

                prompt = repository_prompt(resources, prompt, working)
            session_id = None
            raw_candidate_binary = self.config.get("candidate_binary")
            candidate_binary = Path(raw_candidate_binary) if raw_candidate_binary else None
            runtime_provider = None
            runtime_handle = None
            runtime_bin_dir = None
            if gateway_url:
                if not uses_jiuwenswarm_runtime and not command:
                    raise ValueError(
                        f"gateway_url is only supported for JiuwenSwarm runtime backends or custom acp_command, "
                        f"got backend={backend!r}"
                    )
                from corsi.harness.runtime.jiuwenswarm import RemoteGatewayRuntimeProvider

                runtime_provider = RemoteGatewayRuntimeProvider(
                    gateway_url,
                    backend=backend,
                    home_dir=home_dir,
                    model_env=model_env or None,
                    adapter_command=command,
                )
            elif uses_jiuwenswarm_runtime and not command:
                from corsi.harness.runtime.jiuwenswarm import JiuwenSwarmRuntimeProvider, resolve_managed_bin_dir

                mode = None
                if git_mode:
                    from corsi.harness.jiuwenswarm.task_policy import WORKSPACE_MODE

                    mode = WORKSPACE_MODE
                runtime_bin_dir = resolve_managed_bin_dir(
                    python_executable=self.config.get("python_executable"),
                    environment=self.config.get("environment"),
                )
                runtime_provider = JiuwenSwarmRuntimeProvider(
                    work_mode=mode,
                    backend=backend,
                    home_dir=home_dir,
                    model_env=model_env or None,
                )
            transport = create_transport("acp", session_mode="stateless", max_turns=self.config.get("max_turns"))

            async def _run_prompt(working_dir, effective_prompt, mcp_servers, deadline_sec):
                nonlocal runtime_handle, session_id
                if runtime_provider is not None:
                    start_kwargs = {
                        "working_dir": Path(working_dir),
                        "home_dir": home_dir,
                        "model_env": model_env or None,
                        "candidate_dir": resources,
                        "candidate_binary": candidate_binary,
                        "adapter_command": command,
                    }
                    if not gateway_url:
                        start_kwargs["bin_dir"] = runtime_bin_dir
                    runtime_handle = await runtime_provider.start(**start_kwargs)
                    effective_spec = runtime_handle.spawn_spec
                else:
                    effective_spec = build_acp_spawn_spec(
                        backend,
                        home_dir=home_dir,
                        model_env=model_env or None,
                        candidate_binary=candidate_binary,
                        adapter_command=command,
                    )
                try:
                    session = await transport.open_session(
                        effective_spec,
                        cwd=Path(working_dir),
                        mcp_servers=mcp_servers,
                        permission_handler=AllowAllPermissionHandler(),
                        **({"repository_mode": mode} if jiuwen_repository else {}),
                    )
                    try:
                        if jiuwen_repository:
                            session_id = session.session_id
                        limit = remaining() if git_mode else deadline_sec
                        return await session.prompt(effective_prompt, timeout_sec=limit)
                    finally:
                        await session.close()
                finally:
                    if runtime_provider is not None and runtime_handle is not None:
                        await runtime_provider.stop(runtime_handle)

            async def _run_with_env(working_dir):
                limit_sec = min(float(timeout), float(self.execution_timeout))
                if not env_mode:
                    mcp_servers = []
                    effective_prompt = prompt
                    env_handle = getattr(task, "environment_handle", None)
                    if isinstance(env_handle, EnvironmentHandle):
                        extra_secrets.append(env_handle.endpoint.token)
                        mcp_servers.append(_write_mcp_endpoint(endpoint_dir, env_handle.endpoint))
                        if env_handle.prompt_addon:
                            effective_prompt = f"{prompt}\n\n{env_handle.prompt_addon}"
                    turn_result = await _run_prompt(working_dir, effective_prompt, mcp_servers, limit_sec)
                    return turn_result, None, None

                env_cls = resolve(spec["workspace"]["provider"])
                env = env_cls.from_execution(
                    spec["workspace"].get("config", {}),
                    directory=self.directory,
                    run_id=self.run_id,
                )
                deadline = min(time.time() + limit_sec, float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf")))
                env_artifact = None
                try:
                    try:
                        handle = await env.start(
                            task,
                            workspace,
                            snapshot_id=snapshot_id,
                            working_dir=Path(working_dir),
                            deadline=deadline,
                        )
                    except ExecutionUncertain:
                        raise
                    except Exception as exc:
                        return None, env.classify_infrastructure_error(exc), None
                    extra_secrets.append(handle.endpoint.token)
                    mcp_servers = [_write_mcp_endpoint(endpoint_dir, handle.endpoint)]
                    effective_prompt = f"{prompt}\n\n{handle.prompt_addon}" if handle.prompt_addon else prompt
                    turn_result = await _run_prompt(working_dir, effective_prompt, mcp_servers, limit_sec)
                    if turn_result.stop_reason in ("end_turn", "max_turns"):
                        try:
                            env_artifact = await env.finish(
                                task,
                                snapshot_id=snapshot_id,
                                archive_dir=self.directory,
                                deadline=deadline,
                            )
                            if not isinstance(env_artifact, dict):
                                raise ValueError("Environment finish did not return an ArtifactRef")
                            art_path = env_artifact.get("path")
                            art_sha = env_artifact.get("sha256")
                            if not isinstance(art_path, str) or not isinstance(art_sha, str):
                                raise ValueError("Environment finish ArtifactRef requires path and sha256")
                            if digest(read_regular(self.directory, art_path)) != art_sha:
                                raise ValueError("Interactive environment artifact digest mismatch")
                        except ExecutionUncertain:
                            raise
                        except Exception as exc:
                            return turn_result, env.classify_infrastructure_error(exc), None
                    return turn_result, None, env_artifact
                finally:
                    await env.close()

            try:
                turn, env_error, env_artifact = asyncio.run(_run_with_env(working))
                patch_artifact = None
                if git_mode and turn.stop_reason in ("end_turn", "max_turns"):
                    try:
                        patch = git_workspace.export_patch(Path(working), workspace["base_commit"], timeout=remaining())
                        outputs = _TaskArtifacts(self.directory, self.run_id)
                        patch_artifact = outputs.write_patch(uuid.uuid4().hex, patch)
                    except TimeoutError as exc:
                        reported = turn.reported_usage
                        if jiuwen_repository and reported is None and session_id:
                            reported = session_usage(
                                home_dir, session_id, working, turn_limited=turn.stop_reason == "max_turns"
                            )
                        token_usage = _build_token_usage(reported)
                        evidence = redact(
                            {
                                "snapshot_id": snapshot_id,
                                "task_id": task.task_id,
                                "content_id": task.content_id,
                                "repetition": task.repetition,
                                "answer": turn.output_text,
                                "stop_reason": turn.stop_reason,
                                "error": f"Git patch export timed out: {exc}",
                                "failure_kind": "TimeoutError",
                                "reported_usage": reported,
                                "usage_unknown": token_usage["usage_unknown"],
                                "events": [{"kind": ev.kind, "payload": dict(ev.payload)} for ev in turn.events],
                            },
                            extra_secrets,
                        )
                        facts = {
                            "status": "failed",
                            "output": evidence,
                            "artifacts": [],
                            "elapsed": time.monotonic() - started,
                            "token_usage": token_usage,
                        }
                        raise AdapterError(
                            f"Git patch export timed out: {exc}", retryable=False, fatal=False, facts=facts
                        ) from exc
                    except (OSError, ValueError, SubprocessError) as exc:
                        env_error = f"Git patch export failed: {exc}"
            except TransportInterruptedError as exc:
                partial_events = [
                    {"kind": ev.kind, "payload": dict(ev.payload)} for ev in exc.partial_events
                ]
                evidence = redact(
                    {
                        "snapshot_id": snapshot_id,
                        "task_id": task.task_id,
                        "content_id": task.content_id,
                        "repetition": task.repetition,
                        "answer": "",
                        "stop_reason": "cancelled",
                        "reported_usage": None,
                        "usage_unknown": True,
                        "events": partial_events,
                    },
                    extra_secrets,
                )
                facts = {
                    "status": "failed",
                    "output": evidence,
                    "answer": evidence["answer"],
                    "artifacts": [],
                    "elapsed": time.monotonic() - started,
                    "token_usage": _build_token_usage(None),
                }
                raise AdapterError(f"ACP target interrupted: {exc}", cancelled=True, facts=facts) from exc
            except TimeoutError:
                raise
            except (ProtocolHandshakeError, JsonRpcError, OSError) as exc:
                evidence = redact(
                    {
                        "snapshot_id": snapshot_id,
                        "task_id": task.task_id,
                        "content_id": task.content_id,
                        "repetition": task.repetition,
                        "answer": "",
                        "stop_reason": "error",
                        "error": str(exc),
                        "reported_usage": None,
                        "usage_unknown": True,
                        "events": [],
                    },
                    extra_secrets,
                )
                facts = {
                    "status": "failed",
                    "output": evidence,
                    "answer": "",
                    "artifacts": [],
                    "elapsed": time.monotonic() - started,
                    "token_usage": _build_token_usage(None),
                }
                raise AdapterError(f"ACP target transport error: {exc}", fatal=True, facts=facts) from exc

        reported = turn.reported_usage if turn is not None else None
        usage_source = "acp"
        if jiuwen_repository and reported is None and session_id:
            reported = session_usage(home_dir, session_id, working, turn_limited=turn.stop_reason == "max_turns")
            usage_source = "session"
        token_usage = _build_token_usage(reported)
        if env_error is not None:
            evidence = redact(
                {
                    "snapshot_id": snapshot_id,
                    "task_id": task.task_id,
                    "content_id": task.content_id,
                    "repetition": task.repetition,
                    "answer": turn.output_text if turn is not None else "",
                    "stop_reason": turn.stop_reason if turn is not None else "error",
                    "error": env_error,
                    "failure_kind": "configuration",
                    "reported_usage": reported,
                    "usage_unknown": token_usage["usage_unknown"],
                    "events": (
                        [{"kind": ev.kind, "payload": dict(ev.payload)} for ev in turn.events]
                        if turn is not None
                        else []
                    ),
                },
                extra_secrets,
            )
            facts = {
                "status": "failed",
                "output": evidence,
                "artifacts": [],
                "elapsed": time.monotonic() - started,
                "token_usage": token_usage,
            }
            raise AdapterError(env_error, fatal=True, facts=facts)

        ok = turn.stop_reason in ("end_turn", "max_turns")
        evidence = redact(
            {
                "snapshot_id": snapshot_id,
                "task_id": task.task_id,
                "content_id": task.content_id,
                "repetition": task.repetition,
                "answer": turn.output_text,
                "stop_reason": turn.stop_reason,
                "reported_usage": reported,
                "usage_unknown": token_usage["usage_unknown"],
                "events": [{"kind": ev.kind, "payload": dict(ev.payload)} for ev in turn.events],
            },
            extra_secrets,
        )
        facts = {
            "status": "completed" if ok else "failed",
            "output": evidence,
            "artifacts": [env_artifact] if env_artifact is not None else [],
            "elapsed": time.monotonic() - started,
            "token_usage": token_usage,
        }
        if patch_artifact is not None:
            if token_usage["complete"]:
                counts = reported_token_counts(reported)
                if counts is None:
                    facts.update(status="failed", token_usage=_build_token_usage(None))
                    evidence["usage_unknown"] = True
                    raise AdapterError("Inconsistent ACP token usage", fatal=True, facts=facts)
                evidence["usage"] = counts
                facts["usage"] = {"tokens": counts["total_tokens"]}
                calls = reported.get("model_calls")
                if type(calls) is int and calls > 0:
                    token_usage["call_count"] = calls
            # Aggregate counts are usable for local comparisons, not a gateway audit receipt.
            evidence["external_usage_complete"] = False
            evidence["usage_source"] = usage_source
            evidence["trace"] = [dict(type=WORKSPACE_STOP_EVENT, reason=turn.stop_reason)]
            facts["artifacts"] = [patch_artifact]
            facts["result_artifacts"] = {"git_patch": patch_artifact}
        elif env_mode and env_artifact is not None:
            facts["result_artifacts"] = {spec["result"]["artifact_name"]: env_artifact}
        else:
            facts["answer"] = evidence["answer"]
        if not ok:
            raise AdapterError(
                f"ACP target failed with stop_reason={turn.stop_reason!r}",
                facts=facts,
            )
        return facts

    def _adapter(self, llm, timeout):
        options = native_options(self.config)
        from corsi.harness.registry import harness as resolve_harness

        task_options = resolve_harness(self.config["backend"]).task_options
        options.update({key: self.config[key] for key in task_options if key in self.config})
        if self.config["backend"] == "liteagent":
            from corsi.substrate.sandbox.service_network import web_options

            options["web"] = web_options(self.config)
        options["timeout"] = min(timeout, self.execution_timeout)
        return create_target(llm, self.config["backend"], **options)

    def validate_candidate(self, files):
        from corsi.harness.registry import harness, resolve
        check = harness(self.config["backend"]).candidate_check
        if check:
            resolve(check)(files, self.config)

    @staticmethod
    def allows_incomplete_usage(evidence):
        return evidence.get("recovered_gateway_timeout") is True or evidence.get("recovered_gateway_rate_limit") is True

    def _recovered_gateway_rate_limit(self, trace, usage, *, interactive=False):
        from corsi.substrate.sandbox.audit import verified_rate_limit_recovery

        backend = self.config["backend"]
        enabled = backend in {"jiuwenswarm", "jiuwenswarm-source"} or (interactive and backend == "liteagent")
        return enabled and verified_rate_limit_recovery(trace, asdict(usage), require_endpoint=backend == "liteagent")

    def _recovered_gateway_timeout(self, answer, trace, usage):
        if self.config["backend"] != "liteagent" or not answer.strip():
            return False
        audit = next((row for row in trace if row.get("type") == "trusted_model_gateway"), None)
        if audit is None or audit["violations"]:
            return False
        records = audit["records"]
        if not records or records[-1].get("error"):
            return False
        successful = [row for row in records if not row.get("error")]
        timeouts = len(records) - len(successful)
        return (
            0 < len(successful) <= self.config["max_turns"]
            and 0 < usage.missing_usage_calls <= timeouts
            and all(
                row.get("retryable_timeout") is True and row.get("error_kind") == "timeout"
                for row in records
                if row.get("error")
            )
            and usage_is_complete(collect_usage(successful))
        )

    def _task_context(self, task, snapshot_id):
        return dict(
            run_id=self.run_id,
            task_id=task.task_id,
            execution_id=os.environ.get("CORSI_EXECUTION_ID"),
            deadline=float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf")),
            **({"artifact_directory": str(self.directory)} if "execution_artifacts" in self.config else {}),
        )

    async def _run_interactive(self, adapter, resources, prompt, working, context, task, snapshot_id, spec, workspace):
        from corsi.adapters.benchmark.pinned_data import digest
        from corsi.harness.registry import resolve
        from corsi.substrate.metering.external_usage import UsageStats
        from corsi.substrate.process.supervision import ExecutionUncertain
        from corsi.substrate.storage._archive_storage import read_regular

        env_cls = resolve(spec["workspace"]["provider"])
        env = env_cls.from_execution(
            spec["workspace"].get("config", {}),
            directory=self.directory,
            run_id=self.run_id,
        )
        deadline = min(time.time() + min(adapter.timeout, self.execution_timeout), context["deadline"])
        result = ("", [], UsageStats(), None)
        cancelled = None
        env_artifact = None
        runtime_token = None
        try:
            try:
                handle = await env.start(
                    task,
                    workspace,
                    snapshot_id=snapshot_id,
                    working_dir=Path(working),
                    deadline=deadline,
                )
            except ExecutionUncertain:
                raise
            except asyncio.CancelledError as exc:
                cancelled = exc
                raise
            except Exception as exc:
                return ("", [], UsageStats(), env.classify_infrastructure_error(exc)), None, None, None
            endpoint = handle.endpoint.to_dict()
            runtime_token = endpoint["token"]
            effective_prompt = f"{prompt}\n\n{handle.prompt_addon}" if handle.prompt_addon else prompt
            run_ctx = dict(
                context,
                deadline=deadline,
                runtime_tools=endpoint,
                allow_no_final_text=True,
            )
            try:
                result = await adapter.arun_task(resources, effective_prompt, working, ctx=run_ctx)
            except asyncio.CancelledError as exc:
                cancelled = exc
                result = getattr(exc, "target_result", None)
                if result is None:
                    raise
            answer, trace, usage, error = result
            if cancelled is None and error is None:
                try:
                    env_artifact = await env.finish(
                        task,
                        snapshot_id=snapshot_id,
                        archive_dir=self.directory,
                        deadline=deadline,
                    )
                    if not isinstance(env_artifact, dict):
                        raise ValueError("Environment finish did not return an ArtifactRef")
                    art_path = env_artifact.get("path")
                    art_sha = env_artifact.get("sha256")
                    if not isinstance(art_path, str) or not isinstance(art_sha, str):
                        raise ValueError("Environment finish ArtifactRef requires path and sha256")
                    if digest(read_regular(self.directory, art_path)) != art_sha:
                        raise ValueError("Interactive environment artifact digest mismatch")
                except ExecutionUncertain:
                    raise
                except Exception as exc:
                    result = (answer, trace, usage, env.classify_infrastructure_error(exc))
                    env_artifact = None
        finally:
            await env.close()
        return result, cancelled, env_artifact, runtime_token

    def _execute(self, adapter, store, snapshot, archive, task, prompt, llm, previous_failures):
        del previous_failures
        snapshot_id = snapshot.snapshot_id
        started = time.monotonic()
        cancelled = None
        env_artifact = None
        extra_secrets = []
        with (
            store.materialize(snapshot) as resources,
            TemporaryDirectory(prefix="corsi-agent-task-") as working,
        ):
            context = self._task_context(task, snapshot_id)
            spec = execution_spec(getattr(self, "execution", {}))
            workspace = validate_execution_input(spec, getattr(task, "execution_input", None))
            env_mode = workspace is not None and spec["workspace"]["kind"] == "interactive_env"
            if env_mode:
                result, cancelled, env_artifact, runtime_token = asyncio.run(
                    self._run_interactive(
                        adapter, resources, prompt, working, context, task, snapshot_id, spec, workspace
                    )
                )
                if runtime_token:
                    extra_secrets.append(runtime_token)
            else:
                try:
                    result = adapter.run_task(
                        resources,
                        prompt,
                        working,
                        ctx=context,
                    )
                except asyncio.CancelledError as exc:
                    cancelled = exc
                    result = getattr(exc, "target_result", None)
                    if result is None:
                        raise
            answer, trace, usage, error = result
            complete = cancelled is None and usage_is_complete(usage)
            kind = self._failure_kind(error, trace, workspace=None, usage_complete=complete)
            evidence = redact(
                dict(
                    snapshot_id=snapshot_id,
                    task_id=task.task_id,
                    content_id=task.content_id,
                    repetition=task.repetition,
                    task_prompt=prompt,
                    answer=answer,
                    trace=trace,
                    usage=asdict(usage),
                    external_usage_complete=complete,
                    error=error,
                    failure_kind=kind,
                    request_max_tokens=llm["max_tokens"],
                ),
                [llm["api_key"], llm["base_url"], *extra_secrets],
            )
            if cancelled is None and not error and not complete:
                if self._recovered_gateway_timeout(answer, trace, usage):
                    evidence["recovered_gateway_timeout"] = True
                elif self._recovered_gateway_rate_limit(trace, usage, interactive=env_mode):
                    evidence["recovered_gateway_rate_limit"] = True
            output_id = uuid.uuid4().hex
            artifact = archive.write_json_artifact(f"agent-outputs/{output_id}.json", evidence)
        missing_required_usage = self.requires_usage and not complete and not self.allows_incomplete_usage(evidence)
        from corsi.substrate.sandbox.audit import observed_model, role_totals, role_usage

        requests = [row for row in trace if row.get("type") == "model_usage"]
        roles = role_usage(requests)
        model = llm["model_name"]
        if any("model" in row for row in roles.values()):
            model = observed_model(requests, model)
        facts = dict(
            status="completed" if not error and not missing_required_usage else "failed",
            output=evidence,
            artifacts=[artifact],
            elapsed=time.monotonic() - started,
            token_usage=dict(
                provider=self.config["provider"],
                model=model,
                complete=complete,
                usage=role_totals(roles)
                if roles
                else dict(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens),
                granularity="aggregate",
                call_count=usage.llm_calls,
                **({"role_usage": roles} if roles else {}),
            ),
        )
        if env_artifact is not None:
            facts["artifacts"].append(env_artifact)
            facts["result_artifacts"] = {spec["result"]["artifact_name"]: env_artifact}
        if cancelled is not None:
            raise AdapterError(
                "Agent cancelled; external usage incomplete",
                fatal=True,
                cancelled=True,
                facts=facts,
            ) from cancelled
        if error or missing_required_usage:
            last_model_call = requests[-1] if requests else {}
            last_status = last_model_call.get("status_code")
            last_error_type = last_model_call.get("error_type")
            is_rate_limit = last_status == 429 or last_error_type == "RateLimitError"
            if is_rate_limit:
                facts["http_status"] = 429
                facts["rate_limited"] = True
            elif isinstance(last_status, int) and last_status in (408, 425, 500, 502, 503, 504):
                facts["http_status"] = last_status
            ordinary = self.allow_failure_scores and kind not in ("configuration", "evidence_incomplete")
            retryable = ordinary and (
                kind in ("transient", "model_request_timeout")
                or (
                    kind == "output_limit"
                    and llm["max_tokens"] < (self.config["max_retry_tokens"] or self.config["max_tokens"])
                )
            )
            err = AdapterError(
                error or "Agent external usage incomplete",
                fatal=not ordinary,
                retryable=retryable,
                wait=0,
                facts=facts,
            )
            if is_rate_limit:
                err.status_code = 429
                err.http_status = 429
                err.rate_limited = True
            elif isinstance(last_status, int) and last_status in (408, 425, 500, 502, 503, 504):
                err.status_code = last_status
                err.http_status = last_status
            raise err
        invalid_answer = "Agent answer or token counters are invalid"
        if not isinstance(answer, str):
            raise AdapterError(invalid_answer, fatal=True, facts=facts)
        token_counts = (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)
        if (
            any(type(value) is not int or value < 0 for value in token_counts)
            or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
        ):
            raise AdapterError(invalid_answer, fatal=True, facts=facts)
        if not env_mode:
            facts["answer"] = evidence["answer"]
        return facts

    def _failure_kind(self, error, trace, *, workspace, usage_complete):
        del usage_complete
        if error and error.startswith("EnvironmentInfrastructureError:"):
            return "configuration"
        if not error or workspace is None:
            return classify_failure(error, trace, model_request_timeout=self.config.get("model_request_timeout"))
        return classify_failure(error, trace, scoreable_workspace=True)


def classify_failure(
    error, trace, *, scoreable_workspace=False, workspace_round_interrupted=None, model_request_timeout=None
):
    if not error:
        return None
    if error.startswith("TaskContainerTimeout:"):
        return "execution"
    if any(
        row.get("type") == "trusted_model_gateway"
        and "Messages request violated gateway policy" in row.get("violations", ())
        for row in trace
    ):
        return "execution"
    if any(row.get("budget_exhausted") for row in trace):
        return "model_call_budget"
    for row in trace:
        if row.get("type") == "task_container" and row.get("failure_kind") in (
            "container_oom",
            "execution_timeout",
            "task_exit",
            "evidence_incomplete",
        ):
            return row["failure_kind"]
    calls = [row for row in trace if row.get("type") == "model_usage"]
    last = calls[-1] if calls else {}
    reason = last.get("finish_reason")
    if reason in ("length", "max_output_tokens"):
        return "output_limit"
    if reason == "content_filter" or last.get("error_code") in (
        "content_filter",
        "content_policy_violation",
    ):
        return "filtered"
    status = last.get("status_code")
    if status in (400, 401, 402, 403, 404, 422) or (
        scoreable_workspace and last.get("network_error_type") == "tls_certificate"
    ):
        return "configuration"
    gateway_stage, gateway_kind = last.get("error_stage"), last.get("error_kind")
    interrupted_request = (
        status is None
        and gateway_stage in ("request", "response_headers")
        and gateway_kind in ("timeout", "transport", "http_protocol")
    )
    interrupted_response = (
        status == 200
        and gateway_stage in ("response_body", "response_stream")
        and gateway_kind in ("timeout", "transport", "http_protocol")
    )
    invalid_stream = (
        status == 200 and gateway_stage == "response_stream" and gateway_kind in ("invalid_json", "invalid_response")
    )
    if status == 429 or (isinstance(status, int) and status >= 500):
        return "transient"
    interrupted = interrupted_request or interrupted_response or invalid_stream
    if scoreable_workspace:
        if interrupted or workspace_round_interrupted and workspace_round_interrupted(error, trace, last):
            return "transient"
    request_timeout = last.get("request_policy", {}).get("model_request_timeout", model_request_timeout)
    if gateway_kind == "timeout" and request_timeout is not None:
        return "model_request_timeout"
    if last.get("error_type") in (
        "APITimeoutError",
        "APIConnectionError",
        "RateLimitError",
        "InternalServerError",
        "TimeoutError",
        "CancelledError",
    ):
        return "transient"
    return "execution" if calls else "configuration"


# Preserve historical class imports and derived Harness adapters.
AgentTarget = LocalTarget
