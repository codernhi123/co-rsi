# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic container-image Target adapter executing Stage A inside SandboxBackend."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from corsi.contracts.benchmark import AdapterError, execution_spec, validate_execution_input
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.sandbox.backends.protocol import IsolationLevel, SandboxBackend
from corsi.substrate.sandbox.backends.registry import create_backend
from corsi.substrate.sandbox.control.admission import AdmissionController, LocalDirectAdmission, create_admission
from corsi.substrate.sandbox.control.ledger import ExecutionLedger, LedgerStore
from corsi.substrate.sandbox.control.session import active_sandbox_session
from corsi.substrate.sandbox.egress.metering import LeaseProvider
from corsi.substrate.sandbox.egress.vault import EgressVaultServer
from corsi.substrate.sandbox.errors import SandboxError, SandboxHandoffError, SandboxUnavailableError
from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map, relative_path
from corsi.substrate.sandbox.target_runner import SandboxStageAOptions, run_sandbox_stage_a
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.substrate.storage.workspace_manager import read_regular_file
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_ISOLATION_LEVELS = ("os_light", "runc", "runsc", "microvm")
_HANDOFF_MODES = ("auto", "snapshot", "bundle")
_NETWORK_MODES = ("no-network", "egress-gateway")
_WIRE_APIS = ("chat", "responses", "messages")
_TRANSPORTS = ("command", "acp")


