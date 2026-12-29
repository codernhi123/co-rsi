# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Multi-backend Harbor runner supporting offline snapshot resume and two-stage verification."""

from __future__ import annotations

import hashlib
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from corsi.adapters.benchmark.harbor.loader import HarborTaskLoader, HarborTaskPackage
from corsi.adapters.benchmark.harbor.scoring import (
    HarborRewardError,
    parse_harbor_reward_bytes,
    summarize_harbor_feedback,
)
from corsi.kernel.evaluation.bundles import (
    ArtifactEntry,
    ArtifactManifest,
    VerifierBundle,
    enforce_stage_b_spec,
)
from corsi.kernel.evaluation.outcomes import EvaluationOutcome, NoVerdictCategory, VerdictState
from corsi.substrate.sandbox.backends.protocol import (
    ExecResult,
    ExecutionRole,
    IsolationLevel,
    MountSpec,
    NetworkMode,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
)
from corsi.substrate.sandbox.control.ledger import LedgerStore
from corsi.substrate.sandbox.egress.guard import SecretBinding
from corsi.substrate.sandbox.egress.metering import LeaseProvider, MeteringReceipt
from corsi.substrate.sandbox.errors import SandboxError, SandboxHandoffError
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map,
    pack_relative_tar,
    relative_path,
    sanitize_copy_out_tar,
)
from corsi.substrate.sandbox.target_runner import SandboxStageAOptions, run_sandbox_stage_a

HarborVerificationMode = Literal["auto", "snapshot", "two_stage"]
HarborVerificationStrategy = Literal["snapshot_offline", "two_stage_separated"]


@dataclass(frozen=True)
class HarborRunOptions:
    """Normalized execution options for HarborTaskRunner.evaluate."""

    run_id: str
    execution_id: str
    snapshot_id: str
    artifacts_dir: Path
    agent_argv: Sequence[str]
    agent_files: Mapping[str, bytes] = field(default_factory=dict)
    mounts: Sequence[MountSpec] = ()
    collect_paths: Sequence[str] = (".",)
    candidate_network_mode: NetworkMode = "no-network"
    isolation_level: IsolationLevel = "runc"
    image_override: str | None = None
    cpu_quota_cores: int = 1
    memory_limit_bytes: int = 512 * 1024 * 1024
    candidate_timeout_sec: float = 120.0
    verifier_timeout_sec: float = 120.0
    candidate_dest_dir: str = "/workspace"
    verifier_dest_dir: str = "/workspace"
    verification_mode: HarborVerificationMode = "auto"
    reward_key: str | None = None
    task_split: str = "test"
    allowed_domains: Sequence[str] = ()
    secret_bindings: Sequence[SecretBinding] = ()
    max_calls: int = 11
    allow_loopback_upstream: bool = False
    wire_api: Literal["chat", "responses", "messages"] = "chat"
    upstream_base_url: str | None = None
    upstream_api_key: str | None = None
    upstream_model: str | None = None
    egress_endpoint: str | None = None
    egress_token: str | None = None
    candidate_role: ExecutionRole = "candidate"


@dataclass(frozen=True)
class HarborExecutionReport:
    """Full execution outcome, manifest, metering receipt, and train-only feedback."""

    outcome: EvaluationOutcome
    manifest: ArtifactManifest
    verification_strategy: HarborVerificationStrategy
    metering_receipt: MeteringReceipt | None = None
    rewards: dict[str, float] = field(default_factory=dict)
    public_feedback: dict[str, object] | None = None


def select_verification_strategy(
    backend: SandboxBackend,
    mode: HarborVerificationMode = "auto",
) -> HarborVerificationStrategy:
    """Select the strongest supported verification strategy without silent downgrade."""
    caps = backend.capabilities()
    can_snapshot = isinstance(backend, SnapshotCapable) and caps.supports_snapshot_resume

    if mode == "snapshot":
        if not can_snapshot:
            raise SandboxUnavailableError(
                f"Backend {caps.backend_type!r} does not support snapshot offline verification"
            )
        return "snapshot_offline"
    if mode == "two_stage":
        return "two_stage_separated"
    if mode != "auto":
        raise ValueError(f"Unsupported Harbor verification_mode: {mode!r}")

    if can_snapshot:
        return "snapshot_offline"
    return "two_stage_separated"


