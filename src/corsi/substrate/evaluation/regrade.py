# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage-B-only regrading over verified Stage A ArtifactManifest snapshots."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from corsi.substrate.evaluation.bundles import (
    ArtifactManifest,
    VerifierBundle,
    normalize_rel_path,
    run_stage_b_verification,
)
from corsi.substrate.evaluation.outcomes import EvaluationOutcome
from corsi.substrate.sandbox.backends.protocol import SandboxBackend, SandboxSpec
from corsi.substrate.storage.workspace_manager import read_regular_file


class RegradeError(ValueError):
    """Raised when a manifest is incomplete, tampered with, or mismatched for regrading."""


def load_verified_manifest_artifacts(
    *,
    source_manifest: ArtifactManifest,
    source_artifacts_dir: Path,
    task_id: str,
    required_inputs: Sequence[str] = (),
    source_completed: bool = True,
) -> dict[str, bytes]:
    """Verify manifest integrity, required inputs, and SHA-256 digests on disk before Stage B."""
    if not source_completed:
        raise RegradeError("Cannot regrade from an incomplete source execution")

    if source_manifest.task_id and source_manifest.task_id != task_id:
        raise RegradeError(
            f"Manifest task_id {source_manifest.task_id!r} does not match requested task_id {task_id!r}"
        )

    collected_by_path = {entry.path: entry for entry in source_manifest.collected}
    for req_path in required_inputs:
        norm_req = normalize_rel_path(req_path)
        if norm_req not in collected_by_path:
            raise RegradeError(f"Required input missing from source manifest: {norm_req!r}")

    resolved_root = source_artifacts_dir.resolve()
    artifact_files: dict[str, bytes] = {}
    for entry in source_manifest.collected:
        rel_path = normalize_rel_path(entry.path)
        try:
            file_state = read_regular_file(resolved_root, rel_path, error_cls=RegradeError)
        except OSError as exc:
            raise RegradeError(f"Artifact file unavailable on disk: {rel_path!r}") from exc
        actual_sha256 = hashlib.sha256(file_state.content).hexdigest()
        if actual_sha256 != entry.sha256:
            raise RegradeError(
                f"Artifact SHA-256 mismatch for {rel_path!r}: expected {entry.sha256}, got {actual_sha256}"
            )
        artifact_files[rel_path] = file_state.content
    return artifact_files


async def regrade_from_manifest(
    *,
    source_manifest: ArtifactManifest,
    source_artifacts_dir: Path,
    verifier_bundle: VerifierBundle,
    backend: SandboxBackend,
    verifier_spec: SandboxSpec,
    task_id: str,
    execution_id: str,
    source_completed: bool = True,
    verifier_timeout_sec: float = 120.0,
    verifier_dest_dir: str = "/workspace",
) -> EvaluationOutcome:
    """Regrade a previously collected Stage A artifact set in an isolated Stage B sandbox."""
    artifact_files = load_verified_manifest_artifacts(
        source_manifest=source_manifest,
        source_artifacts_dir=source_artifacts_dir,
        task_id=task_id,
        required_inputs=verifier_bundle.required_inputs,
        source_completed=source_completed,
    )

    return await run_stage_b_verification(
        backend=backend,
        verifier_spec=verifier_spec,
        verifier_bundle=verifier_bundle,
        artifact_files=artifact_files,
        task_id=task_id,
        execution_id=execution_id,
        source_execution_id=source_manifest.execution_id,
        agent_execution=None,
        verifier_timeout_sec=verifier_timeout_sec,
        verifier_dest_dir=verifier_dest_dir,
    )
