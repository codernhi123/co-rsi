# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harbor task static validator, bundle splitter, and offline oracle calibration."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tomllib import TOMLDecodeError
from tomllib import loads as load_toml

import yaml

from corsi.substrate.evaluation.bundles import (
    ArtifactManifest,
    CandidateBundle,
    TwoStageEvaluator,
    VerifierBundle,
    split_task_bundles,
)
from corsi.substrate.evaluation.outcomes import EvaluationOutcome
from corsi.substrate.sandbox.backends.protocol import (
    ExecutionRole,
    IsolationLevel,
    NetworkMode,
    SandboxBackend,
    SandboxSpec,
)

_ONLINE_FETCH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("apt-get install", re.compile(r"\bapt-get\s+install\b")),
    ("npm install", re.compile(r"\bnpm\s+install\b")),
    ("curl", re.compile(r"\bcurl\s+")),
    ("wget", re.compile(r"\bwget\s+")),
    ("git clone", re.compile(r"\bgit\s+clone\b")),
)
_PIP_INSTALL_RE = re.compile(r"\b(?:uv\s+)?pip\s+install\b")
_COMPOSE_FILENAMES = ("docker-compose.yaml", "docker-compose.yml")


class HarborTaskValidationError(ValueError):
    """Raised when a Harbor task fails pre-load static security checks."""


def _join_shell_continuations(text: str) -> list[str]:
    joined: list[str] = []
    buffer = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not buffer and stripped.startswith("#"):
            continue
        if raw_line.rstrip().endswith("\\"):
            buffer += raw_line.rstrip()[:-1] + " "
            continue
        full_line = buffer + raw_line
        buffer = ""
        if full_line.strip().startswith("#"):
            continue
        joined.append(full_line)
    if buffer:
        joined.append(buffer)
    return joined


def _check_allow_internet(task_dir: Path) -> list[str]:
    violations: list[str] = []
    toml_path = task_dir / "task.toml"
    if not toml_path.is_file():
        return [f"check-allow-internet: missing {toml_path.name}"]

    try:
        data = load_toml(toml_path.read_text(encoding="utf-8"))
    except (TOMLDecodeError, OSError) as exc:
        return [f"check-allow-internet: failed to parse task.toml: {exc}"]

    if data.get("allow_internet") is True:
        violations.append("check-allow-internet: top-level allow_internet=true is forbidden")

    for section in ("verifier", "environment"):
        sec_data = data.get(section)
        if not isinstance(sec_data, dict):
            continue
        if sec_data.get("allow_internet") is True:
            violations.append(f"check-allow-internet: [{section}] allow_internet=true is forbidden")
        for key in ("network", "network_mode"):
            val = sec_data.get(key)
            if isinstance(val, str) and val.strip().lower() == "public":
                violations.append(f"check-allow-internet: [{section}] {key}='public' is forbidden")

    for key in ("network", "network_mode"):
        val = data.get(key)
        if isinstance(val, str) and val.strip().lower() == "public":
            violations.append(f"check-allow-internet: top-level {key}='public' is forbidden")

    return violations


def _check_verifier_tooling_baked(task_dir: Path) -> list[str]:
    violations: list[str] = []
    for subdir in ("tests", "verifier"):
        base = task_dir / subdir
        if not base.is_dir():
            continue
        for file_path in sorted(base.rglob("*")):
            if not file_path.is_file() or file_path.suffix not in (".sh", ".py"):
                continue
            rel = file_path.relative_to(task_dir).as_posix()
            text = file_path.read_text(encoding="utf-8", errors="replace")
            for line in _join_shell_continuations(text):
                if _PIP_INSTALL_RE.search(line):
                    has_offline = "--offline" in line or "--no-index" in line
                    if not has_offline:
                        violations.append(
                            f"check-verifier-tooling-baked: unbaked pip install without --offline/--no-index in {rel}"
                        )
                for label, pattern in _ONLINE_FETCH_PATTERNS:
                    if pattern.search(line):
                        violations.append(
                            f"check-verifier-tooling-baked: unbaked '{label}' in {rel}"
                        )
    return violations


def _is_host_bind_source(source: str) -> bool:
    stripped = source.strip()
    return stripped.startswith(("/", "./", "../", "~/"))


def _check_compose_volume(vol: object, compose_rel: str) -> list[str]:
    violations: list[str] = []
    if "docker.sock" in str(vol):
        violations.append(f"check-compose-host-binds: docker.sock mount forbidden in {compose_rel}")
        return violations
    if isinstance(vol, str):
        source = vol.split(":", 1)[0] if ":" in vol else ""
        if source and _is_host_bind_source(source):
            violations.append(f"check-compose-host-binds: host bind mount {vol!r} forbidden in {compose_rel}")
    elif isinstance(vol, dict):
        vol_type = str(vol.get("type", "")).strip().lower()
        source = str(vol.get("source", ""))
        if vol_type == "bind" or (source and _is_host_bind_source(source)):
            violations.append(f"check-compose-host-binds: host bind mount {vol!r} forbidden in {compose_rel}")
    return violations


