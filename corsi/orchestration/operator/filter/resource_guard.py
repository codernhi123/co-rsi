# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check managed candidate permissions, resources and final contents."""

import sys

import yaml

from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.harness.registry import harness, validate_scoped_resources
from corsi.substrate.storage.scope_guard import ScopeGuard


def normalize_syntax_options(config):
    from corsi.substrate.configuration import ConfigurationError, fields, integer

    result = fields(config, {"required_entries": {}, "python_version": None})
    if not isinstance(result["required_entries"], dict):
        raise ConfigurationError("required_entries", "Expected a mapping")
    for path, required in result["required_entries"].items():
        validate_relative_path(path)
        if not isinstance(required, bool):
            raise ConfigurationError("required_entries", "Expected boolean values")
    if result["python_version"] is not None:
        value = result["python_version"]
        if not isinstance(value, list) or len(value) != 2:
            raise ConfigurationError("python_version", "Expected [major, minor]")
        for part in value:
            integer(part, "python_version", 0)
        if tuple(value) != sys.version_info[:2]:
            raise ConfigurationError("python_version", "Filter Python version differs from target runtime")
    return result


def validate_syntax_options(required_entries, python_version):
    for path, nonempty in required_entries.items():
        validate_relative_path(path)
        if not isinstance(nonempty, bool):
            raise ValueError("Required entry values must be booleans")
    if python_version is not None and tuple(python_version) != sys.version_info[:2]:
        raise ValueError("Filter Python version differs from target runtime")


def check_syntax(parent, candidate, diff, *, required_entries=None):
    required_entries = {} if required_entries is None else required_entries
    for path, nonempty in required_entries.items():
        if path not in candidate.files or (nonempty and not candidate.files[path]):
            return Decision(False, f"Required entry missing or empty: {path}")
    checked = 0
    for change in diff:
        if change.kind == "deleted" or not change.path.endswith(".py"):
            continue
        source = candidate.files[change.path]
        if parent.files.get(change.path) == source:
            continue
        try:
            compile(source, change.path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            return Decision(
                False,
                f"{change.path}:{getattr(exc, 'lineno', None)}:{getattr(exc, 'offset', None)}: {exc}",
            )
        checked += 1
    return Decision(True, f"Python syntax valid; checked_files={checked}")


def check_candidate_values(ctx=None, *, candidate_values=None, reference_values=None):
    """Compare complete values prepared by the managed Filter binding."""
    if candidate_values is None or reference_values is None:
        raise InvalidOperatorOutput("Filter requires managed candidate comparison values")
    if any(candidate_values == reference for reference in reference_values):
        return Decision(False, "duplicate_instruction")
    return Decision(True, "Unique candidate values")


class ResourceGuard(FilterOperator):
    """Validate a candidate using the resolved Recipe Scope and comparison context.

    A Harness backend optionally adds its scoped resource checks. Rejections are
    returned before evaluation. Missing managed inputs are operator errors.
    """

    retry_safe = True
    comparison_inputs = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = dict(config)
        backend = options.pop("backend", None)
        if backend is not None:
            harness(backend)
        result = normalize_syntax_options(options)
        if backend is not None:
            result["backend"] = backend
        return result

    def __init__(self, required_entries=None, python_version=None, *, backend=None):
        self.required_entries = {} if required_entries is None else required_entries
        validate_syntax_options(self.required_entries, python_version)
        self.backend = backend

    def check(
        self,
        parent,
        candidate,
        diff,
        rollout,
        ctx,
        *,
        candidate_values=None,
        reference_values=None,
    ):
        scope_spec = getattr(getattr(ctx, "state", None), "scope_spec", None)
        if scope_spec is None:
            raise InvalidOperatorOutput("ResourceGuard requires the managed Recipe Scope")
        scope = ScopeGuard(scope_spec)
        for violation in scope.violations(diff):
            return Decision(False, f"Scope forbids {violation.kind} of {violation.path}: {violation.access}")
        verdict = check_syntax(parent, candidate, diff, required_entries=self.required_entries)
        if not verdict.accepted:
            return verdict
        if self.backend is not None:
            try:
                validate_scoped_resources(
                    self.backend,
                    candidate.files,
                    {row.path for row in diff},
                    parent=parent.files,
                    editable=scope.resolve,
                )
            except (KeyError, ValueError, TypeError, yaml.YAMLError) as error:
                return Decision(False, str(error))
        comparison = check_candidate_values(
            candidate_values=candidate_values,
            reference_values=reference_values,
        )
        if not comparison.accepted:
            return comparison
        return Decision(True, f"{verdict.reason}; resources valid; {comparison.reason}")

    def run(self, request, ctx):
        """Run syntax and resource checks against FilterInput without val_scores."""
        if type(self).check is not ResourceGuard.check:
            return super().run(request, ctx)
        diff_obj = getattr(request, "diff", ())
        diff = getattr(diff_obj, "files", diff_obj)
        scope_spec = getattr(getattr(ctx, "state", None), "scope_spec", None)
        scope = ScopeGuard(scope_spec) if scope_spec is not None else None
        if scope is not None:
            for violation in scope.violations(diff):
                return Decision(False, f"Scope forbids {violation.kind} of {violation.path}: {violation.access}")
        verdict = check_syntax(request.parent, request.candidate, diff, required_entries=self.required_entries)
        if not verdict.accepted:
            return verdict
        if self.backend is not None:
            try:
                validate_scoped_resources(
                    self.backend,
                    request.candidate.files,
                    {row.path for row in diff},
                    parent=request.parent.files,
                    editable=scope.resolve if scope is not None else (lambda _p: "editable"),
                )
            except (KeyError, ValueError, TypeError, yaml.YAMLError) as error:
                return Decision(False, str(error))
        values = getattr(request, "candidate_values", None)
        references = getattr(request, "reference_values", ())
        if values is not None:
            comparison = check_candidate_values(candidate_values=values, reference_values=references)
            if not comparison.accepted:
                return comparison
            return Decision(True, f"{verdict.reason}; resources valid; {comparison.reason}")
        return Decision(True, f"{verdict.reason}; resources valid")
