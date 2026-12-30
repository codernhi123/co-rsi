# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public candidate resources delivered to the sandbox workspace."""

from pathlib import Path

from corsi.harness.assets import copy_seed

SEED = Path(__file__).with_name("seed")


def materialize_benchmark(destination):
    return copy_seed(destination, SEED)


def benchmark_files(profile="text"):
    del profile
    return ("prompts/system.md",)
