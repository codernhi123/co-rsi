# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage native Worker results through the managed capability."""

from corsi.adapters.workers.workspace.staging import scope_guard, tree
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.metering.external_usage import UsageStats


def invoke(ctx, **request):
    _, receipt = invoke_worker(
        ctx, "native-agent", require_native=True, omit_files=True, require_record=False, **request
    )
    return receipt


class CapabilityWorker:
    def __init__(self, ctx):
        self.ctx = ctx
        self.records = []

    def edit(self, root, instruction, scope, *, allow_create_delete=False):
        guard = scope_guard(scope)
        files = tree(root)
        history_query = getattr(self.ctx, "history_query", None)
        extra = {}
        if history_query is not None:
            extra["history_query"] = history_query
        if allow_create_delete:
            extra["scope"] = dict(
                editable_globs=list(scope.editable_globs),
                readonly_globs=list(scope.readonly_globs),
                no_access_globs=list(scope.no_access_globs),
            )
        result = invoke(
            self.ctx,
            operation="edit",
            instruction=instruction,
            files=files,
            editable=scope.editable_globs,
            **extra,
        )
        after = result["files"]
        if not allow_create_delete and set(after) != set(files):
            raise ValueError("Agent added or deleted files")
        for deleted in sorted(set(files) - set(after)):
            if guard.resolve(deleted) != "editable":
                raise ValueError("Agent deleted a readonly file")
            (root / deleted).unlink()
        for name, content in after.items():
            if not isinstance(content, bytes):
                raise ValueError("Agent returned non-byte file content")
            if files.get(name) != content:
                if guard.resolve(name) != "editable":
                    raise ValueError("Agent changed an readonly file")
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        usage = result["agent_usage"]
        counts = usage["usage"]
        self.records.append(
            dict(
                execution_completed=True,
                committed=True,
                error=None,
                usage=UsageStats(
                    prompt_tokens=counts["input_tokens"],
                    completion_tokens=counts["output_tokens"],
                    total_tokens=sum(counts.values()),
                    llm_calls=usage["call_count"],
                ),
            )
        )
