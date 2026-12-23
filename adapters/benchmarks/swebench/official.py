# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Invoke the SWE-bench 4.1.0 evaluator against a single pinned dataset row."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from corsi.substrate.process.environment import child_environment
from corsi.substrate.process.offline import OFFLINE_ENV, is_offline
from library.domains.swebench.identity import EVALUATOR_VERSION

from .dependencies import DEPENDENCY_REQUEST_TIMEOUT, dependency_loader
from .scoring import (
    DependencySetupError,
    OfflineDependencyError,
    ScoringError,
    prediction,
    score_report,
    scoring_identity,
)

SETUP_RETRY_DELAYS = (2, 5, 15)
DEPENDENCY_SETUP_ERROR_PREFIX = (f"{DependencySetupError.__module__}.{DependencySetupError.__qualname__}:").encode()
OFFLINE_DEPENDENCY_ERROR_PREFIX = f"{OfflineDependencyError.__module__}.{OfflineDependencyError.__qualname__}:".encode()


def _require_official_version():
    try:
        installed = version("swebench")
    except PackageNotFoundError:
        installed = None
    if installed != EVALUATOR_VERSION:
        raise ScoringError(f"Expected SWE-bench {EVALUATOR_VERSION}")


def prepare_dependencies(rows, *, offline, cancelled):
    """Freeze the dependency lookups made by the official environment script builder."""
    rows = tuple(rows)
    if not rows:
        return
    _require_official_version()
    from swebench.harness.test_spec.create_scripts import make_env_script_list

    with dependency_loader(offline=offline, prepare=True, cancelled=cancelled) as test_spec:
        for row in rows:
            if cancelled():
                raise InterruptedError("SWE-bench scoring dependency preparation cancelled")
            specs = test_spec.MAP_REPO_VERSION_TO_SPECS[row["repo"]][row["version"]]
            make_env_script_list(row, specs, "testbed")


def evaluator_id(local_images=None):
    base = f"swebench:{EVALUATOR_VERSION}"
    if local_images is None:
        return base
    profile = json.dumps(local_images, sort_keys=True).encode()
    return f"{base}:local-v1:{hashlib.sha256(profile).hexdigest()}"


def run_official_cli():
    """Reuse frozen dependencies and bound network fetches during test setup."""
    import runpy

    with dependency_loader(offline=is_offline(), timeout=DEPENDENCY_REQUEST_TIMEOUT):
        if sys.argv[1:2] == ["--local-images"]:
            from .local_images import run_local

            run_local(**json.loads(Path("local_images.json").read_bytes()))
            return
        runpy.run_module("swebench.harness.run_evaluation", run_name="__main__", alter_sys=True)


def _run_evaluation(command, directory, timeout):
    """Retry a dependency fetch only before the official scorer starts a test container."""
    deadline = time.monotonic() + timeout
    for delay in (*SETUP_RETRY_DELAYS, None):
        with (directory / "evaluator.stderr").open("w+b") as stderr:
            result = subprocess.run(
                command,
                cwd=directory,
                timeout=max(0, deadline - time.monotonic()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                env={**child_environment(), "PYTHONUTF8": "1", OFFLINE_ENV: "1" if is_offline() else "0"},
            )
            if result.returncode == 0:
                return
            size = stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, size - 16384))
            traceback = stderr.read().rstrip()
        last_line = traceback.rsplit(b"\n", 1)[-1]
        if last_line.startswith(OFFLINE_DEPENDENCY_ERROR_PREFIX):
            prefix_length = len(OFFLINE_DEPENDENCY_ERROR_PREFIX)
            hint = re.fullmatch(
                rb"Offline SWE-bench scoring dependency is missing"
                rb"(?:: [A-Za-z0-9_./-]+@[a-f0-9]{40}/[A-Za-z0-9_./-]+)?",
                last_line[prefix_length:].lstrip(),
            )
            message = hint[0].decode() if hint else "Offline SWE-bench scoring dependency is missing"
            raise OfflineDependencyError(message)
        failed_setup_fetch = (
            not (directory / "logs" / "run_evaluation").exists()
            and b"in make_test_spec" in traceback
            and (b"in get_requirements_by_commit" in traceback or b"in get_environment_yml_by_commit" in traceback)
            and (
                last_line.startswith(
                    (
                        DEPENDENCY_SETUP_ERROR_PREFIX,
                        b"requests.exceptions.ConnectionError:",
                        b"requests.exceptions.ConnectTimeout:",
                        b"requests.exceptions.ProxyError:",
                        b"requests.exceptions.ReadTimeout:",
                        # SWE-bench 4.1.0 maps non-200 responses to this lookup error.
                        b"ValueError: Could not find requirements.txt at paths ",
                        b"ValueError: Could not find environment.yml at paths ",
                    )
                )
                or (
                    last_line.startswith(b"requests.exceptions.SSLError:")
                    and b"SSLEOFError(" in last_line
                    and b"UNEXPECTED_EOF_WHILE_READING" in last_line
                )
            )
        )
        if not failed_setup_fetch:
            # Keep the exception class without archiving URLs, request headers, or test output.
            kind = re.match(rb"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?=:)", last_line)
            raise subprocess.CalledProcessError(result.returncode, command, stderr=kind[0].decode() if kind else None)
        if is_offline():
            raise OfflineDependencyError("Frozen SWE-bench dependencies could not prepare the scoring environment")
        if delay is None or time.monotonic() + delay >= deadline:
            raise DependencySetupError("SWE-bench dependency download failed during test setup")
        time.sleep(delay)


