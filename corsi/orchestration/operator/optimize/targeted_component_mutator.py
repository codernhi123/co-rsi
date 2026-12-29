# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply one structured text patch within diagnosed component paths."""

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import to_plain_data, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.direct_llm_patch import apply_operations, parse_operations
from corsi.orchestration.operator.optimize.prompt_templates import TARGETED_COMPONENT_PROMPT as PROMPT_TEMPLATE
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import ConfigurationError, fields, text


def validate_components(components):
    if not isinstance(components, dict) or not components:
        raise ConfigurationError("components", "Expected a nonempty component-to-path-list mapping")
    result = {}
    for name, paths in components.items():
        text(name, "components")
        if not isinstance(paths, (list, tuple)) or not paths:
            raise ConfigurationError("components", "Each component needs explicit relative paths")
        for path in paths:
            validate_relative_path(path)
        if len(paths) != len(set(paths)):
            raise ConfigurationError("components", "Duplicate paths")
        result[name] = list(paths)
    return result


class TargetedComponentMutator(OptimizeOperator):
    retry_safe = True
    required_capabilities = ("model",)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("objective", "components"))
        cls(**result)
        return result

    def __init__(self, objective, components):
        self.objective = text(objective, "objective")
        self.components = validate_components(components)

    def optimize(self, candidate, diagnosis, ctx):
        names = {name for finding in diagnosis.findings for name in finding.components}
        if names:
            if not names <= self.components.keys():
                raise InvalidOperatorOutput("A structured diagnosis with known target components is required")
            editable = set()
            for name in names:
                editable.update(path for path in self.components[name] if candidate.access(path) == "editable")
        else:
            focus_paths = {path for finding in diagnosis.findings for path in finding.paths}
            if not focus_paths:
                raise InvalidOperatorOutput("A structured diagnosis with known target components is required")
            editable = {path for path in focus_paths if candidate.access(path) == "editable"}
        targets = sorted(editable)
        if not targets:
            raise InvalidOperatorOutput("No editable target component paths")
        files = {path: candidate.read_bytes(path).decode("utf-8", errors="replace") for path in candidate.list_paths()}
        state = getattr(ctx, "state", None)
        history_rows = [to_plain_data(v) for v in state.records()] if state is not None else []
        data = dict(
            objective=self.objective,
            targets=targets,
            files=files,
            findings=[to_plain_data(v) for v in diagnosis.findings],
            history=history_rows,
        )
        if diagnosis.plan is not None:
            data["plan"] = diagnosis.plan
        content = invoke(ctx, "mutation", PROMPT_TEMPLATE, data)
        try:
            operations = parse_operations(content)
            if any(op["path"] not in targets for op in operations):
                raise InvalidOperatorOutput("Operation exceeds selected editable component paths")
            apply_operations(candidate, operations)
        except Exception as exc:
            ctx.record("mutation-error", dict(kind=type(exc).__name__, reason=str(exc)))
            raise
