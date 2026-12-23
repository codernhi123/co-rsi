# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use native Worker feedback to improve the current instruction."""

import json
from collections.abc import Mapping

from corsi.adapters.worker.workspace.candidate_bridge import edit_candidate
from corsi.adapters.worker.workspace.staging import ScopeSpec
from corsi.contracts.interfaces import OptimizeOperator
from corsi.orchestration.native_worker import CapabilityWorker
from corsi.substrate.configuration import fields, integer, text


def _configured_scope(ctx):
    raw_scope = ctx.config.get("scope") if isinstance(ctx.config, Mapping) else None
    if isinstance(raw_scope, str) and raw_scope.strip():
        parsed = json.loads(raw_scope)
        editable = parsed.get("editable_globs") if "editable_globs" in parsed else parsed.get("editable", ())
        readonly = parsed.get("readonly_globs") if "readonly_globs" in parsed else parsed.get("readonly", ())
        no_access = parsed.get("no_access_globs") if "no_access_globs" in parsed else parsed.get("no_access", ())
        return ScopeSpec(list(editable), list(readonly), list(no_access))
    return None


class NativeOptimize(OptimizeOperator):
    retry_safe = False
    required_capabilities = ("model",)
    supports_worker_edit = True

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = fields(
            config,
            {
                "history_enabled": False,
                "history_max_queries": 8,
                "history_max_chars": 12000,
                "allow_create_delete": False,
                "objective": None,
            },
        )
        for key in ("history_enabled", "allow_create_delete"):
            if not isinstance(options[key], bool):
                raise ValueError(f"{key} must be a boolean")
        for key in ("history_max_queries", "history_max_chars"):
            integer(options[key], key, 1)
        if options["objective"] is not None:
            options["objective"] = text(options["objective"], "objective")
        return {key: options[key] for key in config}

    def optimize(self, candidate, diagnosis, ctx):
        objective = self.config.get("objective")
        instruction = (
            f"{objective}\n"
            if objective is not None
            else (
                "Improve only the existing system prompt using this Train diagnosis. "
                "Use native file tools to read, edit and verify; do not hardcode benchmark answers.\n"
            )
        )
        if self.config.get("history_enabled"):
            if ctx.history_query is None:
                raise ValueError("NativeOptimize requires the bound history query port")
            instruction += "Use history_query for published Train evidence or readable historical candidate files.\n"
        if self.config.get("allow_create_delete"):
            edit_candidate(
                candidate,
                CapabilityWorker(ctx),
                instruction + diagnosis.summary,
                allow_create_delete=True,
                scope=_configured_scope(ctx),
            )
            return
        edit_candidate(
            candidate,
            CapabilityWorker(ctx),
            instruction + diagnosis.summary,
        )