def _check_compose_host_binds(task_dir: Path) -> list[str]:
    violations: list[str] = []
    compose_candidates = [task_dir / "environment" / name for name in _COMPOSE_FILENAMES]
    compose_candidates.extend(task_dir / name for name in _COMPOSE_FILENAMES)

    for compose_path in compose_candidates:
        if not compose_path.is_file():
            continue
        rel = compose_path.relative_to(task_dir).as_posix()
        try:
            data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError) as exc:
            violations.append(f"check-compose-host-binds: failed to parse {rel}: {exc}")
            continue
        if not isinstance(data, dict):
            continue
        if "docker.sock" in yaml.safe_dump(data):
            violations.append(f"check-compose-host-binds: docker.sock reference forbidden in {rel}")
        services = data.get("services")
        if not isinstance(services, dict):
            continue
        for service in services.values():
            if not isinstance(service, dict):
                continue
            volumes = service.get("volumes")
            if not isinstance(volumes, list):
                continue
            for vol in volumes:
                violations.extend(_check_compose_volume(vol, rel))
    return violations


def validate_harbor_task_static(task_dir: Path) -> list[str]:
    """Run all three Harbor pre-load static safety checks before creating any sandbox."""
    violations: list[str] = []
    violations.extend(_check_allow_internet(task_dir))
    violations.extend(_check_verifier_tooling_baked(task_dir))
    violations.extend(_check_compose_host_binds(task_dir))
    return violations


@dataclass(frozen=True)
class HarborTaskPackage:
    """Loaded and statically validated Harbor task with forced separate/no-network isolation."""

    task_id: str
    task_dir: Path
    metadata: dict[str, object]
    instruction: str
    isolation_mode: str
    network_mode: NetworkMode
    candidate_bundle: CandidateBundle
    verifier_bundle: VerifierBundle
    solution_script: bytes | None = None
    environment_image: str | None = None


