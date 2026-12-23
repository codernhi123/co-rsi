# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepared two-question Train split for the ACE and AHE recipes."""

from tests.support.recipe_components import Benchmark as BaseBenchmark


class Benchmark(BaseBenchmark):
    @classmethod
    def prepare(cls, config, context):
        result = super().prepare(config, context)
        train = next(t for t in result["tasks"] if t["split"] == "train")
        result["tasks"] = [t for t in result["tasks"] if t["split"] != "train"] + [
            dict(
                train,
                task_id=f"train-{i}",
                content_id=f"q{i}",
                public_input=dict(prompt=f"Question {i}"),
            )
            for i in range(2)
        ]
        return result
