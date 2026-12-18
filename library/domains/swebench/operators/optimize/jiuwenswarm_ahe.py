# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE workspace editing through the managed JiuwenSwarm Worker."""

import json
from pathlib import Path

from corsi.agents.dsh.reference_source import normalize_reference_source, read_reference_source
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import validate_relative_path
from corsi.substrate.configuration import ConfigurationError
from library.algorithms.ahe.operators.optimize.ahe_agentic_mutator import (
    ManifestError,
    parse_manifest,
)
from library.algorithms.ahe.operators.optimize.worker_delivery import (
    editor_scope,
    normalize_editor_config,
    publish_edit,
    worker_diagnosis_text,
    worker_edit_prompt,
)
from library.algorithms.ahe.operators.optimize.workspace_editor import (
    WorkspaceEditor,
    run_workspace_turns,
)
from library.domains.swebench.operators.optimize.prompt_templates import (
    DSH_REFERENCE_GUIDANCE,
    DSH_REFERENCE_OVERVIEW,
    PAIRED_TRACE_GUIDANCE,
)
from library.domains.swebench.operators.optimize.trace_attribution import ground_changes


def _parse_source_manifest(output, *, identity, delivered_reads, diagnosis=None, changed_paths=None):
    manifest = parse_manifest(output)
    raw = json.loads(output)
    sources = raw.get("dsh_source_evidence", [])
    if not isinstance(sources, list):
        raise ManifestError("dsh_source_evidence must be a list")
    seen = set()
    if sources and identity is None:
        raise ManifestError("The workspace has no DSH source reference")
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"path", "reason"}:
            raise ManifestError("Each DSH source citation requires a path and reason")
        path, reason = source["path"], source["reason"]
        if not isinstance(path, str) or path not in delivered_reads:
            raise ManifestError("DSH source citations require a previously delivered source read")
        if path in seen or not isinstance(reason, str) or not reason.strip():
            raise ManifestError("DSH source citations require unique paths and nonempty reasons")
        seen.add(path)
    if sources:
        manifest["dsh_source_evidence"] = dict(identity, files=sources)
    if changed_paths is not None:
        ground_changes(manifest, raw, diagnosis, changed_paths)
    return manifest


class AHEJiuwenSwarmMutator(OptimizeOperator):
    """Apply bounded workspace actions returned by a managed JiuwenSwarm Worker."""

    retry_safe = False
    required_worker_backend = "jiuwenswarm"
    required_capabilities = ("model",)
    implementation_dependencies = (
        WorkspaceEditor,
        run_workspace_turns,
        worker_edit_prompt,
        publish_edit,
        read_reference_source,
        editor_scope,
        worker_diagnosis_text,
        normalize_editor_config,
        normalize_reference_source,
        ground_changes,
    )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = dict(config)
        reference = options.pop("reference_source", None)
        reference_root = options.pop("reference_workspace_root", None)
        require_trace_evidence = options.pop("require_trace_evidence", False)
        if not isinstance(require_trace_evidence, bool):
            raise ConfigurationError("require_trace_evidence", "Expected a boolean")
        value = normalize_editor_config(options)
        if "workspace_rounds" not in value:
            raise ValueError("JiuwenSwarm AHE editor requires workspace_rounds")
        if reference_root is not None:
            validate_relative_path(reference_root)
            value["reference_workspace_root"] = reference_root
        if reference is not None:
            if reference_root is None:
                raise ConfigurationError("reference_workspace_root", "Required with reference_source")
            value["reference_source"] = normalize_reference_source(reference, base_dir=base_dir)
        if require_trace_evidence:
            value["require_trace_evidence"] = True
        return value

    @staticmethod
    def input_resources(config):
        reference = config.get("reference_source")
        if reference is None:
            return []
        return [dict(field="reference_source.path", path=reference["path"], kind="file")]

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=Path.cwd())

    def optimize(self, candidate, diagnosis, ctx):
        scope = editor_scope(ctx)
        reference = self.config.get("reference_source")
        reference_root = self.config["reference_workspace_root"] if reference is not None else None
        identity = None
        if reference is not None:
            identity = dict(commit=reference["commit"], sha256=reference["sha256"])
        editor = WorkspaceEditor(
            candidate,
            limits=self.config["workspace_limits"],
            reference_root=reference_root,
            reference_files=read_reference_source(reference) if reference is not None else None,
        )
        guidance = ""
        if reference_root is not None:
            guidance = DSH_REFERENCE_GUIDANCE.substitute(example_path=json.dumps(f"{reference_root}/path/to/file"))
        require_trace = self.config.get("require_trace_evidence", False)
        if require_trace:
            guidance += PAIRED_TRACE_GUIDANCE
        diagnosis_text = worker_diagnosis_text(self.config, diagnosis)
        prompt = worker_edit_prompt(
            self.config, diagnosis, scope, manifest_guidance=guidance, diagnosis_text=diagnosis_text
        )
        if identity is not None:
            overview = DSH_REFERENCE_OVERVIEW.format(commit=identity["commit"], root=reference_root)
            prompt = overview + "\n\n" + prompt
        trace_diagnosis = json.loads(diagnosis_text) if require_trace else None

        def manifest_parser(output):
            return _parse_source_manifest(
                output,
                identity=identity,
                delivered_reads=editor.delivered_reference_reads,
                diagnosis=trace_diagnosis,
                changed_paths=editor.changes() if require_trace else None,
            )

        rounds = self.config["workspace_rounds"]
        output, changes = run_workspace_turns(
            editor, ctx, prompt, rounds, operation="ask", manifest_parser=manifest_parser
        )
        if identity is not None:
            ctx.record(
                "ahe-dsh-source",
                dict(identity, read_paths=sorted(editor.delivered_reference_reads)),
            )
        publish_edit(
            candidate,
            ctx,
            output,
            changes,
            manifest_parser=manifest_parser,
            workspace_rounds=rounds,
        )