def _no_verdict(
    *,
    task_id: str,
    execution_id: str,
    category: NoVerdictCategory,
    detail: str,
    agent_execution: str = "executed",
) -> EvaluationOutcome:
    return EvaluationOutcome(
        task_id=task_id,
        execution_id=execution_id,
        verdict_state=VerdictState.NO_VERDICT,
        has_verdict=False,
        score=None,
        failure_category=category,
        source_execution_id=execution_id,
        agent_execution=agent_execution,
        detail=detail,
    )


def _empty_manifest(pkg: HarborTaskPackage, options: HarborRunOptions) -> ArtifactManifest:
    return ArtifactManifest(
        schema_version="1.0",
        run_id=options.run_id,
        execution_id=options.execution_id,
        snapshot_id=options.snapshot_id,
        collected=(),
        task_id=pkg.task_id,
    )


def _is_oom(result: ExecResult, spec: SandboxSpec) -> bool:
    if result.exit_code != 137 or result.peak_memory_bytes is None or spec.memory_limit_bytes is None:
        return False
    return result.peak_memory_bytes >= spec.memory_limit_bytes


def _write_manifest_and_extract(
    artifacts_dir: Path,
    raw_tar: bytes,
    *,
    options: HarborRunOptions,
    task_id: str,
) -> tuple[ArtifactManifest, dict[str, bytes]]:
    clean_tar, clean_meta = sanitize_copy_out_tar(raw_tar, collect_rejected=True)
    extracted = extract_tar_to_bytes_map(clean_tar)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = artifacts_dir.resolve()
    entries: list[ArtifactEntry] = []
    for rel_path in sorted(extracted):
        data = extracted[rel_path]
        dest = (resolved_root / rel_path).resolve()
        if not dest.is_relative_to(resolved_root):
            raise ValueError(f"Collected artifact escaped artifacts_dir: {rel_path!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        entries.append(
            ArtifactEntry(
                path=rel_path,
                sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
            )
        )
    manifest = ArtifactManifest(
        schema_version="1.0",
        run_id=options.run_id,
        execution_id=options.execution_id,
        snapshot_id=options.snapshot_id,
        collected=tuple(entries),
        rejected_unsafe=tuple(clean_meta.get("rejected", ())),
        task_id=task_id,
    )
    manifest.save(artifacts_dir / "manifest.json")
    return manifest, extracted


def _candidate_reward_paths(reward_path: str) -> list[str]:
    norm_reward = relative_path(reward_path.lstrip("/"))
    candidates = [reward_path]
    if not reward_path.startswith("/"):
        candidates.append(f"/{norm_reward}")
    if norm_reward.endswith("reward.txt"):
        sibling_rel = f"{norm_reward.removesuffix('reward.txt')}reward.json"
        candidates.append(sibling_rel)
        if not reward_path.startswith("/"):
            candidates.append(f"/{sibling_rel}")
    return candidates


async def _read_reward_from_handle(
    backend: SandboxBackend,
    handle_id: str,
    verifier_bundle: VerifierBundle,
    *,
    reward_key: str | None,
) -> tuple[float, dict[str, float]]:
    last_error: Exception | None = None
    for candidate in _candidate_reward_paths(verifier_bundle.reward_path):
        norm_cand = relative_path(candidate.lstrip("/"))
        try:
            raw_tar, _ = await backend.copy_out(handle_id, [candidate])
            clean_tar, _ = sanitize_copy_out_tar(raw_tar, collect_rejected=False)
            files = extract_tar_to_bytes_map(clean_tar)
            raw_bytes = files.get(norm_cand)
        except (SandboxError, ValueError, tarfile.TarError) as exc:
            last_error = exc
            continue
        if raw_bytes is not None:
            return parse_harbor_reward_bytes(raw_bytes, reward_key=reward_key, filename=candidate)
    detail = f"failed reading {verifier_bundle.reward_path}"
    if last_error is not None:
        detail = f"{detail}: {last_error}"
    raise HarborRewardError("missing_reward", detail) from last_error


async def _stage_verifier_files(
    backend: SandboxBackend,
    handle_id: str,
    verifier_files: Mapping[str, bytes],
    verifier_dest_dir: str,
) -> None:
    if not verifier_files:
        return
    await backend.copy_in(handle_id, pack_relative_tar(verifier_files), verifier_dest_dir)
    if verifier_dest_dir != "/":
        root_tests = {k: v for k, v in verifier_files.items() if k.startswith("tests/")}
        if root_tests:
            await backend.copy_in(handle_id, pack_relative_tar(root_tests), "/")


