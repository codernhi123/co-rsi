# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure unit tests for TwoStageEvaluator bundles, outcomes taxonomy, tar sanitization, and regrade validation."""

from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from corsi.substrate.evaluation.bundles import (
    ArtifactEntry,
    ArtifactManifest,
    VerifierBundle,
    build_tar_bytes,
    extract_tar_bytes_map,
    split_task_bundles,
)
from corsi.substrate.evaluation.outcomes import (
    EvaluationOutcome,
    NoVerdictCategory,
    VerdictState,
    aggregate_outcomes,
    parse_verifier_reward,
)
from corsi.substrate.evaluation.regrade import RegradeError, regrade_from_manifest
from corsi.substrate.sandbox.backends.protocol import BackendCapabilities, ExecResult, SandboxSpec

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("raw", "fmt", "expected_state", "expected_score"),
    [
        (b"0.0\n", "txt", VerdictState.GRADED, 0.0),
        (b'{"reward": 0.75}', "json", VerdictState.GRADED, 0.75),
        (None, "txt", VerdictState.NO_VERDICT, None),
        (b"NaN\n", "txt", VerdictState.NO_VERDICT, None),
        (b'{"other": 1}', "json", VerdictState.NO_VERDICT, None),
        (b'{"reward": true}', "json", VerdictState.NO_VERDICT, None),
    ],
)
def test_parse_verifier_reward_variants(
    raw: bytes | None,
    fmt: str,
    expected_state: VerdictState,
    expected_score: float | None,
) -> None:
    outcome = parse_verifier_reward(raw, fmt=fmt, task_id="t1", execution_id="e1")
    assert outcome.verdict_state == expected_state
    assert outcome.score == expected_score
    if expected_state == VerdictState.NO_VERDICT:
        assert outcome.failure_category == NoVerdictCategory.VERIFIER_OUTPUT_INVALID


def test_aggregate_outcomes_preserves_graded_zero_and_excludes_no_verdict() -> None:
    outcomes = [
        EvaluationOutcome("t1", "e1", VerdictState.GRADED, True, score=1.0),
        EvaluationOutcome("t2", "e2", VerdictState.GRADED, True, score=0.0),
        EvaluationOutcome(
            "t3", "e3", VerdictState.NO_VERDICT, False, failure_category=NoVerdictCategory.EXEC_TIMEOUT_124
        ),
        EvaluationOutcome("t4", "e4", VerdictState.GUARDRAIL_REJECTED, False),
    ]
    summary = aggregate_outcomes(outcomes)
    assert summary["total"] == 4
    assert summary["graded_count"] == 2
    assert summary["no_verdict_count"] == 1
    assert summary["guardrail_rejected_count"] == 1
    assert summary["judged_mean_score"] == pytest.approx(0.5)


def test_split_task_bundles_rejects_verifier_and_private_test_leaks() -> None:
    with pytest.raises(ValueError, match="verifier/"):
        split_task_bundles("task-1", {"verifier/test.sh": b"leak"}, {"verifier/test.sh": b"real"})
    with pytest.raises(ValueError, match="tests/private/"):
        split_task_bundles(
            "task-1",
            {"app.py": b"ok"},
            {"tests/private/t.py": b"secret"},
            public_test_paths=("tests/private/t.py",),
        )


def test_tar_roundtrip_sanitization_and_regrade_input_validation(tmp_path: Path) -> None:
    raw_tar = build_tar_bytes({"sub/ok.txt": b"hello"})
    assert extract_tar_bytes_map(raw_tar) == {"sub/ok.txt": b"hello"}

    # Symlink sanitized out during extraction (never extracted or passed through)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo("evil_link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    assert extract_tar_bytes_map(stream.getvalue()) == {}

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    patch = b"diff\n"
    (art_dir / "patch.diff").write_bytes(patch)
    manifest = ArtifactManifest(
        run_id="r",
        execution_id="e",
        snapshot_id="s",
        task_id="task-regrade",
        collected=(ArtifactEntry("patch.diff", hashlib.sha256(patch).hexdigest(), len(patch)),),
    )

    class _NoopBackend:
        async def preflight(self, required_level: str) -> None: ...
        def capabilities(self) -> BackendCapabilities:
            return BackendCapabilities("noop", "runc", True, True, False)
        async def create(self, spec: SandboxSpec) -> str:
            return "h"
        async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None: ...
        async def exec(self, handle_id: str, argv, *, command_id: str, timeout_sec: float, no_change_timeout_sec=None):
            return ExecResult(command_id, 0, "", "", 1, None, False)
        async def copy_out(self, handle_id: str, paths):
            return b"", {}
        async def destroy(self, handle_id: str) -> bool:
            return True

    spec = SandboxSpec("r", "e", "verifier", "runc", "no-network", 1, 1024 * 1024)
    verifier = VerifierBundle("task-regrade", {"verifier/test.sh": b"ok"}, required_inputs=("patch.diff",))
    with pytest.raises(RegradeError, match="incomplete"):
        asyncio.run(
            regrade_from_manifest(
                source_manifest=manifest,
                source_artifacts_dir=art_dir,
                verifier_bundle=verifier,
                backend=_NoopBackend(),
                verifier_spec=spec,
                task_id="task-regrade",
                execution_id="ex-1",
                source_completed=False,
            )
        )
    bad_verifier = VerifierBundle("task-regrade", {"verifier/test.sh": b"ok"}, required_inputs=("missing.diff",))
    with pytest.raises(RegradeError, match="missing.diff"):
        asyncio.run(
            regrade_from_manifest(
                source_manifest=manifest,
                source_artifacts_dir=art_dir,
                verifier_bundle=bad_verifier,
                backend=_NoopBackend(),
                verifier_spec=spec,
                task_id="task-regrade",
                execution_id="ex-2",
            )
        )
