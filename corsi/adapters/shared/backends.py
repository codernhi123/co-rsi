# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select execution backends without importing optional Agent frameworks.

This factory selects adapters only; it does not implement the shared Runner.
JiuwenSwarm options include source_dir and python_executable for its own venv.
"""

from corsi.harness import DEFAULT_AGENT
from corsi.harness.registry import harness, resolve


def create_target(llm_config, backend=None, **options):
    backend = backend or DEFAULT_AGENT
    task_ref = harness(backend).task
    if task_ref == "corsi.adapters.target.agent:AgentTarget":
        raise ValueError(
            f"Harness {backend!r} executes via unified ACPTransport (AgentTarget/SandboxAgentTarget), "
            "not legacy create_target()"
        )
    return resolve(task_ref)(llm_config, **options)


def create_worker(llm_config, backend=None, **options):
    backend = backend or DEFAULT_AGENT
    worker = harness(backend).worker
    execution = options.pop("worker_execution", None)
    if backend == "jiuwenswarm":
        from corsi.adapters.worker.jiuwenswarm.worker import worker_reference

        worker = worker_reference(worker, execution)
    elif execution is not None:
        raise ValueError("worker_execution is only supported by JiuwenSwarm")
    if worker is None:
        raise ValueError(f"Harness {backend} does not provide a Worker")
    if worker == "corsi.adapters.worker.agent:AgentWorker":
        from corsi.adapters.worker.agent import AgentWorker

        return AgentWorker.for_backend(backend, llm_config, **options)
    return resolve(worker)(llm_config, **options)