async def _run_harbor_verifier_in_handle(
    *,
    backend: SandboxBackend,
    handle_b: str,
    stage_b_spec: SandboxSpec,
    verifier_bundle: VerifierBundle,
    artifact_files: Mapping[str, bytes] | None,
    task_id: str,
    execution_id: str,
    source_execution_id: str | None,
    agent_execution: str | None,
    verifier_timeout_sec: float,
    verifier_dest_dir: str,
    reward_key: str | None,
    success_detail: str,
) -> tuple[EvaluationOutcome, dict[str, float], ExecResult]:
    if artifact_files:
        clean_artifacts = {relative_path(k): v for k, v in artifact_files.items()}
        if clean_artifacts:
            await backend.copy_in(handle_b, pack_relative_tar(clean_artifacts), verifier_dest_dir)
    verifier_files = {relative_path(k): v for k, v in verifier_bundle.verifier_files.items()}
    await _stage_verifier_files(backend, handle_b, verifier_files, verifier_dest_dir)

    exec_b = await backend.exec(
        handle_b,
        verifier_bundle.grading_command,
        command_id=f"{execution_id}:stage_b",
        timeout_sec=verifier_timeout_sec,
    )
    if exec_b.timed_out or exec_b.exit_code == 124:
        return (
            _no_verdict(
                task_id=task_id,
                execution_id=execution_id,
                category=NoVerdictCategory.EXEC_TIMEOUT_124,
                detail=f"Stage B verifier timed out (exit_code={exec_b.exit_code})",
                agent_execution=agent_execution or "executed",
            ),
            {},
            exec_b,
        )
    if _is_oom(exec_b, stage_b_spec):
        return (
            _no_verdict(
                task_id=task_id,
                execution_id=execution_id,
                category=NoVerdictCategory.SANDBOX_OOM,
                detail="Stage B verifier killed by OOM",
                agent_execution=agent_execution or "executed",
            ),
            {},
            exec_b,
        )
    try:
        score, rewards = await _read_reward_from_handle(
            backend,
            handle_b,
            verifier_bundle,
            reward_key=reward_key,
        )
    except HarborRewardError as exc:
        return (
            EvaluationOutcome(
                task_id=task_id,
                execution_id=execution_id,
                verdict_state=VerdictState.NO_VERDICT,
                has_verdict=False,
                score=None,
                failure_category=NoVerdictCategory.VERIFIER_OUTPUT_INVALID,
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
                detail=str(exc),
            ),
            {},
            exec_b,
        )
    outcome = EvaluationOutcome(
        task_id=task_id,
        execution_id=execution_id,
        verdict_state=VerdictState.GRADED,
        has_verdict=True,
        score=score,
        source_execution_id=source_execution_id or execution_id,
        agent_execution=agent_execution,
        detail=success_detail,
    )
    return outcome, rewards, exec_b


async def run_harbor_stage_b_offline(
    *,
    backend: SandboxBackend,
    verifier_spec: SandboxSpec,
    verifier_bundle: VerifierBundle,
    artifact_files: Mapping[str, bytes],
    task_id: str,
    execution_id: str,
    source_execution_id: str | None = None,
    agent_execution: str | None = "executed",
    verifier_timeout_sec: float = 120.0,
    verifier_dest_dir: str = "/workspace",
    reward_key: str | None = None,
) -> tuple[EvaluationOutcome, dict[str, float], ExecResult | None]:
    """Run strictly offline Harbor Stage B verification with shared root/workspace staging & reward lookup."""
    stage_b_spec = enforce_stage_b_spec(verifier_spec)
    try:
        await backend.preflight(stage_b_spec.isolation_level)
        handle_b = await backend.create(stage_b_spec)
    except SandboxUnavailableError as exc:
        return (
            EvaluationOutcome(
                task_id=task_id,
                execution_id=execution_id,
                verdict_state=VerdictState.NO_VERDICT,
                has_verdict=False,
                score=None,
                failure_category=NoVerdictCategory.PREFLIGHT_UNAVAILABLE,
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
                detail=f"Stage B sandbox unavailable: {exc}",
            ),
            {},
            None,
        )

    try:
        return await _run_harbor_verifier_in_handle(
            backend=backend,
            handle_b=handle_b,
            stage_b_spec=stage_b_spec,
            verifier_bundle=verifier_bundle,
            artifact_files=artifact_files,
            task_id=task_id,
            execution_id=execution_id,
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
            verifier_timeout_sec=verifier_timeout_sec,
            verifier_dest_dir=verifier_dest_dir,
            reward_key=reward_key,
            success_detail="Harbor Stage B offline verification graded",
        )
    finally:
        await backend.destroy(handle_b)


