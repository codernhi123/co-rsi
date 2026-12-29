# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run real LiteAgent logic without a Broker in offline scenarios."""

from corsi.adapters.target.local import LocalTarget as SnapshotHarness
from corsi.harness.harness_options import native_llm, native_options, normalize_native_target
from corsi.harness.registry import harness, resolve


class LocalTarget(SnapshotHarness):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = normalize_native_target(config, base_dir)
        if value.get("upstream_stream") and not value.get("trusted_model_gateway"):
            raise ValueError("Target upstream streaming requires the trusted gateway")
        if "transport" in value and value["transport"] not in ("native", "acp"):
            raise ValueError(f"Unsupported LocalTarget transport: {value['transport']!r}")
        return value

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
