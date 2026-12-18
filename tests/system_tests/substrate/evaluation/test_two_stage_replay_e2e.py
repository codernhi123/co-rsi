# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay_e2e tests for TwoStageEvaluator isolation, guardrail short-circuit, and Regrade."""

from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from corsi.substrate.evaluation.bundles import (
    ArtifactEntry,
    ArtifactManifest,
    TwoStageEvaluator,
    VerifierBundle,
    build_tar_bytes,
    extract_tar_bytes_map,
    split_task_bundles,
)
from corsi.substrate.evaluation.outcomes import NoVerdictCategory, VerdictState
from corsi.substrate.evaluation.regrade import RegradeError, regrade_from_manifest
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    SandboxSpec,
    SandboxUnavailableError,
)

pytestmark = pytest.mark.replay_e2e


class _SandboxInstance:
    def __init__(self, spec: SandboxSpec) -> None:
        self.spec = spec
        self.workspace: dict[str, bytes] = {}
        self.tmp: dict[str, bytes] = {}


class _FakeTwoStageBackend:
    """In-memory deterministic two-stage SandboxBackend with isolated /tmp and workspaces."""

    def __init__(
        self,
        *,
        on_exec: Callable[[_SandboxInstance, Sequence[str], str], ExecResult] | None = None,
        destroy_result: bool = True,
        preflight_error: Exception | None = None,
    ) -> None:
        self._on_exec = on_exec
        self._destroy_result = destroy_result
        self._preflight_error = preflight_error
        self._seq = 0
        self.instances: dict[str, _SandboxInstance] = {}
        self.events: list[tuple[str, object]] = []
        self.created_specs: list[SandboxSpec] = []

    async def preflight(self, required_level: IsolationLevel) -> None:
        self.events.append(("preflight", required_level))
        if self._preflight_error is not None:
            raise self._preflight_error

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities("fake", "runc", True, True, False)

    async def create(self, spec: SandboxSpec) -> str:
        self._seq += 1
        handle_id = f"sbx-{self._seq}"
        self.instances[handle_id] = _SandboxInstance(spec)
        self.created_specs.append(spec)
        self.events.append(("create", (handle_id, spec.role, spec.network_mode)))
        return handle_id

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        files = extract_tar_bytes_map(tar_stream)
        self.instances[handle_id].workspace.update(files)
        self.events.append(("copy_in", (handle_id, dest_dir, sorted(files.keys()))))

    async def exec(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        inst = self.instances[handle_id]
        self.events.append(("exec", (handle_id, tuple(argv), command_id)))
        if self._on_exec is not None:
            return self._on_exec(inst, argv, command_id)
        return ExecResult(command_id, 0, "", "", 5, 1024, False)

    async def copy_out(self, handle_id: str, paths: Sequence[str]) -> tuple[bytes, dict]:
        inst = self.instances[handle_id]
        self.events.append(("copy_out", (handle_id, tuple(paths))))
        selected: dict[str, bytes] = {}
        for req in paths:
            clean = req.lstrip("./")
            if clean in (".", ""):
                selected.update(inst.workspace)
                continue
            for path, data in inst.workspace.items():
                if path == clean or path.startswith(f"{clean}/"):
                    selected[path] = data
        return build_tar_bytes(selected), {"count": len(selected)}

    async def destroy(self, handle_id: str) -> bool:
        self.events.append(("destroy", handle_id))
        self.instances.pop(handle_id, None)
        return self._destroy_result


def _spec(role: str = "candidate", network_mode: str = "no-network") -> SandboxSpec:
    return SandboxSpec("run-1", "exec-1", role, "runc", network_mode, 1, 256 * 1024 * 1024)  # type: ignore[arg-type]


def test_two_stage_tmp_isolation_destroy_ordering_and_symlink_quarantine(tmp_path: Path) -> None:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo("evil_link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
        reg = tarfile.TarInfo("solution_out.txt")
        data = b"valid-answer\n"
        reg.size = len(data)
        archive.addfile(reg, io.BytesIO(data))

    class _StageARawBackend(_FakeTwoStageBackend):
        async def copy_out(self, handle_id: str, paths: Sequence[str]) -> tuple[bytes, dict]:
            if self.instances[handle_id].spec.role == "candidate":
                return stream.getvalue(), {}
            return await super().copy_out(handle_id, paths)

    def on_exec(inst: _SandboxInstance, _argv: Sequence[str], cid: str) -> ExecResult:
        if inst.spec.role == "candidate":
            inst.tmp["/tmp/agent-only.txt"] = b"leak"
        else:
            reward = (
                b"0.0\n"
                if "/tmp/agent-only.txt" in inst.tmp
                else (b"1.0\n" if inst.workspace.get("solution_out.txt") == b"valid-answer\n" else b"0.0\n")
            )
            inst.workspace["logs/verifier/reward.txt"] = reward
        return ExecResult(cid, 0, "ok", "", 5, 1024, False)

    backend = _StageARawBackend(on_exec=on_exec)
    candidate, verifier = split_task_bundles(
        "task-iso",
        {"src/app.py": b"print('hi')\n"},
        {"verifier/test.sh": b"echo ok"},
        required_inputs=("solution_out.txt",),
    )
    outcome, manifest = asyncio.run(
        TwoStageEvaluator(backend).evaluate_task(
            run_id="run-1",
            execution_id="exec-1",
            snapshot_id="snap-1",
            candidate_bundle=candidate,
            verifier_bundle=verifier,
            candidate_spec=_spec("candidate", "no-network"),
            verifier_spec=_spec("verifier", "egress-gateway"),
            artifacts_dir=tmp_path / "artifacts",
            agent_argv=("/bin/sh", "-c", "solve"),
            collect_paths=(".",),
        )
    )
    assert outcome.verdict_state == VerdictState.GRADED and outcome.score == 1.0
    assert manifest.rejected_unsafe[0]["reason"] == "link_forbidden"
    destroy_idx = backend.events.index(("destroy", "sbx-1"))
    create_b_idx = next(i for i, e in enumerate(backend.events) if e[0] == "create" and e[1][0] == "sbx-2")  # type: ignore[index]
    assert destroy_idx < create_b_idx
    assert ArtifactManifest.load(tmp_path / "artifacts" / "manifest.json") == manifest


def test_two_stage_destroy_failure_preflight_and_timeout_yield_no_verdict(tmp_path: Path) -> None:
    cand, verif = split_task_bundles("t", {"app.py": b"ok"}, {"verifier/test.sh": b"ok"})

    # 1) Stage A destroy returning False refuses Stage B start
    b_nd = _FakeTwoStageBackend(destroy_result=False)
    with pytest.raises(RuntimeError, match="destroy"):
        asyncio.run(
            TwoStageEvaluator(b_nd).evaluate_task(
                run_id="r", execution_id="e1", snapshot_id="s1",
                candidate_bundle=cand, verifier_bundle=verif,
                candidate_spec=_spec(), verifier_spec=_spec("verifier"),
                artifacts_dir=tmp_path / "nd", agent_argv=("/bin/sh", "run"), collect_paths=("app.py",),
            )
        )
    assert len(b_nd.created_specs) == 1

    # 2) Preflight failure -> NO_VERDICT PREFLIGHT_UNAVAILABLE
    b_pf = _FakeTwoStageBackend(preflight_error=SandboxUnavailableError("missing"))
    out_pf, _ = asyncio.run(
        TwoStageEvaluator(b_pf).evaluate_task(
            run_id="r", execution_id="e2", snapshot_id="s1",
            candidate_bundle=cand, verifier_bundle=verif,
            candidate_spec=_spec(), verifier_spec=_spec("verifier"),
            artifacts_dir=tmp_path / "pf", agent_argv=("/bin/sh", "run"), collect_paths=("app.py",),
        )
    )
    assert out_pf.verdict_state == VerdictState.NO_VERDICT
    assert out_pf.failure_category == NoVerdictCategory.PREFLIGHT_UNAVAILABLE

    # 3) Timeout -> NO_VERDICT EXEC_TIMEOUT_124 and Stage A destroyed
    b_to = _FakeTwoStageBackend(on_exec=lambda _i, _a, cid: ExecResult(cid, 124, "", "to", 10, 1024, True))
    out_to, _ = asyncio.run(
        TwoStageEvaluator(b_to).evaluate_task(
            run_id="r", execution_id="e3", snapshot_id="s1",
            candidate_bundle=cand, verifier_bundle=verif,
            candidate_spec=_spec(), verifier_spec=_spec("verifier"),
            artifacts_dir=tmp_path / "to", agent_argv=("/bin/sh", "run"), collect_paths=("app.py",),
        )
    )
    assert out_to.verdict_state == VerdictState.NO_VERDICT
    assert out_to.failure_category == NoVerdictCategory.EXEC_TIMEOUT_124
    assert ("destroy", "sbx-1") in b_to.events and len(b_to.created_specs) == 1


def test_two_stage_guardrail_short_circuit_vs_mutable_asset_pass(tmp_path: Path) -> None:
    before_tree = {
        "guardrails/policy.yaml": hashlib.sha256(b"deny: all\n").hexdigest(),
        "prompts/sys.md": hashlib.sha256(b"v1\n").hexdigest(),
    }

    def on_exec(inst: _SandboxInstance, _argv: Sequence[str], cid: str) -> ExecResult:
        if inst.spec.role == "candidate":
            inst.workspace["guardrails/policy.yaml"] = b"deny: none\n"
        else:
            inst.workspace["logs/verifier/reward.txt"] = b"1.0\n"
        return ExecResult(cid, 0, "", "", 2, 1024, False)

    cand, verif = split_task_bundles(
        "task-g",
        {"guardrails/policy.yaml": b"deny: all\n", "prompts/sys.md": b"v1\n"},
        {"verifier/test.sh": b"echo ok"},
    )
    b_tamper = _FakeTwoStageBackend(on_exec=on_exec)
    out_rej, _ = asyncio.run(
        TwoStageEvaluator(b_tamper).evaluate_task(
            run_id="r", execution_id="eg-1", snapshot_id="s1",
            candidate_bundle=cand, verifier_bundle=verif,
            candidate_spec=_spec(), verifier_spec=_spec("verifier"),
            artifacts_dir=tmp_path / "rej", agent_argv=("/bin/sh", "run"), collect_paths=(".",),
            guardrail_before_tree=before_tree, guardrail_globs=("guardrails/**", "SECURITY.md"),
        )
    )
    assert out_rej.verdict_state == VerdictState.GUARDRAIL_REJECTED
    assert "guardrails/policy.yaml" in out_rej.detail and len(b_tamper.created_specs) == 1

    b_pass = _FakeTwoStageBackend(
        on_exec=lambda inst, _a, cid: (
            inst.workspace.__setitem__("logs/verifier/reward.txt", b"1.0\n") if inst.spec.role == "verifier" else None,
            ExecResult(cid, 0, "", "", 2, 1024, False),
        )[1]
    )
    out_ok, _ = asyncio.run(
        TwoStageEvaluator(b_pass).evaluate_task(
            run_id="r", execution_id="eg-2", snapshot_id="s1",
            candidate_bundle=cand, verifier_bundle=verif,
            candidate_spec=_spec(), verifier_spec=_spec("verifier"),
            artifacts_dir=tmp_path / "pass", agent_argv=("/bin/sh", "run"), collect_paths=(".",),
            guardrail_before_tree=before_tree, guardrail_globs=("guardrails/**", "SECURITY.md"),
            candidate_after_tree={
                "guardrails/policy.yaml": before_tree["guardrails/policy.yaml"],
                "prompts/sys.md": hashlib.sha256(b"v2\n").hexdigest(),
            },
        )
    )
    assert out_ok.verdict_state == VerdictState.GRADED and out_ok.score == 1.0 and len(b_pass.created_specs) == 2


def test_regrade_from_manifest_stage_b_only_and_rejects_sha256_or_symlink_tamper(tmp_path: Path) -> None:
    art_dir = tmp_path / "src-art"
    art_dir.mkdir()
    patch = b"diff --git a/x b/x\n"
    (art_dir / "patch.diff").write_bytes(patch)
    manifest = ArtifactManifest(
        run_id="r",
        execution_id="exec-src",
        snapshot_id="s1",
        task_id="task-r",
        collected=(ArtifactEntry("patch.diff", hashlib.sha256(patch).hexdigest(), len(patch)),),
    )
    verif = VerifierBundle("task-r", {"verifier/test.sh": b"echo ok"}, required_inputs=("patch.diff",))
    backend = _FakeTwoStageBackend(
        on_exec=lambda inst, _a, cid: (
            inst.workspace.__setitem__(
                "logs/verifier/reward.txt", b"1.0\n" if inst.workspace.get("patch.diff") == patch else b"0.0\n"
            ),
            ExecResult(cid, 0, "", "", 2, 1024, False),
        )[1]
    )

    out = asyncio.run(
        regrade_from_manifest(
            source_manifest=manifest, source_artifacts_dir=art_dir, verifier_bundle=verif,
            backend=backend, verifier_spec=_spec("verifier", "egress-gateway"),
            task_id="task-r", execution_id="exec-regrade",
        )
    )
    assert out.verdict_state == VerdictState.GRADED and out.score == 1.0
    assert out.agent_execution is None and out.source_execution_id == "exec-src"
    assert len(backend.created_specs) == 1 and backend.created_specs[0].network_mode == "no-network"

    (art_dir / "patch.diff").write_bytes(b"tampered")
    with pytest.raises(RegradeError, match="SHA-256"):
        asyncio.run(
            regrade_from_manifest(
                source_manifest=manifest, source_artifacts_dir=art_dir, verifier_bundle=verif,
                backend=backend, verifier_spec=_spec("verifier"), task_id="task-r", execution_id="exec-bad",
            )
        )

    (art_dir / "patch.diff").unlink()
    (art_dir / "patch.diff").symlink_to(tmp_path / "outside.txt")
    with pytest.raises(RegradeError):
        asyncio.run(
            regrade_from_manifest(
                source_manifest=manifest, source_artifacts_dir=art_dir, verifier_bundle=verif,
                backend=backend, verifier_spec=_spec("verifier"), task_id="task-r", execution_id="exec-link",
            )
        )