def evaluate_patch(row: dict, patch: str, *, timeout: float, local_images=None, image_id=None) -> dict:
    """Grade one patch and return the official report together with its score.

    The caller supplies a trusted private dataset row. Each invocation uses
    a fresh work directory and Docker run ID. An interrupted invocation can
    leave a Docker container behind and must be investigated before retrying.
    """
    _require_official_version()
    instance_id = row["instance_id"]
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", instance_id):
        raise ScoringError("Invalid SWE-bench instance ID")
    record = prediction(instance_id, patch)
    dataset = json.dumps([row], sort_keys=True, allow_nan=False).encode("utf-8")
    identity = scoring_identity(
        record,
        dataset_digest=hashlib.sha256(dataset).hexdigest(),
        evaluator_id=f"{evaluator_id(local_images)}:{image_id}" if local_images else evaluator_id(),
    )
    run_id = f"corsi-{identity[:16]}-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="corsi-swebench-") as working:
        directory = Path(working)
        (directory / "dataset.json").write_bytes(dataset)
        (directory / "predictions.json").write_text(json.dumps([record]), encoding="utf-8")
        command = [
            sys.executable,
            "-c",
            "from adapters.benchmarks.swebench.official import run_official_cli; run_official_cli()",
            "--dataset_name",
            "./dataset.json",
            "--predictions_path",
            "./predictions.json",
            "--run_id",
            run_id,
            "--max_workers",
            "1",
            "--cache_level",
            "instance",
            "--timeout",
            str(max(1, int(timeout))),
        ]
        if local_images is not None:
            options = dict(run_id=run_id, timeout=max(1, int(timeout) - 30), images=local_images, image_id=image_id)
            (directory / "local_images.json").write_text(json.dumps(options), encoding="utf-8")
            command = [*command[:3], "--local-images"]
        try:
            _run_evaluation(command, directory, timeout)
            report = json.loads((directory / f"corsi.{run_id}.json").read_text(encoding="utf-8"))
            if local_images is not None:
                image = json.loads((directory / "image.json").read_bytes())
        except subprocess.CalledProcessError as exc:
            detail = f", {exc.stderr}" if exc.stderr else ""
            raise ScoringError(f"SWE-bench evaluator exited with code {exc.returncode}{detail} for {run_id}") from exc
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ScoringError(f"SWE-bench did not produce a report for {run_id}") from exc

        if not isinstance(report, dict):
            raise ScoringError(f"Invalid SWE-bench report for {run_id}")
        log = directory / "logs" / "run_evaluation" / run_id / "corsi" / instance_id
        patch_apply_failed = instance_id in report.get("error_ids", []) and _patch_apply_failed(
            log / "run_instance.log"
        )
        score = score_report(instance_id, report, patch_apply_failed=patch_apply_failed)
        result = {**score, "scoring_identity": identity, "run_id": run_id, "report": report}
        if local_images is not None:
            result["image"] = image
        return result


def _patch_apply_failed(log: Path) -> bool:
    if not log.is_file():
        return False
    with log.open(encoding="utf-8", errors="replace") as lines:
        return any(line.rstrip().endswith(">>>>> Patch Apply Failed:") for line in lines)
