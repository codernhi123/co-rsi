# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Independent evaluation requires no evolution operators or Worker."""

from corsi.orchestration.orchestrator.default import Orchestrator as Orchestrator
from corsi.orchestration.orchestrator.default import normalize_config as normalize_config
from corsi.orchestration.orchestrator.default import prepare as prepare

configurable_operators = ()


def validate_loop(config, loop):
    if loop["max_attempts"] != 0:
        raise ValueError("Evaluation-only orchestration requires loop.max_attempts=0")