async def run_harbor_stage_b_from_snapshot(
    *,
    backend: SandboxBackend,
    snapshot_ref: str,
    verifier_spec: SandboxSpec,
    verifier_bundle: VerifierBundle,
    task_id: str,
    execution_id: str,
    source_execution_id: str | None = None,
    agent_execution: str | None = "executed",
    verifier_timeout_sec: float = 120.0,
    verifier_dest_dir: str = "/workspace",
    reward_key: str | None = None,
) -> tuple[EvaluationOutcome, dict[str, float], ExecResult | None]:
    """Restore an immutable Stage A snapshot strictly offline and execute Harbor Stage B verification."""
    if not isinstance(backend, SnapshotCapable):
        raise SandboxUnavailableError("Backend does not implement SnapshotCapable for snapshot verification")
    stage_b_spec = enforce_stage_b_spec(verifier_spec)
    try:
        await backend.preflight(stage_b_spec.isolation_level)
        handle_b = await backend.create_offline_from_snapshot(snapshot_ref, stage_b_spec)
    except SandboxUnavailableError as exc:
        return (
            EvaluationOutcome(
                task_id=task_id,
                execution_id=execution_id,
                verdict_state=VerdictState.NO_VERDICT,
                has_verdict=False,
                score=None,
                failure_category=NoVerdictCategory.PREFLIGHT_UNAVAILABLE,
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
                detail=f"Stage B snapshot sandbox unavailable: {exc}",
            ),
            {},
            None,
        )

    try:
        return await _run_harbor_verifier_in_handle(
            backend=backend,
            handle_b=handle_b,
            stage_b_spec=stage_b_spec,
            verifier_bundle=verifier_bundle,
            artifact_files=None,
            task_id=task_id,
            execution_id=execution_id,
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
            verifier_timeout_sec=verifier_timeout_sec,
            verifier_dest_dir=verifier_dest_dir,
            reward_key=reward_key,
            success_detail="Harbor Stage B snapshot offline verification graded",
        )
    finally:
        await backend.destroy(handle_b)


def _build_train_feedback(
    options: HarborRunOptions,
    exec_a: ExecResult,
    exec_b: ExecResult | None,
) -> dict[str, object] | None:
    if options.task_split != "train":
        return None
    secrets = [b.secret_value for b in options.secret_bindings]
    if options.upstream_api_key:
        secrets.append(options.upstream_api_key)
    return summarize_harbor_feedback(exec_a, verifier_result=exec_b, secrets=secrets)


def _materialize_stage_a_bundle(
    artifacts_dir: Path,
    bundle_tar: bytes | None,
    *,
    options: HarborRunOptions,
    task_id: str,
    fallback_manifest: ArtifactManifest,
) -> tuple[ArtifactManifest, dict[str, bytes]]:
    if bundle_tar is None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        fallback_manifest.save(artifacts_dir / "manifest.json")
        return fallback_manifest, {}
    return _write_manifest_and_extract(artifacts_dir, bundle_tar, options=options, task_id=task_id)


