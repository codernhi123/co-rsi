# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE bound LiteAgent edit delivery and prediction parsing."""

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.worker_capability import invoke_worker
from library.algorithms.ahe.operators.optimize.ahe_agentic_mutator import parse_manifest
from library.algorithms.ahe.operators.optimize.worker_delivery import (
    editor_scope,
    normalize_editor_config,
    publish_edit,
    worker_edit_prompt,
)
from library.algorithms.ahe.operators.optimize.workspace_editor import (
    WorkspaceEditor,
    edit_workspace,
)
from library.common.operators._shared.evidence import bounded_evidence


class AHELiteAgentMutator(OptimizeOperator):
    retry_safe = False
    implementation_dependencies = (
        WorkspaceEditor,
        edit_workspace,
        worker_edit_prompt,
        publish_edit,
        bounded_evidence,
        editor_scope,
        normalize_editor_config,
    )
    required_worker_backend = "liteagent"
    required_capabilities = ("model", "worker_edit")

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return normalize_editor_config(config)

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    def optimize(self, candidate, diagnosis, ctx):
        scope = editor_scope(ctx)
        rounds = self.config.get("workspace_rounds")
        prompt = worker_edit_prompt(self.config, diagnosis, scope)
        if rounds is not None:
            output, changes = edit_workspace(
                candidate, ctx, prompt, rounds, limits=self.config["workspace_limits"], manifest_parser=parse_manifest
            )
        else:
            output, changes = self._native_edit(candidate, ctx, prompt, list(scope["editable_globs"]), scope)
        publish_edit(candidate, ctx, output, changes, workspace_rounds=rounds)

    @staticmethod
    def _native_edit(candidate, ctx, prompt, editable, scope):
        before = {p: candidate.read_bytes(p) for p in candidate.list_paths()}
        output, response = invoke_worker(
            ctx,
            "ahe-liteagent-edit",
            operation="edit",
            instruction=prompt,
            files=before,
            editable=editable,
            scope=scope,
            require_native=True,
            omit_files=True,
        )
        after = response.get("files")
        if not isinstance(after, dict) or any(not isinstance(v, bytes) for v in after.values()):
            raise InvalidOperatorOutput("Built-in AHE editor must deliver the complete byte tree")
        return output, {p: after.get(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
