# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Screen shared JiuwenSwarm identity prompt edits on the actual SWE-bench Target."""

import ast
import keyword
import re
from typing import ClassVar

from corsi.algorithm.ahe.operators.filter.ahe_manifest_filter import check_manifest_paths
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision, validate_relative_path
from corsi.contracts.trace_evidence import scored_execution
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.orchestration.operator.filter.resource_guard import (
    check_syntax,
    normalize_syntax_options,
    validate_syntax_options,
)
from corsi.substrate.configuration import ConfigurationError, fields


def _prompt_source(value):
    source = fields(value, {}, required=("path", "symbols"))
    validate_relative_path(source["path"])
    symbols = source["symbols"]
    if not isinstance(symbols, list) or not symbols:
        raise ConfigurationError("prompt_source.symbols", "Expected a nonempty list")
    valid_symbols = all(
        isinstance(symbol, str) and symbol.isidentifier() and not keyword.iskeyword(symbol) for symbol in symbols
    )
    if not valid_symbols or len(set(symbols)) != len(symbols):
        raise ConfigurationError("prompt_source.symbols", "Expected distinct Python identifiers")
    return source


def _identity_functions(source, symbols):
    if source is None:
        return {}
    return {
        node.name: ast.dump(node)
        for node in ast.parse(source).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in symbols
    }


def _system_digest(item):
    execution, _ = scored_execution(item)
    if execution is None:
        return None
    for event in execution["output"].get("trace", ()):
        if event.get("type") == "model_usage" and event.get("agent_id") == "trusted-gateway":
            digest = (event.get("request_audit") or {}).get("system_behavior_sha256")
            return digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
    return None


class JiuwenSourcePromptGuard(FilterOperator):
    implementation_dependencies = (
        check_syntax,
        check_manifest_paths,
        _identity_functions,
        _system_digest,
        scored_execution,
    )
    execution_mode = "in_process"
    requires_candidate_report: ClassVar[bool] = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = dict(config)
        source = _prompt_source(options.pop("prompt_source", None))
        return dict(normalize_syntax_options(options), prompt_source=source)

    def __init__(self, prompt_source, required_entries=None, python_version=None):
        self.prompt_source = _prompt_source(prompt_source)
        self.required_entries = required_entries or {}
        validate_syntax_options(self.required_entries, python_version)

    def probe_task_ids(self, parent, candidate, rollout) -> tuple[str, ...]:
        """Return the single Train task ID needed to probe a changed shared identity prompt."""
        path, symbols = self.prompt_source["path"], self.prompt_source["symbols"]
        before = _identity_functions(parent.files.get(path), symbols)
        after = _identity_functions(candidate.files.get(path), symbols)
        if before == after:
            return ()
        if not isinstance(rollout, dict):
            return ()
        original = next(
            (
                item
                for item in rollout.get("items") or ()
                if item.get("status") == "graded" and item.get("repetition") == 0 and _system_digest(item)
            ),
            None,
        )
        return (original["task_id"],) if original is not None else ()

    def check(
        self,
        parent,
        candidate,
        diff,
        rollout,
        ctx,
        *,
        declared_paths=None,
        candidate_report=None,
    ):
        del ctx
        syntax = check_syntax(parent, candidate, diff, required_entries=self.required_entries)
        if not syntax.accepted:
            return syntax
        if declared_paths is not None:
            manifest = check_manifest_paths(declared_paths, diff)
            if not manifest.accepted:
                return manifest
        path, symbols = self.prompt_source["path"], self.prompt_source["symbols"]
        before = _identity_functions(parent.files.get(path), symbols)
        after = _identity_functions(candidate.files.get(path), symbols)
        if before == after:
            return syntax

        probe = candidate_report
        if probe is None:
            raise InvalidEvaluationResult(
                "Shared identity prompt screening requires candidate_report probe evaluation"
            )
        if rollout["snapshot_id"] != parent.snapshot_id or rollout["split"] != "train":
            raise InvalidEvaluationResult("Shared identity prompt screening requires the current Train rollout")
        original = next(
            (
                item
                for item in rollout["items"]
                if item["status"] == "graded" and item["repetition"] == 0 and _system_digest(item)
            ),
            None,
        )
        if original is None:
            raise InvalidEvaluationResult("Parent Train has no trusted system request observation")

        task_id = original["task_id"]
        expected = dict(
            rollout["conditions"], tasks=[row for row in rollout["conditions"]["tasks"] if row[0] == task_id]
        )
        if (
            probe["snapshot_id"] != candidate.snapshot_id
            or probe["split"] != "train"
            or probe["conditions"] != expected
        ):
            raise InvalidEvaluationResult("Candidate system request probe conditions differ from Train")
        if probe.get("complete") is not True:
            raise InvalidEvaluationResult(
                f"Candidate system request probe did not complete Train evaluation for {task_id}"
            )
        observed = None
        for item in probe["items"]:
            if item["task_id"] == task_id and item["status"] == "graded" and item["repetition"] == 0:
                observed = item
                break
        digest = _system_digest(observed) if observed else None
        if digest is None:
            raise InvalidEvaluationResult("Candidate Train probe has no trusted system request observation")
        if digest == _system_digest(original):
            return Decision(False, f"Shared identity prompt left the first model system message unchanged on {task_id}")
        return Decision(True, f"Shared identity prompt changed the first model system message on {task_id}")

    def run(self, request, ctx) -> Decision:
        """Orthogonal prompt-source guard delegating to strict ``check()`` validation."""
        parent = request.parent
        candidate = request.candidate
        diff_obj = getattr(request, "diff", ())
        diff_files = getattr(diff_obj, "files", diff_obj)
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        decision = self.check(
            parent,
            candidate,
            diff_files,
            report,
            ctx,
            declared_paths=getattr(request, "declared_paths", None),
            candidate_report=getattr(request, "candidate_report", None),
        )
        return Decision(decision.accepted, decision.reason, action="accept" if decision.accepted else "reject")
