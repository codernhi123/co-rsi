# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic container-backed Agent Worker parameterized by Harness registry."""

from corsi.adapters.worker.container import ContainerWorker
from corsi.harness.registry import harness, resolve


class AgentWorker(ContainerWorker):
    """Wrap a registered Harness task adapter for container-backed ask/edit operations."""

    def __init__(self, harness_adapter, *, worker_label="Container", validator=None):
        super().__init__()
        self.harness = harness_adapter
        self.worker_label = worker_label
        if validator is not None:
            validator(harness_adapter)

    @classmethod
    def for_backend(cls, backend, llm_config, **options):
        """Construct a generic container Worker from Harness capabilities."""
        selected = harness(backend)
        if not selected.capabilities.supports_worker:
            raise ValueError(f"Harness {backend} does not provide a Worker")
        adapter = resolve(selected.task)(llm_config, **options)
        validator = resolve(selected.worker_validator) if selected.worker_validator else None
        return cls(adapter, worker_label=selected.worker_label or backend, validator=validator)

    def __getattr__(self, name):
        return getattr(self.harness, name)
