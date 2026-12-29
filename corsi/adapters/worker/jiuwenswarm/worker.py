# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JiuwenSwarm Worker converged onto ACPWorker."""

import asyncio
from dataclasses import asdict

from corsi.adapters.worker.agent import ACPWorker
from corsi.adapters.worker.workspace.staging import ScopeSpec

# Compatibility export; shared staging does not depend on either Agent backend.
__all__ = ["JiuwenSwarmWorker", "ScopeSpec"]


def jiuwen_worker_execution(execution, *, local=False):
    if execution not in (None, "process", "acp"):
        raise ValueError("JiuwenSwarm Worker execution must be 'acp' or 'process'")
    if execution is None:
        return "process" if local else "acp"
    return execution


def worker_reference(default, execution):
    """Select the process Worker when requested by the caller."""
    if jiuwen_worker_execution(execution) == "process":
        return "corsi.adapters.worker.jiuwenswarm:JiuwenSwarmWorker"
    return default


def normalize_worker_execution(config):
    """Normalize JiuwenSwarm Worker execution mode onto process or ACP."""
    declared = config.get("worker_execution")
    if config.get("container_image"):
        raise ValueError("Legacy Broker container_image Worker execution has been retired; use ACP")
    execution = jiuwen_worker_execution(
        declared,
        local=any(config.get(key) is not None for key in ("environment", "source_dir", "python_executable")),
    )
    config = dict(config, worker_execution=execution)
    return config, False


class JiuwenSwarmWorker(ACPWorker):
    """ACP-backed JiuwenSwarm Worker replacing the retired Broker/runner implementation."""

    def __init__(
        self,
        llm_config,
        *,
        source_dir=None,
        python_executable=None,
        environment=None,
        max_turns=7,
        timeout=220,
        allow_create=False,
        adapter_command=(),
        home_dir=None,
        run_dir=None,
        gateway_url=None,
        **_ignored,
    ):
        from corsi.harness.runtime.jiuwenswarm import resolve_managed_bin_dir

        del source_dir, allow_create, _ignored
        bin_dir = resolve_managed_bin_dir(python_executable=python_executable, environment=environment)
        super().__init__(
            "jiuwenswarm",
            dict(llm_config, timeout=timeout),
            adapter_command=adapter_command,
            bin_dir=bin_dir,
            home_dir=home_dir,
            run_dir=run_dir,
            max_turns=max_turns,
            worker_label="JiuwenSwarm",
            transport_kind="acp",
            gateway_url=gateway_url,
        )

    def ask(self, prompt):
        return asyncio.run(self.aask(prompt))

    def edit(self, checkout_dir, instruction, scope):
        return asyncio.run(self.aedit(checkout_dir, instruction, scope))


SurfaceSpec = ScopeSpec


def execute_worker(payload, question, working, metadata, timeout):
    """Execute one JiuwenSwarm Worker request via ACPWorker."""
    del metadata
    worker = JiuwenSwarmWorker(
        {key: value for key, value in payload["config"].items() if key != "reasoning_effort"},
        max_turns=payload["max_turns"],
        timeout=timeout,
    )
    operation = payload["worker_operation"]
    if operation == "edit":
        raise ValueError("execute_worker edit mode requires a ScopeSpec; use JiuwenSwarmWorker.aedit")
    output = asyncio.run(worker.aask(question))
    record = worker.records[-1]
    return dict(
        output=output,
        steps=record.get("trace_events", []),
        usage=asdict(record["usage"]),
        error=record["error"],
    )
