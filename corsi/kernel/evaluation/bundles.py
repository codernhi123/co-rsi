# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two-stage evaluation bundles, artifact manifests, and isolated Stage A/B orchestration."""

from __future__ import annotations

import hashlib
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from corsi.contracts.evaluation_artifacts import (
    ArtifactEntry as ArtifactEntry,
)
from corsi.contracts.evaluation_artifacts import (
    ArtifactManifest as ArtifactManifest,
)
from corsi.kernel.evaluation.outcomes import (
    EvaluationOutcome,
    NoVerdictCategory,
    VerdictState,
    parse_verifier_reward,
)
from corsi.substrate.sandbox.backends.protocol import (
    ExecResult,
    IsolationLevel,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
)
from corsi.substrate.sandbox.client import SandboxError
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map as extract_tar_bytes_map,
)
from corsi.substrate.sandbox.payload import (
    pack_relative_tar as build_tar_bytes,
)
from corsi.substrate.sandbox.payload import (
    relative_path as normalize_rel_path,
)
from corsi.substrate.sandbox.payload import sanitize_copy_out_tar
from corsi.substrate.storage.guardrail_check import (
    snapshot_directory_tree,
    verify_guardrail_tree_diff,
)


@dataclass(frozen=True)
class CandidateBundle:
    """Public repository files and tests exposed to Stage A candidate execution."""

    task_id: str
    files: Mapping[str, bytes]
    instruction: str = ""
    public_tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerifierBundle:
    """Private grading assets exposed exclusively to Stage B verifier execution."""

    task_id: str
    verifier_files: Mapping[str, bytes]
    reward_path: str = "logs/verifier/reward.txt"
    required_inputs: tuple[str, ...] = ()
    grading_command: Sequence[str] = ("/bin/sh", "verifier/test.sh")
    reward_format: Literal["json", "txt"] | None = None


def _matches_hidden_prefix(raw_path: str, hidden_prefixes: Sequence[str]) -> bool:
    stripped = raw_path.strip().lstrip("/")
    if stripped.startswith("./"):
        stripped = stripped[2:]
    for prefix in hidden_prefixes:
        clean_prefix = prefix.strip().lstrip("/").rstrip("/")
        if clean_prefix.startswith("./"):
            clean_prefix = clean_prefix[2:]
        if not clean_prefix:
            continue
        if stripped == clean_prefix or stripped.startswith(f"{clean_prefix}/"):
            return True
    return False


def split_task_bundles(
    task_id: str,
    repo_files: Mapping[str, bytes],
    verifier_files: Mapping[str, bytes],
    *,
    public_test_paths: Sequence[str] = (),
    hidden_verifier_prefixes: Sequence[str] = ("verifier/", "solution/", "tests/private/"),
    instruction: str = "",
    reward_path: str = "logs/verifier/reward.txt",
    required_inputs: tuple[str, ...] = (),
    grading_command: Sequence[str] = ("/bin/sh", "verifier/test.sh"),
    reward_format: Literal["json", "txt"] | None = None,
) -> tuple[CandidateBundle, VerifierBundle]:
    """Split task inputs into disjoint CandidateBundle and VerifierBundle; reject leaks."""
    for path in repo_files:
        if _matches_hidden_prefix(path, hidden_verifier_prefixes):
            raise ValueError(f"Hidden verifier path leaked into repo_files: {path!r}")
    for path in public_test_paths:
        if _matches_hidden_prefix(path, hidden_verifier_prefixes):
            raise ValueError(f"Hidden verifier path leaked into public_test_paths: {path!r}")

    candidate = CandidateBundle(
        task_id=task_id,
        files=dict(repo_files),
        instruction=instruction,
        public_tests=tuple(public_test_paths),
    )
    verifier = VerifierBundle(
        task_id=task_id,
        verifier_files=dict(verifier_files),
        reward_path=reward_path,
        required_inputs=tuple(required_inputs),
        grading_command=tuple(grading_command),
        reward_format=reward_format,
    )
    return candidate, verifier


def _is_oom(result: ExecResult, spec: SandboxSpec) -> bool:
    if result.exit_code != 137 or result.peak_memory_bytes is None:
        return False
    return result.peak_memory_bytes >= spec.memory_limit_bytes


def _no_verdict(
    *,
    task_id: str,
    execution_id: str,
    category: NoVerdictCategory,
    detail: str,
    source_execution_id: str | None = None,
    agent_execution: str | None = "executed",
) -> EvaluationOutcome:
    return EvaluationOutcome(
        task_id=task_id,
        execution_id=execution_id,
        verdict_state=VerdictState.NO_VERDICT,
        has_verdict=False,
        score=None,
        failure_category=category,
        source_execution_id=source_execution_id,
        agent_execution=agent_execution,
        detail=detail,
    )


def enforce_stage_b_spec(verifier_spec: SandboxSpec) -> SandboxSpec:
    """Force Stage B verifier SandboxSpec to role='verifier' and network_mode='no-network'."""
    return replace(
        verifier_spec,
        role="verifier",
        network_mode="no-network",
        allowed_domains=(),
        proxy_port=None,
    )


