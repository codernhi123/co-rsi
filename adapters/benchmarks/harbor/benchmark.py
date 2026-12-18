# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Clean Harbor benchmark adapter: prepare execution_input & grade Stage B offline."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import tarfile
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.contracts.benchmark import (
    AdapterError,
    Task,
    execution_spec,
    metric,
    observed_tokens,
    prepared_benchmark,
    validate_execution_input,
)
from corsi.contracts.external_score import validate_score_receipt
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.evaluation.bundles import ArtifactManifest, enforce_stage_b_spec
from corsi.substrate.evaluation.outcomes import EvaluationOutcome, VerdictState
from corsi.substrate.evaluation.regrade import load_verified_manifest_artifacts
from corsi.substrate.sandbox.backends.protocol import (
    IsolationLevel,
    NetworkMode,
    SandboxBackend,
    SnapshotCapable,
)
from corsi.substrate.sandbox.backends.registry import create_backend
from corsi.substrate.sandbox.control.session import active_sandbox_session
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map,
    pack_relative_tar,
    relative_path,
    sanitize_copy_out_tar,
)
from corsi.substrate.storage.workspace_manager import read_regular_file
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

from .data import pack_task, resolve_tasks, unpack_task, validate_dataset_ref, validate_registry_url
from .image_builder import DockerCliImageBuilder, EnvironmentImageResolver
from .loader import HarborTaskLoader, HarborTaskPackage, HarborTaskValidationError
from .runner import (
    HarborExecutionReport,
    HarborRunOptions,
    HarborTaskRunner,
    HarborVerificationMode,
    run_harbor_stage_b_from_snapshot,
    run_harbor_stage_b_offline,
)
from .scoring import select_reward

_LOG = logging.getLogger(__name__)
_SPLITS = ("train", "val", "test")
_ALLOWED_ISOLATION_LEVELS: tuple[IsolationLevel, ...] = ("os_light", "runc", "runsc", "microvm")
_ALLOWED_VERIFICATION_MODES: tuple[HarborVerificationMode, ...] = ("auto", "snapshot", "two_stage")
HARBOR_EXECUTION_SPEC: dict[str, dict[str, str]] = {
    "workspace": {"kind": "sandbox_image"},
    "result": {"kind": "sandbox_artifacts"},
}


def _validate_posix_dir(value: Any, name: str) -> str:
    raw = text(value, name)
    posix = PurePosixPath(raw)
    if not posix.is_absolute() or ".." in posix.parts or "\x00" in raw:
        raise ValueError(f"{name} must be a canonical absolute POSIX path, got {value!r}")
    return posix.as_posix()


