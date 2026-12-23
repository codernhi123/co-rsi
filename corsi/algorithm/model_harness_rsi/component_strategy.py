# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Component policy options for joint Harness and JEV evolution."""

from corsi.orchestration.operator.shared.component_strategy import _Config as ComponentConfig
from corsi.substrate.configuration import text


class _Config(ComponentConfig):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = dict(config)
        if "policy" not in value:
            return super().normalize_config(value, base_dir=base_dir)
        policy = dict(value["policy"])
        baseline = policy.pop("no_jev_baseline_path", None)
        compact = policy.pop("compact_trace_evidence", False)
        if baseline is not None:
            text(baseline, "no_jev_baseline_path")
        if not isinstance(compact, bool):
            raise ValueError("compact_trace_evidence must be boolean")
        result = super().normalize_config(dict(value, policy=policy), base_dir=base_dir)
        result["policy"].update(no_jev_baseline_path=baseline, compact_trace_evidence=compact)
        return result
