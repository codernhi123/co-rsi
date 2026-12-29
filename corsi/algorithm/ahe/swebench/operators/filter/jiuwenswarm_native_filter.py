# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static checks for edits to JiuwenSwarm's Normal evaluation prompts."""

import ast
import re
from collections import Counter
from string import Formatter

from corsi.algorithm.ahe.operators.filter.ahe_manifest_filter import AHEManifestFilter
from corsi.contracts.models import Decision
from corsi.harness.jiuwenswarm.source import NATIVE_LAYOUTS
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard

PROMPT_PATH = NATIVE_LAYOUTS["native-normal"][1]
FIELDS = ("SYSTEM_PROMPT", "BASH_DESCRIPTION", "READ_FILE_DESCRIPTION", "READ_FILE_LIMIT_DESCRIPTION")
BENCHMARK = re.compile(r"swe[\s_-]*bench|\b[\w.-]+__[\w.-]+-\d+\b", re.IGNORECASE)


def _parse(source):
    """Mask only direct string assignments. Never import or execute the edited module."""
    tree = ast.parse(source, filename=PROMPT_PATH)
    values = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id not in FIELDS:
            continue
        name = target.id
        if name in values or not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
            raise ValueError(f"{name} must be a single literal string assignment")
        values[name] = node.value.value
        node.value = ast.Constant(value="")
    if set(values) != set(FIELDS):
        raise ValueError("Missing native prompt assignments")
    return ast.dump(tree), values


def _placeholders(text):
    return Counter(
        (field, spec, conversion) for _, field, spec, conversion in Formatter().parse(text) if field is not None
    )


def _train_repos(rollout):
    names = set()
    for row in rollout.get("conditions", {}).get("tasks", ()):
        match = re.fullmatch(r"([\w.-]+)__([\w.-]+)-\d+", row[0])
        if match:
            owner, repo = match.groups()
            names.update((repo, f"{owner}/{repo}"))
    return [re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE) for name in sorted(names)]


def _validate_edit(source, references, rollout):
    # Managed comparison inputs start with the root in both supported flows.
    baseline, original = _parse(references[0][PROMPT_PATH])
    structure, proposed = _parse(source)
    if structure != baseline:
        return Decision(False, "Only the four native Normal prompt strings may change")
    repos = _train_repos(rollout)
    for name in FIELDS:
        text, seed = proposed[name], original[name]
        if not text.strip() or "\x00" in text:
            return Decision(False, f"{name} must contain nonempty text without NUL")
        if len(text) * 100 > len(seed) * 130:
            return Decision(False, f"{name} exceeds 130% of the original character count")
        if _placeholders(text) != _placeholders(seed):
            return Decision(False, f"{name} changed formatting placeholders")
        if BENCHMARK.search(text) or any(len(p.findall(text)) > len(p.findall(seed)) for p in repos):
            return Decision(False, f"{name} mentions a benchmark, task ID or training repository")
    if proposed == original or any(proposed == _parse(ref[PROMPT_PATH])[1] for ref in references[1:]):
        return Decision(False, "Native prompt values duplicate a previous version")
    return Decision(True, "Native Normal prompt edit passed static checks")


class _NativePromptChecks:
    """Apply the same source restrictions after the algorithm's own checks."""

    prompt_path = PROMPT_PATH

    def run(self, request, ctx):
        diff_obj = getattr(request, "diff", ())
        diff = getattr(diff_obj, "files", diff_obj)
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        return self.check(
            request.parent,
            request.candidate,
            diff,
            report,
            ctx,
            candidate_values=getattr(request, "candidate_values", None),
            reference_values=getattr(request, "reference_values", ()),
            declared_paths=getattr(request, "declared_paths", None),
        )

    def check(
        self,
        parent,
        candidate,
        diff,
        rollout,
        ctx,
        *,
        candidate_values=None,
        reference_values=(),
        declared_paths=None,
    ):
        if len(diff) != 1 or diff[0].path != self.prompt_path or diff[0].kind != "modified":
            return Decision(False, "Expected exactly one modification to minimal/prompt.py")
        try:
            if isinstance(self, AHEManifestFilter):
                result = super().check(
                    parent,
                    candidate,
                    diff,
                    rollout,
                    ctx,
                    candidate_values=candidate_values,
                    reference_values=reference_values,
                    declared_paths=declared_paths,
                )
            else:
                result = super().check(
                    parent,
                    candidate,
                    diff,
                    rollout,
                    ctx,
                    candidate_values=candidate_values,
                    reference_values=reference_values,
                )
            if not result.accepted:
                return result
            return _validate_edit(candidate.files[self.prompt_path], reference_values, rollout)
        except (SyntaxError, ValueError, RecursionError, OverflowError) as error:
            return Decision(False, f"Invalid native prompt source or format: {error}")


class JiuwenNativePromptFilter(_NativePromptChecks, AHEManifestFilter):
    """AHE also requires the editor's declared paths to match the diff."""


class JiuwenAutoSaddlerFilter(_NativePromptChecks, ResourceGuard):
    """AutoSaddler uses a managed source diff without an AHE manifest."""
