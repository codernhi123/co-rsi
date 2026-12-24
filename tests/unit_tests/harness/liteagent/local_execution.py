# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run real LiteAgent logic without a Broker in offline scenarios."""

from corsi.adapters.target.local import LocalTarget as SnapshotHarness
from corsi.harness.harness_options import native_llm, native_options
from corsi.harness.registry import harness, resolve


class LocalTarget(SnapshotHarness):
    def _model_config(self):
        # Host processes use the local provider, rather than Docker's model-egress.
        return native_llm(dict(self.config, container_image=None))

    def _adapter(self, llm, timeout):
        options = native_options(self.config)
        for key in (
            "container_image",
            "model_only_network",
            "trusted_model_gateway",
            "upstream_stream",
            "max_calls",
        ):
            options.pop(key, None)
        return resolve(harness("liteagent").task)(llm, **options)


class LocalMethodTarget(LocalTarget):
    """Use the host runner for the offline method experiment."""
