# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-independent artifact diagnosis over existing managed model/Agent calls."""

import copy
from dataclasses import dataclass, field, replace

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator._artifact_task import TaskAgentIsolation, context
from corsi.orchestration.operator._task_function import (
    bind_task_function,
    normalize_task_parameters,
    task_function_dependencies,
)
from corsi.orchestration.operator.diagnose.agentic_diagnoser import AgenticDiagnoser
from corsi.orchestration.operator.diagnose.llm_diagnoser import LLMDiagnoser
from corsi.substrate.configuration import fields


@dataclass(frozen=True)
class ArtifactDiagnosisInput:
    """Task-selected visible files, component map and public model input."""

    paths: tuple[str, ...]
    components: dict[str, list[str]]
    data: dict = field(default_factory=dict)
    instructions: str = ""
    acceptance_checks: tuple[str, ...] = ()


class ArtifactDiagnoser(LLMDiagnoser):
    @classmethod
    def implementation_dependencies(cls, config):
        return (context, *task_function_dependencies(config))

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                history_enabled=False,
                history_max_queries=8,
                history_max_chars=12000,
                function=None,
                parameters={},
                output_retries=0,
            ),
        )
        normalize_task_parameters(result, base_dir)
        cls(**result)
        if result["function"] is None:
            result.pop("function")
            result.pop("parameters")
        if result["output_retries"] == 0:
            result.pop("output_retries")
        return result

    def __init__(self, function=None, parameters=None, output_retries=0, **config):
        super().__init__({"artifact": ["placeholder"]}, **config)
        self.parameters = {} if parameters is None else parameters
        if function is None and self.parameters:
            raise ValueError("Diagnosis parameters require a task function")
        self.function = bind_task_function(function, self.parameters, None, None) if function is not None else None
        if type(output_retries) is not int or not 0 <= output_retries <= 3:
            raise ValueError("output_retries must be an integer in [0, 3]")
        self.output_retries = output_retries

    def prepare_input(self, parent, rollout, ctx):
        return self.task_input.data if self.function else context(parent.files)

    def finalize(self, result, data):
        checks = self.task_input.acceptance_checks if self.function else ()
        if not checks or "acceptance checks" in result.summary.lower():
            return result
        bullets = "\n".join(f"- {check}" for check in checks)
        return replace(result, summary=f"{result.summary.rstrip()}\n\nAcceptance checks:\n{bullets}\n")

    def diagnose(self, parent, rollout, ctx):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Diagnosis requires this parent's public Train feedback")
        bound = copy.copy(self)
        if self.function:
            bound.task_input = self.function(parent, rollout, **self.parameters)
            if not isinstance(bound.task_input, ArtifactDiagnosisInput):
                raise ValueError("Diagnosis task function must return ArtifactDiagnosisInput")
            visible = {path: parent.files[path] for path in bound.task_input.paths}
            bound.components = bound.task_input.components
            bound.method_instructions = bound.task_input.instructions
        else:
            visible = {}
            for path, raw in parent.files.items():
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                visible[path] = raw
            bound.components = {"artifact": list(visible)}
        parent = replace(parent, files=visible)
        retry = 0
        while True:
            call_ctx = ctx
            if retry and ctx.record is not None:
                call_ctx = replace(ctx, record=lambda key, value, n=retry: ctx.record(f"retry-{n}-{key}", value))
            try:
                return LLMDiagnoser.diagnose(bound, parent, rollout, call_ctx)
            except InvalidOperatorOutput:
                if retry == self.output_retries:
                    raise
                retry += 1


class ArtifactAgentDiagnoser(TaskAgentIsolation, AgenticDiagnoser):
    def run(self, request, ctx):
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        return self.diagnose(
            request.parent,
            report,
            ctx,
            shared_workspace=getattr(request, "shared_workspace", None),
            evolution_tree=getattr(request, "evolution_tree", None),
            stage_notes=getattr(request, "stage_notes", None),
            coevolution_handoff=getattr(request, "coevolution_handoff", None),
        )

    def diagnose(
        self,
        parent,
        rollout,
        ctx,
        *,
        shared_workspace=None,
        evolution_tree=None,
        stage_notes=None,
        coevolution_handoff=None,
    ):
        def _snapshot_access(path: str) -> str:
            return "readonly" if path in parent.files else "no_access"

        bound = self.bind_task_instructions(parent.files, access=_snapshot_access)
        return AgenticDiagnoser.diagnose(
            bound,
            parent,
            rollout,
            ctx,
            shared_workspace=shared_workspace,
            evolution_tree=evolution_tree,
            stage_notes=stage_notes,
            coevolution_handoff=coevolution_handoff,
        )

    def delivery_instructions(self, ctx):
        return self.task_instructions
