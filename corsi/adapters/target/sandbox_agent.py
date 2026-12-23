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
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.sandbox.backends.protocol import IsolationLevel, SandboxBackend
from corsi.substrate.sandbox.backends.registry import create_backend
from corsi.substrate.sandbox.control.admission import AdmissionController, LocalDirectAdmission, create_admission
from corsi.substrate.sandbox.control.ledger import ExecutionLedger, LedgerStore
from corsi.substrate.sandbox.control.session import active_sandbox_session
from corsi.substrate.sandbox.egress.metering import LeaseProvider
from corsi.substrate.sandbox.egress.vault import EgressVaultServer
from corsi.substrate.sandbox.errors import SandboxError, SandboxUnavailableError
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
                admission=None,
                admission_options={},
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
        if options.get("admission") is not None:
            options["admission"] = text(options.get("admission"), "admission")
        raw_adm_opts = options.get("admission_options")
        if not isinstance(raw_adm_opts, Mapping):
            raise ValueError("admission_options must be a mapping")
        options["admission_options"] = dict(raw_adm_opts)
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
                    )
                )
        except SandboxUnavailableError as exc:
            raise AdapterError(f"Sandbox unavailable during Stage A: {exc}", retryable=True) from exc
        except (SandboxError, ValueError, RuntimeError) as exc:
            raise AdapterError(f"Stage A execution failed: {exc}", fatal=True) from exc

        secrets = tuple(s for s in (*secrets_from(), api_key or "") if s)
        exec_res = stage_a.exec_result
        stage_a_summary = {
            "exit_code": exec_res.exit_code,
            "timed_out": stage_a.timed_out,
            "duration_ms": exec_res.duration_ms,
            "handoff_mode": stage_a.handoff_mode,
            "cleanup_confirmed": stage_a.cleanup_confirmed,
            "stdout": redact_text(exec_res.stdout or "", secrets)[:4000],
            "stderr": redact_text(exec_res.stderr or "", secrets)[:4000],
        }
        if stage_a.backend_type:
            stage_a_summary["backend_type"] = stage_a.backend_type
        if stage_a.node_id:
            stage_a_summary["node_id"] = stage_a.node_id
        failure_facts: dict[str, Any] = {"stage_a": stage_a_summary}
        if stage_a.token_usage is not None:
            failure_facts["token_usage"] = stage_a.token_usage
        if stage_a.timed_out:
            failure_facts["failure_kind"] = "timeout"
            raise AdapterError("Stage A sandbox execution timed out", retryable=True, facts=failure_facts)
        if stage_a.oom_killed:
            failure_facts["failure_kind"] = "sandbox_oom"
            raise AdapterError("Stage A sandbox execution killed by OOM", retryable=False, facts=failure_facts)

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