def _collect_tree_bytes(base_dir: Path, *, root_dir: Path, exclude_names: set[str] = frozenset()) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    if not base_dir.is_dir():
        return files
    for path in sorted(base_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name in exclude_names:
            continue
        rel = path.relative_to(root_dir).as_posix()
        files[rel] = path.read_bytes()
    return files


def _verifier_shell_command(script_path: str, script_bytes: bytes) -> tuple[str, str]:
    first_line = script_bytes.splitlines()[0].decode("utf-8", errors="replace").strip() if script_bytes else ""
    if first_line.startswith("#!") and "bash" in first_line:
        return ("/bin/bash", script_path)
    return ("/bin/sh", script_path)


class HarborTaskLoader:
    """Loads Harbor tasks with pre-load validation, bundle splitting, and oracle calibration."""

    @staticmethod
    def load(task_dir: Path, *, task_id: str | None = None) -> HarborTaskPackage:
        """Validate a Harbor task directory statically and split into CandidateBundle + VerifierBundle."""
        violations = validate_harbor_task_static(task_dir)
        if violations:
            raise HarborTaskValidationError("; ".join(violations))

        metadata = load_toml((task_dir / "task.toml").read_text(encoding="utf-8"))
        resolved_task_id = task_id or str(metadata.get("task_id") or task_dir.name)
        instruction_path = task_dir / "instruction.md"
        instruction = instruction_path.read_text(encoding="utf-8") if instruction_path.is_file() else ""

        repo_files: dict[str, bytes] = {}
        repo_files.update(
            _collect_tree_bytes(
                task_dir / "environment",
                root_dir=task_dir,
                exclude_names=set(_COMPOSE_FILENAMES),
            )
        )
        repo_dir = task_dir / "repo"
        if repo_dir.is_dir():
            repo_files.update(_collect_tree_bytes(repo_dir, root_dir=repo_dir))

        verifier_files: dict[str, bytes] = {}
        verifier_files.update(_collect_tree_bytes(task_dir / "verifier", root_dir=task_dir))
        verifier_files.update(_collect_tree_bytes(task_dir / "tests", root_dir=task_dir))

        solution_path = task_dir / "solution" / "solve.sh"
        solution_script = solution_path.read_bytes() if solution_path.is_file() else None

        verifier_cfg = metadata.get("verifier")
        reward_path = "logs/verifier/reward.txt"
        if isinstance(verifier_cfg, dict):
            raw_reward_path = verifier_cfg.get("reward_path")
            if isinstance(raw_reward_path, str) and raw_reward_path.strip():
                reward_path = raw_reward_path

        env_cfg = metadata.get("environment")
        environment_image: str | None = None
        if isinstance(env_cfg, dict):
            raw_image = env_cfg.get("image") or env_cfg.get("docker_image")
            if isinstance(raw_image, str) and raw_image.strip():
                environment_image = raw_image.strip()

        if "verifier/test.sh" in verifier_files:
            grading_command: tuple[str, ...] = _verifier_shell_command(
                "verifier/test.sh",
                verifier_files["verifier/test.sh"],
            )
        elif "tests/test.sh" in verifier_files:
            grading_command = _verifier_shell_command("tests/test.sh", verifier_files["tests/test.sh"])
        else:
            grading_command = ("/bin/sh", "verifier/test.sh")

        candidate_bundle, verifier_bundle = split_task_bundles(
            resolved_task_id,
            repo_files,
            verifier_files,
            hidden_verifier_prefixes=("verifier/", "solution/", "tests/"),
            instruction=instruction,
            reward_path=reward_path,
            grading_command=grading_command,
        )

        # Force-override any legacy shared/public settings to isolated Stage A/B execution.
        return HarborTaskPackage(
            task_id=resolved_task_id,
            task_dir=task_dir,
            metadata=metadata,
            instruction=instruction,
            isolation_mode="separate",
            network_mode="no-network",
            candidate_bundle=candidate_bundle,
            verifier_bundle=verifier_bundle,
            solution_script=solution_script,
            environment_image=environment_image,
        )

    @staticmethod
    def build_stage_specs(
        task_package: HarborTaskPackage,
        *,
        run_id: str,
        execution_id: str,
        isolation_level: IsolationLevel = "runc",
        candidate_network_mode: NetworkMode = "no-network",
        candidate_role: ExecutionRole = "candidate",
        image_override: str | None = None,
        cpu_quota_cores: int = 1,
        memory_limit_bytes: int = 512 * 1024 * 1024,
        egress_endpoint: str | None = None,
        egress_token: str | None = None,
        allowed_domains: Sequence[str] = (),
    ) -> tuple[SandboxSpec, SandboxSpec]:
        """Build Stage A candidate/oracle and strictly offline Stage B verifier SandboxSpecs."""
        resolved_image = image_override or task_package.environment_image
        stage_a_spec = SandboxSpec(
            run_id=run_id,
            execution_id=execution_id,
            role=candidate_role,
            isolation_level=isolation_level,
            network_mode=candidate_network_mode,
            cpu_quota_cores=cpu_quota_cores,
            memory_limit_bytes=memory_limit_bytes,
            allowed_domains=tuple(allowed_domains),
            image=resolved_image,
            egress_endpoint=egress_endpoint,
            egress_token=egress_token,
        )
        stage_b_spec = SandboxSpec(
            run_id=run_id,
            execution_id=execution_id,
            role="verifier",
            isolation_level=isolation_level,
            network_mode="no-network",
            cpu_quota_cores=cpu_quota_cores,
            memory_limit_bytes=memory_limit_bytes,
            allowed_domains=(),
            image=resolved_image,
            egress_endpoint=None,
            egress_token=None,
        )
        return stage_a_spec, stage_b_spec

    async def run_oracle_calibration(
        self,
        task_package: HarborTaskPackage,
        backend: SandboxBackend,
        *,
        run_id: str = "oracle-calibration",
        execution_id: str = "oracle-1",
        snapshot_id: str = "oracle-snapshot",
        artifacts_dir: Path | None = None,
        isolation_level: IsolationLevel = "runc",
        candidate_spec: SandboxSpec | None = None,
        verifier_spec: SandboxSpec | None = None,
        collect_paths: Sequence[str] = (".",),
    ) -> tuple[EvaluationOutcome, ArtifactManifest]:
        """Run solution/solve.sh in Stage A + offline verifier in Stage B with zero model calls."""
        if task_package.solution_script is None:
            raise HarborTaskValidationError(
                f"Task {task_package.task_id!r} has no solution/solve.sh for oracle calibration"
            )

        oracle_files = dict(task_package.candidate_bundle.files)
        oracle_files["_oracle/solve.sh"] = task_package.solution_script
        oracle_candidate = CandidateBundle(
            task_id=task_package.task_id,
            files=oracle_files,
            instruction=task_package.instruction,
            public_tests=task_package.candidate_bundle.public_tests,
        )

        default_a_spec, default_b_spec = self.build_stage_specs(
            task_package,
            run_id=run_id,
            execution_id=execution_id,
            isolation_level=isolation_level,
            candidate_network_mode="no-network",
            candidate_role="oracle",
        )
        stage_a_spec = candidate_spec or default_a_spec
        stage_b_spec = verifier_spec or default_b_spec

        evaluator = TwoStageEvaluator(backend)
        if artifacts_dir is not None:
            return await evaluator.evaluate_task(
                run_id=run_id,
                execution_id=execution_id,
                snapshot_id=snapshot_id,
                candidate_bundle=oracle_candidate,
                verifier_bundle=task_package.verifier_bundle,
                candidate_spec=stage_a_spec,
                verifier_spec=stage_b_spec,
                artifacts_dir=artifacts_dir,
                agent_argv=("/bin/sh", "_oracle/solve.sh"),
                collect_paths=collect_paths,
            )

        with tempfile.TemporaryDirectory(prefix="harbor-oracle-") as tmp_dir:
            return await evaluator.evaluate_task(
                run_id=run_id,
                execution_id=execution_id,
                snapshot_id=snapshot_id,
                candidate_bundle=oracle_candidate,
                verifier_bundle=task_package.verifier_bundle,
                candidate_spec=stage_a_spec,
                verifier_spec=stage_b_spec,
                artifacts_dir=Path(tmp_dir),
                agent_argv=("/bin/sh", "_oracle/solve.sh"),
                collect_paths=collect_paths,
            )