def _build_stage_a_summary(
    exec_res: Any,
    *,
    handoff_mode: str,
    cleanup_confirmed: bool,
    timed_out: bool,
    backend_type: str,
    node_id: str | None,
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    summary = {
        "exit_code": exec_res.exit_code,
        "timed_out": timed_out,
        "duration_ms": exec_res.duration_ms,
        "handoff_mode": handoff_mode,
        "cleanup_confirmed": cleanup_confirmed,
        "stdout": redact_text(exec_res.stdout or "", secrets)[:4000],
        "stderr": redact_text(exec_res.stderr or "", secrets)[:4000],
    }
    if backend_type:
        summary["backend_type"] = backend_type
    if node_id:
        summary["node_id"] = node_id
    return summary


def _validate_string_list(value: Any, name: str, *, allow_empty: bool) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list of strings")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
            raise ValueError(f"{name} entries must be non-empty NUL-free strings")
        items.append(entry)
    if not allow_empty and not items:
        raise ValueError(f"{name} must not be empty")
    return items


def _validate_optional_url(value: Any, name: str) -> str | None:
    if value is None:
        return None
    raw = text(value, name).rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{name} must be a valid http(s) URL, got {value!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not embed credentials")
    return raw


def _validate_optional_env_name(value: Any, name: str) -> str | None:
    if value is None:
        return None
    cleaned = text(value, name)
    if "=" in cleaned or "\x00" in cleaned:
        raise ValueError(f"{name} must be an environment variable name, got {value!r}")
    return cleaned


def _validate_posix_working_dir(value: Any, name: str) -> str | None:
    if value is None:
        return None
    raw = text(value, name)
    posix = PurePosixPath(raw)
    if not posix.is_absolute() or ".." in posix.parts or "\x00" in raw:
        raise ValueError(f"{name} must be a canonical absolute POSIX path, got {value!r}")
    return posix.as_posix()


def _validate_optional_host_dir(value: Any, name: str) -> str | None:
    if value is None:
        return None
    raw = text(value, name)
    if "\x00" in raw:
        raise ValueError(f"{name} must be a NUL-free path, got {value!r}")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{name} must be an absolute directory path, got {value!r}")
    resolved = path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"{name} must be an existing directory, got {value!r}")
    return str(resolved)


class SandboxAgentTarget:
    """Operator-owned Target executing agent_argv inside declared sandbox_image workspaces."""

    metering = "external"
    retry_safe = True
    execution_timeout = 600

    @classmethod
    def validate_execution_spec(cls, config: Mapping[str, Any], spec: Mapping[str, Any]) -> None:
        """Accept sandbox_image workspaces paired with sandbox_artifacts results."""
        del config
        workspace = spec.get("workspace")
        result = spec.get("result")
        if workspace != {"kind": "sandbox_image"} or result != {"kind": "sandbox_artifacts"}:
            raise ValueError("SandboxAgentTarget requires sandbox_image workspace and sandbox_artifacts result")

    @classmethod
    def normalize_config(cls, config: dict[str, Any], *, base_dir: Path) -> dict[str, Any]:
        """Validate operator-owned SandboxAgentTarget settings without reading secrets."""
        del base_dir
        options = fields(
            config,
            dict(
                timeout=600,
                sandbox_backend="docker",
                sandbox_options={},
                isolation_level=None,
                handoff_mode="auto",
                candidate_network_mode="no-network",
                working_dir_override=None,
                collect_paths=["."],
                allowed_domains=[],
                vault_bind_host=None,
                vault_advertised_endpoint=None,
                base_url_env=None,
                api_key_env=None,
                model_env=None,
                provider="openai-compatible",
                wire_api="chat",
                max_calls=11,
                allow_loopback_upstream=False,
                required_files=[],
                required_files_only=False,
                admission=None,
                admission_options={},
                transport="command",
                acp_backend=None,
                candidate_binary=None,
                tool_mount=None,
            ),
            required=("agent_argv",),
        )
        options["agent_argv"] = _validate_string_list(options.get("agent_argv"), "agent_argv", allow_empty=False)
        number(options.get("timeout"), "timeout", 0.001)
        options["sandbox_backend"] = text(options.get("sandbox_backend"), "sandbox_backend")
        raw_sb_opts = options.get("sandbox_options")
        if not isinstance(raw_sb_opts, Mapping):
            raise ValueError("sandbox_options must be a mapping")
        options["sandbox_options"] = dict(raw_sb_opts)

        isolation = options.get("isolation_level")
        if isolation is not None and isolation not in _ISOLATION_LEVELS:
            raise ValueError(f"isolation_level must be one of {_ISOLATION_LEVELS}")
        if options.get("handoff_mode") not in _HANDOFF_MODES:
            raise ValueError(f"handoff_mode must be one of {_HANDOFF_MODES}")
        if options.get("candidate_network_mode") not in _NETWORK_MODES:
            raise ValueError(f"candidate_network_mode must be one of {_NETWORK_MODES}")

        options["working_dir_override"] = _validate_posix_working_dir(
            options.get("working_dir_override"),
            "working_dir_override",
        )
        options["collect_paths"] = _validate_string_list(
            options.get("collect_paths"),
            "collect_paths",
            allow_empty=True,
        )
        options["allowed_domains"] = _validate_string_list(
            options.get("allowed_domains"),
            "allowed_domains",
            allow_empty=True,
        )
        if options.get("vault_bind_host") is not None:
            options["vault_bind_host"] = text(options.get("vault_bind_host"), "vault_bind_host")
        options["vault_advertised_endpoint"] = _validate_optional_url(
            options.get("vault_advertised_endpoint"),
            "vault_advertised_endpoint",
        )
        options["base_url_env"] = _validate_optional_env_name(options.get("base_url_env"), "base_url_env")
        options["api_key_env"] = _validate_optional_env_name(options.get("api_key_env"), "api_key_env")
        options["model_env"] = _validate_optional_env_name(options.get("model_env"), "model_env")
        options["provider"] = text(options.get("provider"), "provider")
        if options.get("wire_api") not in _WIRE_APIS:
            raise ValueError(f"wire_api must be one of {_WIRE_APIS}")
        integer(options.get("max_calls"), "max_calls", 0)
        if not isinstance(options.get("allow_loopback_upstream", False), bool):
            raise ValueError("allow_loopback_upstream must be a boolean")
        raw_required = _validate_string_list(options.get("required_files"), "required_files", allow_empty=True)
        options["required_files"] = [relative_path(item) for item in raw_required]
        if not isinstance(options["required_files_only"], bool):
            raise ValueError("required_files_only must be a boolean")
        if options.get("admission") is not None:
            options["admission"] = text(options.get("admission"), "admission")
        raw_adm_opts = options.get("admission_options")
        if not isinstance(raw_adm_opts, Mapping):
            raise ValueError("admission_options must be a mapping")
        options["admission_options"] = dict(raw_adm_opts)
        if options.get("transport") not in _TRANSPORTS:
            raise ValueError(f"transport must be one of {_TRANSPORTS}")
        if options.get("acp_backend") is not None:
            options["acp_backend"] = text(options.get("acp_backend"), "acp_backend")
        if options.get("candidate_binary") is not None:
            options["candidate_binary"] = text(options.get("candidate_binary"), "candidate_binary")
        options["tool_mount"] = _validate_optional_host_dir(options.get("tool_mount"), "tool_mount")
        if options["tool_mount"] is not None and options["sandbox_backend"] != "docker":
            raise ValueError("tool_mount is only supported with sandbox_backend='docker'")
        return options

    @classmethod
    def from_runtime(cls, config: dict[str, Any], runtime: Mapping[str, Any]) -> SandboxAgentTarget:
        """Construct SandboxAgentTarget bound to a prepared run directory and validated execution_spec."""
        normalized = cls.normalize_config(config, base_dir=Path.cwd())
        conditions = runtime.get("conditions")
        if isinstance(conditions, Mapping):
            spec = execution_spec(dict(conditions))
            cls.validate_execution_spec(normalized, spec)
        return cls(
            runtime["directory"],
            runtime["run_id"],
            normalized,
            conditions=dict(conditions) if isinstance(conditions, Mapping) else {},
            public_artifacts=list(runtime.get("public_artifacts") or ()),
        )

    def __init__(
        self,
        directory: str | Path,
        run_id: str,
        config: dict[str, Any],
        *,
        conditions: dict[str, Any] | None = None,
        public_artifacts: list[dict[str, str]] | None = None,
    ) -> None:
        self.directory = Path(directory)
        self.run_id = str(run_id)
        self.config = dict(config)
        self.conditions = dict(conditions or {})
        self.public_artifacts = list(public_artifacts or ())
        self.execution_timeout = float(self.config.get("timeout", 600))

    @property
    def usage_provider(self) -> str:
        return str(self.config.get("provider") or "openai-compatible")

    @property
    def usage_model(self) -> str:
        model_env = self.config.get("model_env")
        return os.environ.get(str(model_env), "") if model_env else ""

    def _load_candidate_files(self, snapshot_id: str) -> dict[str, bytes]:
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "sandbox-candidate"), create=False)
        try:
            snapshot = store.load(snapshot_id)
        except Exception as exc:
            raise AdapterError(f"Invalid candidate snapshot {snapshot_id!r}: {exc}", fatal=True) from exc

        for required in self.config.get("required_files") or ():
            if required not in snapshot.files:
                raise AdapterError(f"Candidate snapshot lacks required file: {required}", fatal=True)
        if self.config.get("required_files_only"):
            return {rel: snapshot.files[rel].content for rel in self.config["required_files"]}
        return {rel: stored.content for rel, stored in snapshot.files.items()}

    def _load_public_bundle(self, workspace: Mapping[str, Any]) -> dict[str, bytes]:
        bundle_ref = workspace.get("public_bundle")
        if bundle_ref is None:
            return {}
        if not isinstance(bundle_ref, Mapping):
            raise AdapterError("Invalid sandbox public_bundle reference", fatal=True)
        if self.public_artifacts and dict(bundle_ref) not in self.public_artifacts:
            raise AdapterError("Undeclared sandbox public_bundle artifact reference", fatal=True)
        try:
            file_state = read_regular_file(self.directory, str(bundle_ref["path"]), error_cls=ValueError)
            if hashlib.sha256(file_state.content).hexdigest() != bundle_ref["sha256"]:
                raise ValueError("Sandbox public_bundle digest mismatch")
            return extract_tar_to_bytes_map(file_state.content)
        except (OSError, ValueError) as exc:
            raise AdapterError(f"Failed loading sandbox public_bundle: {exc}", fatal=True) from exc

    def _resolve_upstream_env(self) -> tuple[str | None, str | None, str | None]:
        base_env = self.config.get("base_url_env")
        key_env = self.config.get("api_key_env")
        model_env = self.config.get("model_env")
        base_url = os.environ.get(str(base_env)) if base_env else None
        api_key = os.environ.get(str(key_env)) if key_env else None
        model = os.environ.get(str(model_env)) if model_env else None
        if key_env and not api_key:
            raise AdapterError(f"Missing required host credential env {key_env!r}", fatal=True)
        if base_env and not base_url:
            raise AdapterError(f"Missing required host base URL env {base_env!r}", fatal=True)
        return base_url, api_key, model

    def _start_local_vault(
        self,
        stack: ExitStack,
        backend: SandboxBackend,
        *,
        may_route_remotely: bool,
    ) -> EgressVaultServer:
        reachability = backend.capabilities().effective_vault_reachability
        default_bind = (
            "0.0.0.0"
            if may_route_remotely or reachability in ("container_bridge", "external")
            else "127.0.0.1"
        )
        bind_host = str(self.config.get("vault_bind_host") or default_bind)
        adv = self.config.get("vault_advertised_endpoint")
        vault = EgressVaultServer(host=bind_host, advertised_endpoint=str(adv) if adv else None)
        vault.start()
        stack.callback(vault.stop)
        return vault

    def _acquire_runtime(
        self,
        stack: ExitStack,
        isolation_level: IsolationLevel,
    ) -> tuple[SandboxBackend, LedgerStore, LeaseProvider | None, AdmissionController | None]:
        backend_name = str(self.config.get("sandbox_backend") or "docker")
        backend_opts = dict(self.config.get("sandbox_options") or {})
        tool_mount = self.config.get("tool_mount")
        if tool_mount is not None and backend_name == "docker" and "tool_mount" not in backend_opts:
            backend_opts["tool_mount"] = tool_mount
        admission_name = self.config.get("admission")
        admission_opts = dict(self.config.get("admission_options") or {})
        needs_vault = self.config.get("candidate_network_mode") == "egress-gateway"
        session = active_sandbox_session()
        if session is not None and not backend_opts and session.backend_name == backend_name:
            resolved_admission = (
                create_admission(str(admission_name), **admission_opts) if admission_name else session.admission
            )
            may_route_remotely = bool(admission_name) or (
                resolved_admission is not None and not isinstance(resolved_admission, LocalDirectAdmission)
            )
            vault: LeaseProvider | None = session.vault
            if needs_vault and vault is None:
                vault = self._start_local_vault(stack, session.backend, may_route_remotely=may_route_remotely)
            return session.backend, session.ledger, vault, resolved_admission
        if backend_name == "docker" and "default_level" not in backend_opts and isolation_level in ("runc", "runsc"):
            backend_opts["default_level"] = isolation_level
        backend = create_backend(backend_name, **backend_opts)
        ledger = ExecutionLedger(self.directory / "sandbox_ledger.sqlite3")
        stack.callback(ledger.close)
        resolved_admission = create_admission(str(admission_name), **admission_opts) if admission_name else None
        may_route_remotely = bool(admission_name) or (
            resolved_admission is not None and not isinstance(resolved_admission, LocalDirectAdmission)
        )
        vault = (
            self._start_local_vault(stack, backend, may_route_remotely=may_route_remotely)
            if needs_vault
            else None
        )
        return backend, ledger, vault, resolved_admission

    def _make_acp_executor(
        self,
        task: Any,
        execution_id: str,
        base_url: str | None,
        api_key: str | None,
        model: str | None,
    ):
        import sys

        from corsi.adapters.shared.mcp_services import BenchmarkMCPAdapter
        from corsi.contracts.acp import McpServerSpec, SpawnSpec
        from corsi.contracts.environment import EnvironmentHandle
        from corsi.harness.transport import ACPTransport, build_acp_spawn_spec
        from corsi.substrate.acp import AllowAllPermissionHandler
        from corsi.substrate.sandbox.backends.protocol import ExecResult
        from corsi.substrate.sandbox.payload import pack_relative_tar

        backend_name = str(self.config.get("acp_backend") or "acp")
        raw_bin = self.config.get("candidate_binary")
        model_env: dict[str, str] = {}
        is_egress = self.config.get("candidate_network_mode", "no-network") == "egress-gateway"
        # In egress-gateway mode, never inject host upstream URL/API key into the
        # container; DockerSandboxBackend.create() already sets vault lease env.
        if not is_egress:
            if base_url:
                model_env["OPENAI_BASE_URL"] = base_url
            if api_key:
                model_env["OPENAI_API_KEY"] = api_key
        if model:
            model_env["OPENAI_MODEL"] = model
        home_dir = self.directory / "acp-homes" / execution_id
        candidate_bin_path = Path(raw_bin) if raw_bin else None
        is_docker_backend = str(self.config.get("sandbox_backend") or "").startswith("docker")
        spawn_spec = build_acp_spawn_spec(
            backend_name,
            home_dir=home_dir,
            model_env=model_env or None,
            candidate_binary=None if is_docker_backend else candidate_bin_path,
            adapter_command=tuple(self.config["agent_argv"]),
        )
        if is_docker_backend and candidate_bin_path is not None:
            spawn_spec = SpawnSpec(
                command=spawn_spec.command,
                env={**spawn_spec.env, "CORSI_CANDIDATE_BINARY": str(candidate_bin_path)},
                cwd=spawn_spec.cwd,
            )
        mcp_specs: list[McpServerSpec] = []
        env_handle = getattr(task, "environment_handle", None)
        if isinstance(env_handle, EnvironmentHandle):
            bench_mcp = BenchmarkMCPAdapter(env_handle)
            mcp_specs.append(
                McpServerSpec(
                    name=bench_mcp.server_name,
                    transport="sandbox_pipe",
                    command=("python3",) if is_docker_backend else (sys.executable,),
                    host_handler=bench_mcp.handle_jsonrpc,
                )
            )
        transport = ACPTransport(session_mode="stateless")

        async def _execute(backend: SandboxBackend, handle_id: str, options: SandboxStageAOptions) -> ExecResult:
            from corsi.contracts.acp import TransportInterruptedError

            started_exec = time.monotonic()
            effective_spec = spawn_spec
            relay_cwd = Path(options.working_dir)
            if backend.capabilities().backend_type.startswith("docker"):
                # Place HOME and FIFO relay under /tmp so collect_paths=["."] never captures them.
                home_slug = f"corsi-home-{uuid.uuid4().hex[:10]}"
                container_home = f"/tmp/{home_slug}"
                relay_cwd = Path(f"/tmp/corsi-relay-{uuid.uuid4().hex[:10]}")
                staged_files: dict[str, bytes] = {}
                for file_path in sorted(home_dir.rglob("*")):
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    rel = file_path.relative_to(home_dir).as_posix()
                    staged_files[f"{home_slug}/{rel}"] = file_path.read_bytes()
                if staged_files:
                    await backend.copy_in(handle_id, pack_relative_tar(staged_files), "/tmp")
                egress_stripped = {
                    "OPENAI_API_KEY",
                    "OPENAI_BASE_URL",
                    "ANTHROPIC_API_KEY",
                    "ANTHROPIC_AUTH_TOKEN",
                    "ANTHROPIC_BASE_URL",
                }
                rewritten_env: dict[str, str] = {}
                for k, v in spawn_spec.env.items():
                    if is_egress and k in egress_stripped:
                        continue
                    rewritten_env[k] = v
                rewritten_env["HOME"] = container_home
                if "CLAUDE_CONFIG_DIR" in rewritten_env:
                    rewritten_env["CLAUDE_CONFIG_DIR"] = f"{container_home}/.claude"
                effective_spec = SpawnSpec(
                    command=spawn_spec.command,
                    env=rewritten_env,
                    cwd=Path(options.working_dir),
                )
            session = await transport.open_session(
                effective_spec,
                cwd=relay_cwd,
                sandbox=(backend, handle_id),
                mcp_servers=mcp_specs,
                permission_handler=AllowAllPermissionHandler(),
            )
            try:
                turn = await session.prompt(options.instruction, timeout_sec=options.timeout_sec)
            except TransportInterruptedError as exc:
                duration_ms = int((time.monotonic() - started_exec) * 1000)
                return ExecResult(
                    command_id=f"{options.execution_id}:stage_a_acp",
                    exit_code=124 if exc.timed_out else 1,
                    stdout="",
                    stderr=str(exc),
                    duration_ms=duration_ms,
                    peak_memory_bytes=None,
                    timed_out=exc.timed_out,
                )
            finally:
                await session.close()
            duration_ms = int((time.monotonic() - started_exec) * 1000)
            timed_out = turn.stop_reason == "cancelled"
            exit_code = 0 if turn.stop_reason in ("end_turn", "max_turns") else (124 if timed_out else 1)
            return ExecResult(
                command_id=f"{options.execution_id}:stage_a_acp",
                exit_code=exit_code,
                stdout=turn.output_text,
                stderr="",
                duration_ms=duration_ms,
                peak_memory_bytes=None,
                timed_out=timed_out,
            )

        return _execute

    @staticmethod
    def _publish_target_artifact(archive: Archive, filename: str, content: bytes) -> dict[str, str]:
        ref = archive.write_artifact(filename, content)
        return dict(ref, path=f"target-outputs/{ref['path']}")

    def execute(self, snapshot_id: str, task: Any, *, timeout: float) -> dict[str, Any]:
        """Run Stage A inside task's declared sandbox_image and publish sandbox_artifacts."""
        number(timeout, "timeout", 0.001)
        started = time.monotonic()

        default_conditions = {
            "workspace": {"kind": "sandbox_image"},
            "result": {"kind": "sandbox_artifacts"},
        }
        spec = execution_spec(self.conditions or default_conditions)
        self.validate_execution_spec(self.config, spec)
        try:
            workspace = validate_execution_input(spec, getattr(task, "execution_input", None))
        except ValueError as exc:
            raise AdapterError(f"Invalid sandbox_image task execution_input: {exc}", fatal=True) from exc
        if workspace is None:
            raise AdapterError("Missing sandbox_image workspace execution_input", fatal=True)

        agent_files = self._load_candidate_files(snapshot_id)
        public_files = self._load_public_bundle(workspace)
        instruction = str((getattr(task, "public_input", None) or {}).get("prompt") or "")

        resources = workspace["resources"]
        isolation_override = self.config.get("isolation_level")
        isolation_level: IsolationLevel = (
            isolation_override if isolation_override is not None else resources["isolation_level"]
        )
        working_dir = str(self.config.get("working_dir_override") or workspace["working_dir"])
        candidate_timeout = min(float(timeout), float(self.execution_timeout))
        execution_id = os.environ.get("CORSI_EXECUTION_ID") or f"sandbox-{uuid.uuid4().hex[:12]}"
        base_url, api_key, model = self._resolve_upstream_env()

        stage_a_options = SandboxStageAOptions(
            run_id=self.run_id,
            execution_id=execution_id,
            snapshot_id=snapshot_id,
            task_id=task.task_id,
            agent_argv=tuple(self.config["agent_argv"]),
            image=str(workspace["image"]),
            working_dir=working_dir,
            isolation_level=isolation_level,
            cpu_quota_cores=int(resources["cpu_cores"]),
            memory_limit_bytes=int(resources["memory_mb"]) * 1024 * 1024,
            timeout_sec=candidate_timeout,
            handoff_mode=self.config.get("handoff_mode", "auto"),
            candidate_network_mode=self.config.get("candidate_network_mode", "no-network"),
            collect_paths=tuple(self.config.get("collect_paths") or (".",)),
            public_files=public_files,
            agent_files=agent_files,
            instruction=instruction,
            allowed_domains=tuple(self.config.get("allowed_domains") or ()),
            max_calls=int(self.config.get("max_calls", 11)),
            allow_loopback_upstream=bool(self.config.get("allow_loopback_upstream", False)),
            wire_api=self.config.get("wire_api", "chat"),
            upstream_base_url=base_url,
            upstream_api_key=api_key,
            upstream_model=model,
            provider=self.usage_provider,
        )

        executor = None
        if self.config.get("transport") == "acp":
            executor = self._make_acp_executor(task, execution_id, base_url, api_key, model)

        secrets = tuple(s for s in (*secrets_from(), api_key or "") if s)
        try:
            with ExitStack() as stack:
                backend, ledger, vault, admission = self._acquire_runtime(stack, isolation_level)
                stage_a = asyncio.run(
                    run_sandbox_stage_a(
                        backend,
                        stage_a_options,
                        vault=vault,
                        ledger=ledger,
                        admission=admission,
                        executor=executor,
                    )
                )
                if stage_a.exec_result.exit_code and stage_a.manifest.snapshot_ref:
                    # No grader takes ownership when the agent itself failed.
                    try:
                        asyncio.run(backend.delete_snapshot(stage_a.manifest.snapshot_ref))
                    except Exception as exc:
                        raise ExecutionUncertain("Stage A snapshot cleanup failed") from exc
        except ExecutionUncertain:
            raise
        except SandboxHandoffError as exc:
            handoff_facts: dict[str, Any] = {"failure_kind": "handoff_failed"}
            if exc.exec_result is not None:
                handoff_facts["stage_a"] = _build_stage_a_summary(
                    exc.exec_result,
                    handoff_mode=exc.handoff_mode,
                    cleanup_confirmed=exc.cleanup_confirmed,
                    timed_out=False,
                    backend_type=exc.backend_type,
                    node_id=exc.node_id,
                    secrets=secrets,
                )
            if exc.token_usage is not None:
                handoff_facts["token_usage"] = exc.token_usage
            raise AdapterError(
                str(exc),
                retryable=exc.retryable,
                fatal=not exc.retryable,
                facts=handoff_facts,
            ) from exc
        except SandboxUnavailableError as exc:
            raise AdapterError(f"Sandbox unavailable during Stage A: {exc}", retryable=True) from exc
        except (SandboxError, ValueError, RuntimeError, OSError) as exc:
            raise AdapterError(f"Stage A execution failed: {exc}", fatal=True) from exc

        exec_res = stage_a.exec_result
        stage_a_summary = _build_stage_a_summary(
            exec_res,
            handoff_mode=stage_a.handoff_mode,
            cleanup_confirmed=stage_a.cleanup_confirmed,
            timed_out=stage_a.timed_out,
            backend_type=stage_a.backend_type,
            node_id=stage_a.node_id,
            secrets=secrets,
        )
        failure_facts: dict[str, Any] = {"stage_a": stage_a_summary}
        if stage_a.token_usage is not None:
            failure_facts["token_usage"] = stage_a.token_usage
        if stage_a.timed_out:
            failure_facts["failure_kind"] = "timeout"
            raise AdapterError("Stage A sandbox execution timed out", retryable=True, facts=failure_facts)
        if stage_a.oom_killed:
            failure_facts["failure_kind"] = "sandbox_oom"
            raise AdapterError("Stage A sandbox execution killed by OOM", retryable=False, facts=failure_facts)

        if exec_res.exit_code != 0:
            failure_facts["failure_kind"] = "sandbox_exit"
            raise AdapterError(
                f"Stage A sandbox agent exited with code {exec_res.exit_code}",
                retryable=False,
                facts=failure_facts,
            )

        output_id = uuid.uuid4().hex
        target_archive = Archive(self.directory / "target-outputs", self.run_id)
        manifest_ref = self._publish_target_artifact(
            target_archive,
            f"{output_id}-manifest.json",
            stage_a.manifest.to_json().encode("utf-8"),
        )
        artifacts = [manifest_ref]
        result_artifacts: dict[str, dict[str, str]] = {"sandbox_manifest": manifest_ref}
        if stage_a.handoff_mode == "bundle":
            if stage_a.bundle_tar is None:
                raise AdapterError(
                    "Bundle handoff mode produced no sandbox_bundle archive",
                    fatal=True,
                    facts=failure_facts,
                )
            bundle_ref = self._publish_target_artifact(
                target_archive,
                f"{output_id}-bundle.tar",
                stage_a.bundle_tar,
            )
            artifacts.append(bundle_ref)
            result_artifacts["sandbox_bundle"] = bundle_ref

        result: dict[str, Any] = {
            "status": "completed",
            "output": {
                "snapshot_id": snapshot_id,
                "task_id": task.task_id,
                "content_id": task.content_id,
                "repetition": task.repetition,
                "handoff_mode": stage_a.handoff_mode,
                "stage_a": stage_a_summary,
            },
            "elapsed": time.monotonic() - started,
            "artifacts": artifacts,
            "result_artifacts": result_artifacts,
        }
        if stage_a.token_usage is not None:
            result["token_usage"] = stage_a.token_usage
        return result
