# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local execution example; see seed/run.py for the candidate program."""

from corsi.adapters.target.command import LocalCommandTarget


class LocalProgramTarget(LocalCommandTarget):
    """Use the built-in command runner with a candidate-owned run.py."""
