# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply an evidence-backed component patch within the edit budget."""

from corsi.contracts.interfaces import OptimizeOperator
from corsi.orchestration.operator.diagnose.component_rca import _context
from corsi.orchestration.operator.optimize._component_patch import _Patch
from corsi.orchestration.operator.optimize.targeted_component_mutator import TargetedComponentMutator
from corsi.orchestration.operator.shared.component_strategy import _Config


class ComponentOptimize(_Config, OptimizeOperator):
    def optimize(self, candidate, diagnosis, ctx):
        mapping = self.mapping(candidate.list_paths())
        ctx.record("component-map", dict(parent=diagnosis.parent_snapshot_id, components=mapping))
        names = {name for finding in diagnosis.findings for name in finding.components}
        if not names:
            ctx.record("component-no-change", dict(reason="No grounded target component findings"))
            return
        patch = _Patch(candidate, self.policy["edit_budget"], agent_validator=self.validate_resource)
        TargetedComponentMutator(self.policy["objective"], mapping).optimize(
            patch, diagnosis, _context(ctx, patch_envelope=True)
        )
        changed = patch.commit()
        ctx.record("component-patch", dict(operations=patch.operations, changed_paths=changed))


# Deprecated class imports.
ComponentMutate = ComponentOptimize
