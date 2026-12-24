# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a declared Git workspace and collect the requested Harness result."""

from subprocess import SubprocessError
from time import time

from corsi.contracts.benchmark import execution_spec, validate_execution_input
from corsi.substrate.sandbox.git_workspace import (
    LEGACY_PATCH_RESULT as LEGACY_PATCH_RESULT,
)
from corsi.substrate.sandbox.git_workspace import (
    PATCH_RESULT as PATCH_RESULT,
)
from corsi.substrate.sandbox.git_workspace import (
    WORKSPACE_ARCHIVE as WORKSPACE_ARCHIVE,
)

WORKSPACE_CONTEXT = "repository_workspace"
EXECUTION_CONTEXT = "execution"
WORKSPACE_CAPABILITY = "task_workspace_v1"
PATCH_EXPORT_ERROR = "GitPatchExportError:"
WORKSPACE_STOP_EVENT = "workspace_stop"
LEGACY_STOP_EVENT = "swebench_stop"

# Frozen runs and their original Broker/Task images use this wire protocol.
LEGACY_WORKSPACE = "swebench_workspace"
LEGACY_CAPABILITIES = ("swebench_workspace", "swebench_source_workspace")


def validate_workspace_harness(selected, *, worker=False):
    if worker or "repository_patch" not in getattr(selected, "task_kinds", ()):
        raise ValueError("Git workspace requires a supported Harness Target")


def workspace_request(options):
    """Resolve a workspace request without trusting arbitrary host mount paths."""
    if "execution" not in options and "execution_input" not in options:
        return None, "text"
    spec = execution_spec(options.get("execution", {}))
    if spec.get("workspace", {}).get("kind") != "git":
        raise ValueError("Broker workspace request requires a Git workspace")
    workspace = validate_execution_input(spec, options.get("execution_input"))
    if workspace is None:
        raise ValueError("Broker workspace request requires a Git workspace")
    return workspace, spec["result"]["kind"]


def _prepare(options):
    from corsi.harness.registry import harness

    workspace, result_kind = workspace_request(options)
    if workspace is None:
        raise ValueError("Missing Git workspace")
    selected = harness(options["backend"])
    validate_workspace_harness(selected, worker="worker_operation" in options or options.get("worker") is True)
    del options["execution"], options["execution_input"]
    raise ValueError(
        "Legacy Broker workspace execution has been retired; use ACP/SandboxAgentTarget"
    )


def _execute(options, question, source, working, private, checked):
    from corsi.substrate.sandbox import git_workspace

    workspace, result_kind, run = checked
    deadline = min(options["deadline"], time() + options["timeout"])

    def remaining():
        value = deadline - time()
        if value <= 0:
            raise TimeoutError("Git workspace execution deadline exceeded")
        return value

    checkout = git_workspace.stage_workspace(
        workspace,
        private / "repository",
        timeout=remaining(),
    )
    result = run(dict(options, deadline=deadline, timeout=remaining()), question, source, checkout, private)
    ready = result.pop("ready_for_result")
    settled_error = result.pop("settled_error", False)
    if not isinstance(ready, bool):
        raise ValueError("Harness must report whether the workspace is ready for results")
    if not ready and result.get("error") is None:
        result["error"] = "Harness execution ended without a settled result"
    if ready and result_kind == "git_patch":
        try:
            git_workspace.write_patch_result(workspace, checkout, timeout=remaining())
        except (OSError, ValueError, SubprocessError) as error:
            result["error"] = f"{PATCH_EXPORT_ERROR} {type(error).__name__}: {error}"
        else:
            if settled_error is True:
                result["error"] = None
    return result


def main():
    from corsi.substrate.sandbox.task_entry import run_prepared_task

    run_prepared_task(_execute, preflight=_prepare, error_label="TaskWorkspaceSetupError")