async def run_stage_b_verification(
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
) -> EvaluationOutcome:
    """Execute isolated Stage B verification over VerifierBundle + verified artifacts only."""
    stage_b_spec = enforce_stage_b_spec(verifier_spec)
    try:
        await backend.preflight(stage_b_spec.isolation_level)
        handle_b = await backend.create(stage_b_spec)
    except SandboxUnavailableError as exc:
        return _no_verdict(
            task_id=task_id,
            execution_id=execution_id,
            category=NoVerdictCategory.PREFLIGHT_UNAVAILABLE,
            detail=f"Stage B sandbox unavailable: {exc}",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    try:
        stage_b_files: dict[str, bytes] = {}
        for rel_path, data in artifact_files.items():
            stage_b_files[normalize_rel_path(rel_path)] = data
        # Verifier files take precedence so candidate artifacts cannot overwrite grading logic.
        for rel_path, data in verifier_bundle.verifier_files.items():
            stage_b_files[normalize_rel_path(rel_path)] = data

        await backend.copy_in(handle_b, build_tar_bytes(stage_b_files), verifier_dest_dir)
        exec_b = await backend.exec(
            handle_b,
            verifier_bundle.grading_command,
            command_id=f"{execution_id}:stage_b",
            timeout_sec=verifier_timeout_sec,
        )
        if exec_b.timed_out or exec_b.exit_code == 124:
            return _no_verdict(
                task_id=task_id,
                execution_id=execution_id,
                category=NoVerdictCategory.EXEC_TIMEOUT_124,
                detail=f"Stage B verifier timed out (exit_code={exec_b.exit_code})",
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
            )
        if _is_oom(exec_b, stage_b_spec):
            return _no_verdict(
                task_id=task_id,
                execution_id=execution_id,
                category=NoVerdictCategory.SANDBOX_OOM,
                detail="Stage B verifier killed by OOM",
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
            )

        raw_reward_bytes: bytes | None = None
        try:
            reward_raw_tar, _ = await backend.copy_out(handle_b, [verifier_bundle.reward_path])
            clean_reward_tar, _ = sanitize_copy_out_tar(reward_raw_tar, collect_rejected=False)
            reward_map = extract_tar_bytes_map(clean_reward_tar)
            norm_reward_path = normalize_rel_path(verifier_bundle.reward_path)
            raw_reward_bytes = reward_map.get(norm_reward_path)
        except (SandboxError, ValueError, tarfile.TarError):
            raw_reward_bytes = None

        fmt: Literal["json", "txt"] = (
            verifier_bundle.reward_format
            if verifier_bundle.reward_format is not None
            else ("json" if verifier_bundle.reward_path.endswith(".json") else "txt")
        )
        return parse_verifier_reward(
            raw_reward_bytes,
            fmt=fmt,
            task_id=task_id,
            execution_id=execution_id,
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )
    finally:
        await backend.destroy(handle_b)


class TwoStageEvaluator:
    """Runs Stage A candidate execution and Stage B offline verification in separate sandboxes."""

    def __init__(self, backend_factory_or_backend: SandboxBackend | Callable[[IsolationLevel], SandboxBackend]) -> None:
        self._backend_or_factory = backend_factory_or_backend

    def _resolve_backend(self, spec: SandboxSpec) -> SandboxBackend:
        if callable(self._backend_or_factory) and not hasattr(self._backend_or_factory, "create"):
            return self._backend_or_factory(spec.isolation_level)
        return self._backend_or_factory  # type: ignore[return-value]

    async def evaluate_task(
        self,
        *,
        run_id: str,
        execution_id: str,
        snapshot_id: str,
        candidate_bundle: CandidateBundle,
        verifier_bundle: VerifierBundle,
        candidate_spec: SandboxSpec,
        verifier_spec: SandboxSpec,
        artifacts_dir: Path,
        agent_argv: Sequence[str],
        collect_paths: Sequence[str],
        candidate_timeout_sec: float = 300.0,
        verifier_timeout_sec: float = 120.0,
        candidate_dest_dir: str = "/workspace",
        verifier_dest_dir: str = "/workspace",
        optional_collect_paths: Sequence[str] = (),
        guardrail_before_tree: Mapping[str, str] | None = None,
        guardrail_globs: Sequence[str] = (),
        candidate_after_tree: Mapping[str, str] | None = None,
    ) -> tuple[EvaluationOutcome, ArtifactManifest]:
        """Execute Stage A, destroy it, verify manifest, then execute Stage B."""
        task_id = candidate_bundle.task_id
        empty_manifest = ArtifactManifest(
            schema_version="1.0",
            run_id=run_id,
            execution_id=execution_id,
            snapshot_id=snapshot_id,
            collected=(),
            task_id=task_id,
        )

        backend_a = self._resolve_backend(candidate_spec)
        try:
            await backend_a.preflight(candidate_spec.isolation_level)
            handle_a = await backend_a.create(candidate_spec)
        except SandboxUnavailableError as exc:
            outcome = _no_verdict(
                task_id=task_id,
                execution_id=execution_id,
                category=NoVerdictCategory.PREFLIGHT_UNAVAILABLE,
                detail=f"Stage A sandbox unavailable: {exc}",
            )
            return outcome, empty_manifest

        stage_a_failure: EvaluationOutcome | None = None
        artifact_files: dict[str, bytes] = {}
        manifest = empty_manifest
        stage_a_destroyed = False

        try:
            await backend_a.copy_in(handle_a, build_tar_bytes(candidate_bundle.files), candidate_dest_dir)
            exec_a = await backend_a.exec(
                handle_a,
                agent_argv,
                command_id=f"{execution_id}:stage_a",
                timeout_sec=candidate_timeout_sec,
            )
            if exec_a.timed_out or exec_a.exit_code == 124:
                stage_a_failure = _no_verdict(
                    task_id=task_id,
                    execution_id=execution_id,
                    category=NoVerdictCategory.EXEC_TIMEOUT_124,
                    detail=f"Stage A execution timed out (exit_code={exec_a.exit_code})",
                )
            elif _is_oom(exec_a, candidate_spec):
                stage_a_failure = _no_verdict(
                    task_id=task_id,
                    execution_id=execution_id,
                    category=NoVerdictCategory.SANDBOX_OOM,
                    detail="Stage A execution killed by OOM",
                )
            else:
                try:
                    raw_tar, _ = await backend_a.copy_out(handle_a, collect_paths)
                    clean_tar, clean_meta = sanitize_copy_out_tar(raw_tar, collect_rejected=True)
                    artifact_files = extract_tar_bytes_map(clean_tar)
                    artifacts_dir.mkdir(parents=True, exist_ok=True)
                    resolved_root = artifacts_dir.resolve()
                    entries: list[ArtifactEntry] = []
                    for rel_path in sorted(artifact_files):
                        data = artifact_files.get(rel_path, b"")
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
                    collected_paths = {entry.path for entry in entries}
                    missing_opt = tuple(
                        p for p in optional_collect_paths if normalize_rel_path(p) not in collected_paths
                    )
                    missing_req = [
                        req for req in verifier_bundle.required_inputs if normalize_rel_path(req) not in collected_paths
                    ]
                    manifest = ArtifactManifest(
                        schema_version="1.0",
                        run_id=run_id,
                        execution_id=execution_id,
                        snapshot_id=snapshot_id,
                        collected=tuple(entries),
                        missing_optional=missing_opt,
                        rejected_unsafe=tuple(clean_meta.get("rejected", ())),
                        task_id=task_id,
                    )
                    manifest.save(artifacts_dir / "manifest.json")
                    if missing_req:
                        stage_a_failure = _no_verdict(
                            task_id=task_id,
                            execution_id=execution_id,
                            category=NoVerdictCategory.ARTIFACT_COLLECTION_FAILED,
                            detail=f"Missing required Stage A artifacts: {missing_req}",
                        )
                except (SandboxError, ValueError, tarfile.TarError, OSError) as exc:
                    stage_a_failure = _no_verdict(
                        task_id=task_id,
                        execution_id=execution_id,
                        category=NoVerdictCategory.ARTIFACT_COLLECTION_FAILED,
                        detail=f"Stage A artifact collection failed: {exc}",
                    )
        finally:
            stage_a_destroyed = await backend_a.destroy(handle_a)

        if not stage_a_destroyed:
            raise RuntimeError(f"Stage A sandbox {handle_a!r} destroy() did not return True before Stage B")

        if stage_a_failure is not None:
            return stage_a_failure, manifest

        if guardrail_before_tree is not None and guardrail_globs:
            if candidate_after_tree is not None:
                after_tree = dict(candidate_after_tree)
            else:
                after_tree = dict(guardrail_before_tree)
                collected_set = {entry.path for entry in manifest.collected}
                for rel_path, sha256 in snapshot_directory_tree(artifacts_dir).items():
                    if rel_path == "manifest.json" and rel_path not in collected_set:
                        continue
                    after_tree[rel_path] = sha256
                for entry in manifest.collected:
                    after_tree[entry.path] = entry.sha256
            tampered = verify_guardrail_tree_diff(guardrail_before_tree, after_tree, guardrail_globs)
            if tampered:
                outcome = EvaluationOutcome(
                    task_id=task_id,
                    execution_id=execution_id,
                    verdict_state=VerdictState.GUARDRAIL_REJECTED,
                    has_verdict=False,
                    score=None,
                    detail=f"Guardrail tree modification rejected: {tampered}",
                )
                return outcome, manifest

        backend_b = self._resolve_backend(verifier_spec)
        outcome = await run_stage_b_verification(
            backend=backend_b,
            verifier_spec=verifier_spec,
            verifier_bundle=verifier_bundle,
            artifact_files=artifact_files,
            task_id=task_id,
            execution_id=execution_id,
            source_execution_id=execution_id,
            agent_execution="executed",
            verifier_timeout_sec=verifier_timeout_sec,
            verifier_dest_dir=verifier_dest_dir,
        )
        return outcome, manifest
