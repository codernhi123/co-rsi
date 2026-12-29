# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Screen AHE resources, then verify the editor's recorded change declarations."""

from corsi.contracts.models import Decision, validate_relative_path
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard


def check_manifest_paths(paths, diff):
    """Require the AHE attribution paths to match the managed candidate diff."""
    if not isinstance(paths, (list, tuple)):
        return Decision(False, "AHE manifest must contain a list of changes")
    for path in paths:
        try:
            validate_relative_path(path)
        except ValueError:
            return Decision(False, "AHE manifest contains an invalid change path")

    declared = set(paths)
    if len(declared) != len(paths):
        return Decision(False, "AHE manifest contains duplicate change paths")
    if not declared or declared != {change.path for change in diff}:
        return Decision(False, "AHE manifest paths differ from actual diff")
    return Decision(True, "AHE resources are valid and manifest paths match actual diff")


class AHEManifestFilter(ResourceGuard):
    implementation_dependencies = (check_manifest_paths,)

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
        return check_manifest_paths(declared_paths, diff)