def _redact_stage_a_feedback(stage_a: Any, secrets: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(stage_a, Mapping):
        return None
    feedback: dict[str, Any] = {}
    for key in ("exit_code", "timed_out", "duration_ms", "handoff_mode"):
        if key in stage_a:
            feedback[f"agent_{key}"] = stage_a[key]
    for src_key, dst_key in (("stdout", "agent_stdout"), ("stderr", "agent_stderr")):
        val = stage_a.get(src_key)
        if isinstance(val, str):
            feedback[dst_key] = redact_text(val, secrets)[:4000]
    return feedback


def _redact_verifier_feedback(exec_b: Any, secrets: tuple[str, ...]) -> dict[str, Any]:
    if exec_b is None:
        return {}
    return {
        "verifier_exit_code": exec_b.exit_code,
        "verifier_timed_out": exec_b.timed_out,
        "verifier_stdout": redact_text(exec_b.stdout or "", secrets)[:4000],
        "verifier_stderr": redact_text(exec_b.stderr or "", secrets)[:4000],
    }


async def _run_stage_b_snapshot_with_cleanup(
    *,
    backend: SandboxBackend,
    snapshot_ref: str,
    stage_b_spec: Any,
    verifier_bundle: Any,
    task_id: str,
    execution_id: str,
    source_execution_id: str,
    verifier_timeout_sec: float,
    verifier_dest_dir: str,
    reward_key: str | None,
) -> tuple[EvaluationOutcome, dict[str, float], Any]:
    outcome, rewards, exec_b = await run_harbor_stage_b_from_snapshot(
        backend=backend,
        snapshot_ref=snapshot_ref,
        verifier_spec=stage_b_spec,
        verifier_bundle=verifier_bundle,
        task_id=task_id,
        execution_id=execution_id,
        source_execution_id=source_execution_id,
        agent_execution="executed",
        verifier_timeout_sec=verifier_timeout_sec,
        verifier_dest_dir=verifier_dest_dir,
        reward_key=reward_key,
    )
    if outcome.verdict_state != VerdictState.NO_VERDICT and isinstance(backend, SnapshotCapable):
        try:
            await backend.delete_snapshot(snapshot_ref)
        except Exception as exc:
            _LOG.warning("Failed deleting Stage A snapshot %s after grading: %s", snapshot_ref, exc)
    return outcome, rewards, exec_b


class HarborBenchmark:
    """Clean Harbor adapter preparing frozen task bundles and performing offline Stage B grading."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 600
    grader_id = "harbor:clean-v2"
    metrics = {
        "reward": metric(
            "Reward",
            "Mean selected Harbor verifier reward",
            failure_score=0,
            unit="reward",
            format="number",
        ),
        "tokens": observed_tokens(),
    }

    @classmethod
    def resolve_config(cls, config: dict[str, Any], *, base_dir: Path) -> dict[str, Any]:
        """Validate Harbor benchmark config and normalize local dataset paths."""
        options = fields(
            config,
            dict(
                dataset=None,
                path=None,
                names=[],
                counts=None,
                reward_key=None,
                seed=None,
                registry_url=None,
                exec_timeout=120,
                override_cpus=None,
                override_memory_mb=None,
                isolation_level="runc",
                image=None,
                build_images=False,
                sandbox_backend="docker",
                sandbox_options={},
                verifier_dest_dir="/workspace",
                verification_mode="auto",
            ),
        )
        raw_path = options.get("path")
        raw_dataset = options.get("dataset")
        if (raw_path is None) == (raw_dataset is None):
            raise ValueError("Specify exactly one Harbor dataset or path")
        if raw_path is not None:
            options["path"] = str((Path(base_dir) / text(raw_path, "path")).resolve())
        else:
            validate_dataset_ref(text(raw_dataset, "dataset"))

        names = options.get("names")
        if (
            not isinstance(names, list)
            or any(not isinstance(name, str) or not name.strip() for name in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError("Harbor names must be a list of unique task names")

        raw_counts = options.get("counts")
        counts = fields({"test": len(names) or 1} if raw_counts is None else raw_counts, dict.fromkeys(_SPLITS, 0))
        total = sum(integer(counts.get(split, 0), split, 0) for split in _SPLITS)
        if not total or (names and len(names) != total):
            raise ValueError("Harbor counts must select tasks and match names when specified")
        options["counts"] = counts

        if options.get("reward_key") is not None:
            text(options["reward_key"], "reward_key")
        if options.get("seed") is not None:
            integer(options["seed"], "seed", 0)
        if options.get("registry_url") is not None:
            validate_registry_url(options["registry_url"])
        integer(options.get("exec_timeout"), "exec_timeout", 1)
        if options.get("override_cpus") is not None:
            number(options["override_cpus"], "override_cpus", 0)
        if options.get("override_memory_mb") is not None:
            integer(options["override_memory_mb"], "override_memory_mb", 128)
        isolation_level = options.get("isolation_level", "runc")
        if isolation_level not in _ALLOWED_ISOLATION_LEVELS:
            raise ValueError(f"Harbor isolation_level must be one of {_ALLOWED_ISOLATION_LEVELS}")
        if options.get("image") is not None:
            text(options["image"], "image")
        if not isinstance(options.get("build_images", False), bool):
            raise ValueError("Harbor build_images must be a boolean")
        options["sandbox_backend"] = text(options.get("sandbox_backend"), "sandbox_backend")
        raw_sb_opts = options.get("sandbox_options")
        if not isinstance(raw_sb_opts, Mapping):
            raise ValueError("Harbor sandbox_options must be a mapping")
        options["sandbox_options"] = dict(raw_sb_opts)
        options["verifier_dest_dir"] = _validate_posix_dir(options.get("verifier_dest_dir"), "verifier_dest_dir")
        verification_mode = options.get("verification_mode", "auto")
        if verification_mode not in _ALLOWED_VERIFICATION_MODES:
            raise ValueError(f"Harbor verification_mode must be one of {_ALLOWED_VERIFICATION_MODES}")
        return options

    @staticmethod
    def input_resources(config: dict[str, Any]) -> list[dict[str, str]]:
        """Declare local directory resources required during benchmark preparation."""
        path = config.get("path")
        if path:
            return [dict(field="path", path=str(path), kind="directory")]
        return []

    @classmethod
    def prepare(
        cls,
        config: dict[str, Any],
        context: Any,
        *,
        image_resolver: EnvironmentImageResolver | None = None,
    ) -> dict[str, Any]:
        """Select, pack, statically validate, freeze images, and emit sandbox_image execution_input."""
        counts = config.get("counts") or {}
        splits = [split for split in _SPLITS for _ in range(int(counts.get(split, 0)))]
        target = config.get("path") or config.get("dataset")
        paths = resolve_tasks(
            str(target),
            limit=len(splits),
            names=list(config.get("names") or ()),
            seed=config.get("seed"),
            registry_url=config.get("registry_url"),
        )
        if len(paths) != len(splits):
            raise ValueError("Not enough Harbor tasks for requested counts")

        active_resolver: EnvironmentImageResolver | None = image_resolver
        if active_resolver is None and config.get("build_images"):
            active_resolver = DockerCliImageBuilder()

        isolation_level: IsolationLevel = config.get("isolation_level", "runc")
        raw_cpus = config.get("override_cpus")
        cpu_cores = max(1, int(math.ceil(float(raw_cpus)))) if raw_cpus is not None else 1
        raw_mem_mb = config.get("override_memory_mb")
        memory_mb = int(raw_mem_mb) if raw_mem_mb is not None else 512

        tasks: list[Task] = []
        packages: dict[str, dict[str, str]] = {}
        public_artifacts: list[dict[str, str]] = []
        images: dict[str, str] = {}
        for path, split in zip(paths, splits, strict=True):
            name = path.name
            if name in packages or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name):
                raise ValueError("Invalid or duplicate Harbor task name")
            data = pack_task(path)
            with tempfile.TemporaryDirectory(prefix="harbor-prep-") as tmp_dir:
                frozen = Path(tmp_dir) / name
                unpack_task(data, frozen)
                try:
                    pkg = HarborTaskLoader.load(frozen, task_id=name)
                except HarborTaskValidationError as exc:
                    raise ValueError(f"Harbor static validation failed for {name}: {exc}") from exc
                prompt = text(pkg.instruction, "instruction")
                declared_image = config.get("image") or pkg.environment_image
                resolved_image = (
                    active_resolver.resolve_image(frozen, declared_image, task_id=name)
                    if active_resolver is not None
                    else declared_image
                )
                if not isinstance(resolved_image, str) or not resolved_image.strip():
                    raise ValueError(
                        f"Harbor task {name!r} has no frozen environment image; "
                        "set environment image or enable build_images=True"
                    )
                images[name] = resolved_image.strip()
                pub_ref: dict[str, str] | None = None
                if pkg.candidate_bundle.files:
                    pub_ref = context.write_bytes(
                        f"public/harbor/{name}-public.tar",
                        pack_relative_tar(pkg.candidate_bundle.files),
                    )
                    public_artifacts.append(pub_ref)

            ref = context.write_bytes(f"private/harbor/{name}.tar", data)
            packages[name] = ref
            workspace_input: dict[str, Any] = {
                "image": images[name],
                "working_dir": "/workspace",
                "resources": {
                    "cpu_cores": cpu_cores,
                    "memory_mb": memory_mb,
                    "isolation_level": isolation_level,
                },
            }
            if pub_ref is not None:
                workspace_input["public_bundle"] = pub_ref
            execution_input = {"workspace": workspace_input}
            validate_execution_input(HARBOR_EXECUTION_SPEC, execution_input)
            tasks.append(Task(name, ref["sha256"], split, {"prompt": prompt}, execution_input=execution_input))

        settings = dict(
            reward_key=config.get("reward_key"),
            exec_timeout=config.get("exec_timeout", 120),
            override_cpus=config.get("override_cpus"),
            override_memory_mb=config.get("override_memory_mb"),
            isolation_level=isolation_level,
            image=config.get("image"),
            build_images=bool(config.get("build_images", False)),
            sandbox_backend=config.get("sandbox_backend", "docker"),
            sandbox_options=dict(config.get("sandbox_options") or {}),
            verifier_dest_dir=config.get("verifier_dest_dir", "/workspace"),
            verification_mode=config.get("verification_mode", "auto"),
            images=images,
        )
        grading = dict(packages=packages, settings=settings)
        identity = [cls.grader_id, grading, [task.to_record() for task in tasks]]
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=public_artifacts,
            private_artifacts=list(packages.values()),
            grader_id=cls.grader_id,
            runtime_id=digest(encode(identity)),
            metrics=cls.metrics,
            primary_metric="reward",
            execution=HARBOR_EXECUTION_SPEC,
            grading=grading,
        )

    @classmethod
    def create(cls, prepared: dict[str, Any], context: Any) -> HarborBenchmark:
        """Instantiate HarborBenchmark after verifying immutable conditions and artifacts."""
        conditions = prepared.get("conditions") or {}
        grading = conditions.get("grading") or {}
        packages = grading.get("packages") or {}
        mismatch = (
            conditions.get("grader_id") != cls.grader_id
            or conditions.get("metrics") != cls.metrics
            or execution_spec(conditions.get("execution", {})) != HARBOR_EXECUTION_SPEC
        )
        if mismatch or any(ref not in prepared.get("private_artifacts", []) for ref in packages.values()):
            raise ValueError("Harbor grading conditions changed")
        return cls(context, grading, str(conditions.get("runtime_id", "")))

    def __init__(self, context: Any, grading: dict[str, Any], runtime_id: str = "") -> None:
        self.context = context
        self.grading = grading
        self.runtime_id = runtime_id

    def _package_ref(self, task: Task) -> dict[str, str]:
        packages = self.grading.get("packages") or {}
        ref = packages.get(task.task_id)
        if not isinstance(ref, dict) or task.content_id != ref.get("sha256"):
            raise AdapterError("Invalid Harbor task", fatal=True)
        return ref

    def load_task_package(self, task: Task, workspace_dir: Path) -> HarborTaskPackage:
        """Unpack a verified Harbor task archive into workspace_dir and load its bundles."""
        ref = self._package_ref(task)
        archive_bytes = self.context.read_artifact(ref)
        dest = workspace_dir / task.task_id
        unpack_task(archive_bytes, dest)
        return HarborTaskLoader.load(dest, task_id=task.task_id)

    def _resource_limits(self, task_id: str | None = None) -> tuple[IsolationLevel, int, int, str | None]:
        settings = self.grading.get("settings") or {}
        isolation_level: IsolationLevel = settings.get("isolation_level", "runc")
        raw_cpus = settings.get("override_cpus")
        cpu_cores = max(1, int(math.ceil(float(raw_cpus)))) if raw_cpus is not None else 1
        raw_mem_mb = settings.get("override_memory_mb")
        memory_bytes = int(raw_mem_mb) * 1024 * 1024 if raw_mem_mb is not None else 512 * 1024 * 1024
        images = settings.get("images") or {}
        image_override = images.get(task_id) if task_id and isinstance(images, dict) else None
        if not image_override:
            image_override = settings.get("image")
        return isolation_level, cpu_cores, memory_bytes, image_override

    def _acquire_stage_b_backend(self, isolation_level: IsolationLevel) -> SandboxBackend:
        settings = self.grading.get("settings") or {}
        backend_name = str(settings.get("sandbox_backend") or "docker")
        backend_opts = dict(settings.get("sandbox_options") or {})
        session = active_sandbox_session()
        if session is not None and not backend_opts and session.backend_name == backend_name:
            return session.backend
        if backend_name == "docker" and "default_level" not in backend_opts and isolation_level in ("runc", "runsc"):
            backend_opts["default_level"] = isolation_level
        return create_backend(backend_name, **backend_opts)

    async def evaluate_task_report(
        self,
        task: Task,
        backend: SandboxBackend,
        run_options: HarborRunOptions,
        *,
        vault: Any = None,
        ledger: Any = None,
        prefer_run_isolation: bool = False,
    ) -> HarborExecutionReport:
        """Run standalone HarborTaskRunner over task for calibration or direct runner evaluation."""
        isolation_level, cpu_cores, memory_bytes, image_override = self._resource_limits(task.task_id)
        effective_isolation = run_options.isolation_level if prefer_run_isolation else isolation_level
        settings = self.grading.get("settings") or {}
        resolved_mode = run_options.verification_mode
        if resolved_mode == "auto" and settings.get("verification_mode") in _ALLOWED_VERIFICATION_MODES:
            resolved_mode = settings.get("verification_mode")
        resolved_options = HarborRunOptions(
            run_id=run_options.run_id,
            execution_id=run_options.execution_id,
            snapshot_id=run_options.snapshot_id,
            artifacts_dir=run_options.artifacts_dir,
            agent_argv=run_options.agent_argv,
            agent_files=run_options.agent_files,
            mounts=run_options.mounts,
            collect_paths=run_options.collect_paths,
            candidate_network_mode=run_options.candidate_network_mode,
            isolation_level=effective_isolation,
            image_override=run_options.image_override or image_override,
            cpu_quota_cores=cpu_cores,
            memory_limit_bytes=memory_bytes,
            candidate_timeout_sec=float(settings.get("exec_timeout", run_options.candidate_timeout_sec)),
            verifier_timeout_sec=float(run_options.verifier_timeout_sec or self.grading_timeout),
            candidate_dest_dir=run_options.candidate_dest_dir,
            verifier_dest_dir=run_options.verifier_dest_dir,
            verification_mode=resolved_mode,
            reward_key=run_options.reward_key or settings.get("reward_key"),
            task_split=task.split,
            allowed_domains=run_options.allowed_domains,
            secret_bindings=run_options.secret_bindings,
            max_calls=run_options.max_calls,
            allow_loopback_upstream=run_options.allow_loopback_upstream,
            wire_api=run_options.wire_api,
            upstream_base_url=run_options.upstream_base_url,
            upstream_api_key=run_options.upstream_api_key,
            upstream_model=run_options.upstream_model,
            egress_endpoint=run_options.egress_endpoint,
            egress_token=run_options.egress_token,
        )
        runner = HarborTaskRunner(backend, vault=vault, ledger=ledger)
        with tempfile.TemporaryDirectory(prefix="harbor-eval-") as tmp_dir:
            pkg = self.load_task_package(task, Path(tmp_dir))
            return await runner.evaluate(pkg, resolved_options)

    async def evaluate_in_sandbox(
        self,
        task: Task,
        backend: SandboxBackend,
        *,
        agent_argv: Sequence[str],
        run_id: str,
        execution_id: str,
        snapshot_id: str,
        artifacts_dir: Path,
        collect_paths: Sequence[str] = (".",),
        candidate_network_mode: NetworkMode = "no-network",
        egress_endpoint: str | None = None,
        egress_token: str | None = None,
        allowed_domains: Sequence[str] = (),
        candidate_dest_dir: str = "/workspace",
        verifier_dest_dir: str = "/workspace",
        verification_mode: HarborVerificationMode = "auto",
        agent_files: dict[str, bytes] | None = None,
        vault: Any = None,
        ledger: Any = None,
    ) -> tuple[EvaluationOutcome, ArtifactManifest]:
        """Run isolated Stage A candidate + capability-selected offline Stage B verifier."""
        options = HarborRunOptions(
            run_id=run_id,
            execution_id=execution_id,
            snapshot_id=snapshot_id,
            artifacts_dir=artifacts_dir,
            agent_argv=agent_argv,
            agent_files=agent_files or {},
            collect_paths=collect_paths,
            candidate_network_mode=candidate_network_mode,
            candidate_dest_dir=candidate_dest_dir,
            verifier_dest_dir=verifier_dest_dir,
            verification_mode=verification_mode,
            egress_endpoint=egress_endpoint,
            egress_token=egress_token,
            allowed_domains=allowed_domains,
            task_split=task.split,
        )
        report = await self.evaluate_task_report(task, backend, options, vault=vault, ledger=ledger)
        return report.outcome, report.manifest

    async def calibrate_oracle(
        self,
        task: Task,
        backend: SandboxBackend,
        *,
        run_id: str = "oracle-calibration",
        execution_id: str = "oracle-1",
        snapshot_id: str = "oracle-snapshot",
        artifacts_dir: Path | None = None,
        collect_paths: Sequence[str] = (".",),
    ) -> tuple[EvaluationOutcome, ArtifactManifest]:
        """Run the task's solution/solve.sh inside isolated Stage A + Stage B offline verification."""
        isolation_level, cpu_cores, memory_bytes, image_override = self._resource_limits(task.task_id)
        settings = self.grading.get("settings") or {}
        reward_key = settings.get("reward_key")
        with tempfile.TemporaryDirectory(prefix="harbor-oracle-") as tmp_dir:
            pkg = self.load_task_package(task, Path(tmp_dir))
            if pkg.solution_script is None:
                raise HarborTaskValidationError(f"Task {pkg.task_id!r} has no solution/solve.sh for oracle calibration")
            resolved_artifacts = artifacts_dir if artifacts_dir is not None else Path(tmp_dir) / "artifacts"
            options = HarborRunOptions(
                run_id=run_id,
                execution_id=execution_id,
                snapshot_id=snapshot_id,
                artifacts_dir=resolved_artifacts,
                agent_argv=("/bin/sh", "_oracle/solve.sh"),
                agent_files={"_oracle/solve.sh": pkg.solution_script},
                collect_paths=collect_paths,
                candidate_network_mode="no-network",
                candidate_role="oracle",
                isolation_level=isolation_level,
                image_override=image_override,
                cpu_quota_cores=cpu_cores,
                memory_limit_bytes=memory_bytes,
                candidate_timeout_sec=float(settings.get("exec_timeout", 120)),
                verifier_timeout_sec=float(self.grading_timeout),
                verification_mode="two_stage",
                reward_key=reward_key,
                task_split=task.split,
            )
            report = await HarborTaskRunner(backend).evaluate(pkg, options)
            return report.outcome, report.manifest

    async def regrade_task(
        self,
        task: Task,
        manifest_path: Path,
        backend: SandboxBackend,
        *,
        artifacts_dir: Path,
        run_id: str = "regrade",
        execution_id: str = "regrade-1",
        source_completed: bool = True,
        verifier_dest_dir: str = "/workspace",
    ) -> EvaluationOutcome:
        """Regrade a frozen Stage A ArtifactManifest offline in Stage B with zero model calls."""
        isolation_level, cpu_cores, memory_bytes, image_override = self._resource_limits(task.task_id)
        settings = self.grading.get("settings") or {}
        manifest = ArtifactManifest.load(manifest_path)
        with tempfile.TemporaryDirectory(prefix="harbor-regrade-") as tmp_dir:
            pkg = self.load_task_package(task, Path(tmp_dir))
            artifact_files = load_verified_manifest_artifacts(
                source_manifest=manifest,
                source_artifacts_dir=artifacts_dir,
                task_id=task.task_id,
                required_inputs=pkg.verifier_bundle.required_inputs,
                source_completed=source_completed,
            )
            _, stage_b_spec = HarborTaskLoader.build_stage_specs(
                pkg,
                run_id=run_id,
                execution_id=execution_id,
                isolation_level=isolation_level,
                image_override=image_override,
                cpu_quota_cores=cpu_cores,
                memory_limit_bytes=memory_bytes,
            )
            outcome, _, _ = await run_harbor_stage_b_offline(
                backend=backend,
                verifier_spec=stage_b_spec,
                verifier_bundle=pkg.verifier_bundle,
                artifact_files=artifact_files,
                task_id=task.task_id,
                execution_id=execution_id,
                source_execution_id=manifest.execution_id,
                agent_execution=None,
                verifier_timeout_sec=float(self.grading_timeout),
                verifier_dest_dir=verifier_dest_dir,
                reward_key=settings.get("reward_key"),
            )
            return outcome

    def _grade_outcome_payload(
        self,
        task: Task,
        snapshot_id: Any,
        outcome: Mapping[str, Any],
        *,
        rewards_map: Any = None,
        public_feedback: Any = None,
        extra_artifacts: Sequence[dict[str, str]] = (),
    ) -> dict[str, Any]:
        verdict_state = outcome.get("verdict_state")
        if verdict_state != VerdictState.GRADED.value or not outcome.get("has_verdict"):
            failure = outcome.get("failure_category") or verdict_state
            raise AdapterError(
                f"Harbor evaluation did not produce a GRADED verdict: {failure}",
                retryable=(verdict_state == VerdictState.NO_VERDICT.value),
                fatal=(verdict_state == VerdictState.GUARDRAIL_REJECTED.value),
                facts=dict(outcome),
            )
        reward = outcome.get("score")
        if isinstance(rewards_map, dict) and rewards_map:
            settings = self.grading.get("settings") or {}
            reward = select_reward(rewards_map, reward_key=settings.get("reward_key"))
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
            raise AdapterError(f"Invalid Harbor evaluation reward score: {reward!r}", fatal=True)
        scores = {"reward": float(reward)}
        audit = dict(
            task_id=task.task_id,
            content_id=task.content_id,
            snapshot_id=snapshot_id,
            repetition=task.repetition,
            conditions_id=self.runtime_id,
            scores=scores,
            execution_id=outcome.get("execution_id"),
        )
        evidence = [*extra_artifacts, self.context.write_artifact("harbor-grade.json", encode(audit))]
        graded: dict[str, Any] = dict(scores=scores, artifacts=evidence)
        if task.split == "train" and isinstance(public_feedback, dict):
            graded["public_feedback"] = public_feedback
        return graded

    def _unpack_and_verify_bundle(
        self,
        result: Mapping[str, Any],
        manifest: ArtifactManifest,
        required_inputs: Sequence[str],
    ) -> dict[str, bytes]:
        try:
            bundle_raw = self.context.read_execution_artifact(result, "sandbox_bundle")
            clean_tar, _ = sanitize_copy_out_tar(bundle_raw, collect_rejected=False)
            artifact_files = extract_tar_to_bytes_map(clean_tar)
        except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
            raise AdapterError(f"Invalid Harbor sandbox_bundle artifact: {exc}", fatal=True) from exc

        for entry in manifest.collected:
            rel_path = relative_path(entry.path)
            data = artifact_files.get(rel_path)
            if data is None or hashlib.sha256(data).hexdigest() != entry.sha256:
                raise AdapterError(f"Harbor sandbox_bundle digest mismatch for {rel_path!r}", fatal=True)

        missing_req = [req for req in required_inputs if relative_path(req) not in artifact_files]
        if missing_req:
            raise AdapterError(f"Missing required Stage A artifacts: {missing_req}", retryable=True)
        return artifact_files

    def _grade_sandbox_artifacts(
        self,
        task: Task,
        result: Mapping[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        snapshot_id = result.get("snapshot_id")
        try:
            manifest_raw = self.context.read_execution_artifact(result, "sandbox_manifest")
            manifest = ArtifactManifest.from_json(manifest_raw.decode("utf-8"))
        except (OSError, ValueError, KeyError) as exc:
            raise AdapterError(f"Invalid Harbor sandbox_manifest artifact: {exc}", fatal=True) from exc

        if (
            not snapshot_id
            or manifest.task_id != task.task_id
            or manifest.snapshot_id != snapshot_id
        ):
            raise AdapterError("Harbor sandbox_manifest identity mismatch", fatal=True)

        settings = self.grading.get("settings") or {}
        isolation_level, cpu_cores, memory_bytes, image_override = self._resource_limits(task.task_id)
        verifier_dest_dir = str(settings.get("verifier_dest_dir") or "/workspace")
        run_id = str(getattr(self.context, "run_id", "harbor-run"))
        execution_id = os.environ.get("CORSI_EXECUTION_ID") or f"harbor-grade-{uuid.uuid4().hex[:12]}"
        backend = self._acquire_stage_b_backend(isolation_level)

        with tempfile.TemporaryDirectory(prefix="harbor-stage-b-") as tmp_dir:
            pkg = self.load_task_package(task, Path(tmp_dir))
            _, raw_stage_b = HarborTaskLoader.build_stage_specs(
                pkg,
                run_id=run_id,
                execution_id=execution_id,
                isolation_level=isolation_level,
                image_override=image_override,
                cpu_quota_cores=cpu_cores,
                memory_limit_bytes=memory_bytes,
            )
            stage_b_spec = enforce_stage_b_spec(replace(raw_stage_b, working_dir=verifier_dest_dir))
            if manifest.handoff_mode == "snapshot":
                if not manifest.snapshot_ref or not isinstance(backend, SnapshotCapable):
                    raise AdapterError("Snapshot handoff requires SnapshotCapable backend and snapshot_ref", fatal=True)
                outcome, rewards, exec_b = asyncio.run(
                    _run_stage_b_snapshot_with_cleanup(
                        backend=backend,
                        snapshot_ref=manifest.snapshot_ref,
                        stage_b_spec=stage_b_spec,
                        verifier_bundle=pkg.verifier_bundle,
                        task_id=task.task_id,
                        execution_id=execution_id,
                        source_execution_id=manifest.execution_id,
                        verifier_timeout_sec=float(timeout),
                        verifier_dest_dir=verifier_dest_dir,
                        reward_key=settings.get("reward_key"),
                    )
                )
            else:
                artifact_files = self._unpack_and_verify_bundle(
                    result,
                    manifest,
                    pkg.verifier_bundle.required_inputs,
                )
                outcome, rewards, exec_b = asyncio.run(
                    run_harbor_stage_b_offline(
                        backend=backend,
                        verifier_spec=stage_b_spec,
                        verifier_bundle=pkg.verifier_bundle,
                        artifact_files=artifact_files,
                        task_id=task.task_id,
                        execution_id=execution_id,
                        source_execution_id=manifest.execution_id,
                        agent_execution="executed",
                        verifier_timeout_sec=float(timeout),
                        verifier_dest_dir=verifier_dest_dir,
                        reward_key=settings.get("reward_key"),
                    )
                )

        public_feedback: dict[str, Any] | None = None
        if task.split == "train":
            secrets = secrets_from()
            payload = result.get("payload")
            agent_fb = _redact_stage_a_feedback(
                payload.get("stage_a") if isinstance(payload, Mapping) else None,
                secrets,
            )
            verifier_fb = _redact_verifier_feedback(exec_b, secrets)
            combined = {**(agent_fb or {}), **verifier_fb}
            if combined:
                public_feedback = combined

        outcome_map = dict(
            execution_id=outcome.execution_id,
            verdict_state=outcome.verdict_state.value,
            has_verdict=outcome.has_verdict,
            score=outcome.score,
            failure_category=str(outcome.failure_category) if outcome.failure_category else None,
            detail=outcome.detail,
        )
        extra_artifact = self.context.write_artifact("harbor-manifest.json", manifest_raw)
        return self._grade_outcome_payload(
            task,
            snapshot_id,
            outcome_map,
            rewards_map=rewards,
            public_feedback=public_feedback,
            extra_artifacts=[extra_artifact],
        )

    def grade(self, task: Task, result: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """Grade Stage A sandbox_artifacts offline in Stage B, or validate external score receipts."""
        self._package_ref(task)
        if result.get("status") != "completed":
            raise AdapterError("Invalid Harbor execution status", fatal=True)

        named = result.get("result_artifacts")
        if isinstance(named, Mapping) and "sandbox_manifest" in named:
            return self._grade_sandbox_artifacts(task, result, timeout=timeout)

        if result.get("score_receipt") is not None:
            try:
                benchmark_metrics = {
                    k: v for k, v in self.metrics.items() if v.get("source") == "benchmark"
                }
                receipt = validate_score_receipt(
                    result.get("score_receipt"),
                    result,
                    result.get("artifacts", []),
                    conditions_id=self.runtime_id,
                    metrics=benchmark_metrics,
                )
                for reference in receipt.get("artifacts", ()):
                    raw = read_regular_file(
                        self.context.directory,
                        reference.get("path", ""),
                        error_cls=ValueError,
                    ).content
                    if digest(raw) != reference.get("sha256"):
                        raise ValueError("Harbor score receipt artifact digest changed")
            except (ValueError, OSError) as exc:
                raise AdapterError(f"Invalid Harbor score receipt: {exc}", fatal=True) from exc

            audit = dict(
                task_id=task.task_id,
                content_id=task.content_id,
                snapshot_id=result.get("snapshot_id"),
                repetition=task.repetition,
                conditions_id=receipt.get("conditions_id"),
                scores=receipt.get("scores"),
                artifacts=receipt.get("artifacts"),
            )
            evidence = [self.context.write_artifact("harbor-grade.json", encode(audit))]
            score: dict[str, Any] = dict(scores=receipt.get("scores"), artifacts=evidence)
            if task.split == "train" and isinstance(receipt.get("public_feedback"), dict):
                score["public_feedback"] = receipt.get("public_feedback")
            return score

        raise AdapterError(
            "Harbor grading requires sandbox_manifest or score_receipt",
            fatal=True,
        )