class HarborTaskRunner:
    """Backend-agnostic Harbor task runner delegating Stage A to run_sandbox_stage_a."""

    def __init__(
        self,
        backend: SandboxBackend,
        *,
        vault: LeaseProvider | None = None,
        ledger: LedgerStore | None = None,
    ) -> None:
        self._backend = backend
        self._vault = vault
        self._ledger = ledger

    def _validate_stage_a_preconditions(self, options: HarborRunOptions) -> None:
        caps = self._backend.capabilities()
        if any(mount.kind == "bind" for mount in options.mounts) and not caps.supports_host_bind_mounts:
            raise SandboxUnavailableError(
                f"Backend {caps.backend_type!r} does not support host bind mounts; deliver files via agent_files"
            )
        if options.candidate_network_mode == "egress-gateway" and self._vault is None and not options.egress_endpoint:
            raise SandboxUnavailableError("Harbor egress-gateway mode requires an active EgressVaultServer")

    async def _grade_snapshot_stage_b(
        self,
        pkg: HarborTaskPackage,
        options: HarborRunOptions,
        stage_b_spec: SandboxSpec,
        *,
        snapshot_ref: str,
        exec_a: ExecResult,
        receipt: MeteringReceipt | None,
        manifest: ArtifactManifest,
    ) -> HarborExecutionReport:
        options.artifacts_dir.mkdir(parents=True, exist_ok=True)
        manifest.save(options.artifacts_dir / "manifest.json")
        try:
            outcome, rewards, exec_b = await run_harbor_stage_b_from_snapshot(
                backend=self._backend,
                snapshot_ref=snapshot_ref,
                verifier_spec=stage_b_spec,
                verifier_bundle=pkg.verifier_bundle,
                task_id=pkg.task_id,
                execution_id=options.execution_id,
                source_execution_id=options.execution_id,
                agent_execution="executed",
                verifier_timeout_sec=options.verifier_timeout_sec,
                verifier_dest_dir=options.verifier_dest_dir,
                reward_key=options.reward_key,
            )
            return HarborExecutionReport(
                outcome=outcome,
                manifest=manifest,
                verification_strategy="snapshot_offline",
                metering_receipt=receipt,
                rewards=rewards,
                public_feedback=_build_train_feedback(options, exec_a, exec_b),
            )
        finally:
            if isinstance(self._backend, SnapshotCapable):
                await self._backend.delete_snapshot(snapshot_ref)

    async def evaluate(self, pkg: HarborTaskPackage, options: HarborRunOptions) -> HarborExecutionReport:
        """Execute Stage A via shared target runner and perform capability-selected Stage B offline grading."""
        strategy = select_verification_strategy(self._backend, options.verification_mode)
        self._validate_stage_a_preconditions(options)
        raw_stage_a, raw_stage_b = HarborTaskLoader.build_stage_specs(
            pkg,
            run_id=options.run_id,
            execution_id=options.execution_id,
            isolation_level=options.isolation_level,
            candidate_network_mode=options.candidate_network_mode,
            candidate_role=options.candidate_role,
            image_override=options.image_override,
            cpu_quota_cores=options.cpu_quota_cores,
            memory_limit_bytes=options.memory_limit_bytes,
            allowed_domains=options.allowed_domains,
        )
        stage_b_spec = enforce_stage_b_spec(replace(raw_stage_b, working_dir=options.verifier_dest_dir))
        handoff_mode: Literal["snapshot", "bundle"] = (
            "snapshot" if strategy == "snapshot_offline" else "bundle"
        )
        stage_a_opts = SandboxStageAOptions(
            run_id=options.run_id,
            execution_id=options.execution_id,
            snapshot_id=options.snapshot_id,
            task_id=pkg.task_id,
            agent_argv=options.agent_argv,
            image=raw_stage_a.image or "",
            working_dir=options.candidate_dest_dir,
            role=options.candidate_role,
            isolation_level=options.isolation_level,
            cpu_quota_cores=options.cpu_quota_cores,
            memory_limit_bytes=options.memory_limit_bytes,
            timeout_sec=options.candidate_timeout_sec,
            handoff_mode=handoff_mode,
            candidate_network_mode=options.candidate_network_mode,
            collect_paths=options.collect_paths,
            mounts=options.mounts,
            public_files=pkg.candidate_bundle.files,
            agent_files=options.agent_files,
            instruction=pkg.instruction,
            allowed_domains=options.allowed_domains,
            secret_bindings=options.secret_bindings,
            max_calls=options.max_calls,
            allow_loopback_upstream=options.allow_loopback_upstream,
            wire_api=options.wire_api,
            upstream_base_url=options.upstream_base_url,
            upstream_api_key=options.upstream_api_key,
            upstream_model=options.upstream_model,
            egress_endpoint=options.egress_endpoint,
            egress_token=options.egress_token,
        )

        try:
            stage_a = await run_sandbox_stage_a(
                self._backend,
                stage_a_opts,
                vault=self._vault,
                ledger=self._ledger,
            )
        except SandboxHandoffError as exc:
            return HarborExecutionReport(
                outcome=_no_verdict(
                    task_id=pkg.task_id,
                    execution_id=options.execution_id,
                    category=NoVerdictCategory.ARTIFACT_COLLECTION_FAILED,
                    detail=f"Stage A artifact collection failed: {exc}",
                ),
                manifest=_empty_manifest(pkg, options),
                verification_strategy=strategy,
                metering_receipt=exc.metering_receipt,
                public_feedback=(
                    _build_train_feedback(options, exc.exec_result, None)
                    if exc.exec_result is not None
                    else None
                ),
            )
        except SandboxUnavailableError as exc:
            if options.verification_mode == "two_stage":
                outcome = _no_verdict(
                    task_id=pkg.task_id,
                    execution_id=options.execution_id,
                    category=NoVerdictCategory.PREFLIGHT_UNAVAILABLE,
                    detail=f"Stage A sandbox unavailable: {exc}",
                    agent_execution="not_started",
                )
                return HarborExecutionReport(
                    outcome=outcome,
                    manifest=_empty_manifest(pkg, options),
                    verification_strategy=strategy,
                )
            raise

        if stage_a.timed_out:
            outcome = _no_verdict(
                task_id=pkg.task_id,
                execution_id=options.execution_id,
                category=NoVerdictCategory.EXEC_TIMEOUT_124,
                detail=f"Stage A execution timed out (exit_code={stage_a.exec_result.exit_code})",
            )
            return HarborExecutionReport(
                outcome=outcome,
                manifest=stage_a.manifest,
                verification_strategy=strategy,
                metering_receipt=stage_a.metering_receipt,
                public_feedback=_build_train_feedback(options, stage_a.exec_result, None),
            )
        if stage_a.oom_killed:
            outcome = _no_verdict(
                task_id=pkg.task_id,
                execution_id=options.execution_id,
                category=NoVerdictCategory.SANDBOX_OOM,
                detail="Stage A execution killed by OOM",
            )
            return HarborExecutionReport(
                outcome=outcome,
                manifest=stage_a.manifest,
                verification_strategy=strategy,
                metering_receipt=stage_a.metering_receipt,
                public_feedback=_build_train_feedback(options, stage_a.exec_result, None),
            )

        if strategy == "snapshot_offline":
            snapshot_ref = stage_a.manifest.snapshot_ref
            if not snapshot_ref:
                raise SandboxUnavailableError("Stage A snapshot handoff returned no snapshot_ref")
            return await self._grade_snapshot_stage_b(
                pkg,
                options,
                stage_b_spec,
                snapshot_ref=snapshot_ref,
                exec_a=stage_a.exec_result,
                receipt=stage_a.metering_receipt,
                manifest=stage_a.manifest,
            )

        try:
            manifest, artifact_files = _materialize_stage_a_bundle(
                options.artifacts_dir,
                stage_a.bundle_tar,
                options=options,
                task_id=pkg.task_id,
                fallback_manifest=stage_a.manifest,
            )
        except (SandboxError, ValueError, tarfile.TarError, OSError) as exc:
            return HarborExecutionReport(
                outcome=_no_verdict(
                    task_id=pkg.task_id,
                    execution_id=options.execution_id,
                    category=NoVerdictCategory.ARTIFACT_COLLECTION_FAILED,
                    detail=f"Stage A artifact collection failed: {exc}",
                ),
                manifest=_empty_manifest(pkg, options),
                verification_strategy="two_stage_separated",
                metering_receipt=stage_a.metering_receipt,
                public_feedback=_build_train_feedback(options, stage_a.exec_result, None),
            )

        missing_req = [req for req in pkg.verifier_bundle.required_inputs if relative_path(req) not in artifact_files]
        if missing_req:
            return HarborExecutionReport(
                outcome=_no_verdict(
                    task_id=pkg.task_id,
                    execution_id=options.execution_id,
                    category=NoVerdictCategory.ARTIFACT_COLLECTION_FAILED,
                    detail=f"Missing required Stage A artifacts: {missing_req}",
                ),
                manifest=manifest,
                verification_strategy="two_stage_separated",
                metering_receipt=stage_a.metering_receipt,
                public_feedback=_build_train_feedback(options, stage_a.exec_result, None),
            )

        outcome, rewards, exec_b = await run_harbor_stage_b_offline(
            backend=self._backend,
            verifier_spec=stage_b_spec,
            verifier_bundle=pkg.verifier_bundle,
            artifact_files=artifact_files,
            task_id=pkg.task_id,
            execution_id=options.execution_id,
            source_execution_id=options.execution_id,
            agent_execution="executed",
            verifier_timeout_sec=options.verifier_timeout_sec,
            verifier_dest_dir=options.verifier_dest_dir,
            reward_key=options.reward_key,
        )
        return HarborExecutionReport(
            outcome=outcome,
            manifest=manifest,
            verification_strategy="two_stage_separated",
            metering_receipt=stage_a.metering_receipt,
            rewards=rewards,
            public_feedback=_build_train_feedback(options, stage_a.exec_result, exec_b),
        )
