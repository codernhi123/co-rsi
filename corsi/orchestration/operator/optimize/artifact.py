# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reusable artifact strategies; tasks own knowledge/goals."""

import copy
import difflib
from dataclasses import dataclass, field

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator._artifact_task import (
    TaskAgentIsolation,
    check_readonly,
    context,
    files_of,
    matches,
)
from corsi.orchestration.operator._task_function import (
    bind_task_function,
    normalize_task_parameters,
    task_function_dependencies,
)
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.orchestration.operator.optimize.llm_patch_mutator import FileOperationError, LLMPatchMutator


@dataclass(frozen=True)
class ArtifactPatchInput:
    """Prompt file selection and pre-write policy for a bounded, existing-file patch."""

    paths: tuple[str, ...]
    write_paths: tuple[str, ...]
    max_patch_lines: int
    data: dict = field(default_factory=dict)
    instructions: str = ""


def changed_lines(old, new):
    return sum(1 for line in difflib.ndiff(old.splitlines(), new.splitlines()) if line[:1] in "+-")


class ArtifactPatch(LLMPatchMutator):
    @classmethod
    def implementation_dependencies(cls, config):
        return (
            *LLMPatchMutator.implementation_dependencies,
            context,
            changed_lines,
            *task_function_dependencies(config),
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = dict(config)
        extra = dict(function=value.pop("function", None), parameters=value.pop("parameters", {}))
        normalize_task_parameters(extra, base_dir)
        result = super().normalize_config(
            {"objective": "Improve the artifact according to its task context.", **value},
            base_dir=base_dir,
        )
        cls(**result, **extra)
        return dict(result, **extra) if extra["function"] is not None else result

    def __init__(
        self,
        objective="Improve the artifact according to its task context.",
        function=None,
        parameters=None,
        **config,
    ):
        super().__init__(objective, **config)
        self.parameters = {} if parameters is None else parameters
        if function is None and self.parameters:
            raise ValueError("Patch parameters require a task function")
        self.function = bind_task_function(function, self.parameters, None, None) if function is not None else None
        self.task_input = None

    def optimize(self, candidate, diagnosis, ctx):
        check_readonly(candidate)
        if self.function is None:
            return super().optimize(candidate, diagnosis, ctx)
        task_input = self.function(candidate, diagnosis, **self.parameters)
        if not isinstance(task_input, ArtifactPatchInput):
            raise ValueError("Patch task function must return ArtifactPatchInput")
        if not set(task_input.paths) <= set(candidate.list_paths()) or not set(task_input.write_paths) <= set(
            task_input.paths
        ):
            raise ValueError("Invalid existing-file patch policy")
        if type(task_input.max_patch_lines) is not int or task_input.max_patch_lines < 1:
            raise ValueError("Invalid existing-file patch policy")
        bound = copy.copy(self)
        bound.task_input = task_input
        bound.method_instructions = task_input.instructions
        return LLMPatchMutator.optimize(bound, candidate, diagnosis, ctx)

    def prompt_paths(self, candidate):
        return self.task_input.paths if self.task_input else super().prompt_paths(candidate)

    def extend_input(self, data, candidate, diagnosis, ctx):
        if self.task_input:
            return dict(data, **self.task_input.data)
        return dict(data, **context(files_of(candidate)))

    def validate_operations(self, candidate, operations):
        policy = self.task_input
        if policy is None:
            return
        if not operations:
            raise FileOperationError("Empty artifact patch")
        current, total = {}, 0
        for operation in operations:
            op, path = operation["op"], operation["path"]
            if op == "delete":
                raise FileOperationError(f"delete is not allowed: {path}")
            if path not in policy.paths or candidate.access(path) != "editable":
                raise FileOperationError(f"{op} outside the editable artifact scope: {path}")
            if op == "write" and path not in policy.write_paths:
                raise FileOperationError(f"write is limited to allowed existing files: {path}")
            if path not in current:
                current[path] = candidate.read_bytes(path).decode("utf-8", "replace")
            if op == "write":
                total += changed_lines(current[path], operation["content"])
                current[path] = operation["content"]
            else:
                total += changed_lines(operation["old_text"], operation["new_text"])
                current[path] = current[path].replace(operation["old_text"], operation["new_text"], 1)
            if total > policy.max_patch_lines:
                raise FileOperationError(f"Patch changes {total} lines > max_patch_lines={policy.max_patch_lines}")


class ArtifactAgent(TaskAgentIsolation, AgenticMutator):
    def optimize(
        self,
        candidate,
        diagnosis,
        ctx,
        *,
        shared_workspace=None,
        evolution_tree=None,
        stage_notes=None,
        coevolution_handoff=None,
    ):
        check_readonly(candidate)
        bound = self.bind_task_instructions(files_of(candidate), access=candidate.access)
        return AgenticMutator.optimize(
            bound,
            candidate,
            diagnosis,
            ctx,
            shared_workspace=shared_workspace,
            evolution_tree=evolution_tree,
            stage_notes=stage_notes,
            coevolution_handoff=coevolution_handoff,
        )

    def delivery_instructions(self, ctx):
        return "\n".join(filter(None, (super().delivery_instructions(ctx), self.task_instructions)))


class _Proposal:
    def __init__(self, candidate, files, patterns):
        self.candidate, self.files, self.patterns = candidate, dict(files), patterns

    def access(self, path):
        return (
            "editable"
            if (self.candidate.access(path) == "editable" and any(matches(path, pattern) for pattern in self.patterns))
            else "readonly"
        )

    @property
    def parent_id(self):
        return self.candidate.parent_id

    def list_paths(self):
        return tuple(self.files)

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, content):
        if self.access(path) != "editable":
            raise InvalidOperatorOutput(f"Agent cannot edit another role's path: {path}")
        self.files[path] = content

    def delete(self, path):
        if self.access(path) != "editable":
            raise InvalidOperatorOutput(f"Agent cannot delete another role's path: {path}")
        del self.files[path]
