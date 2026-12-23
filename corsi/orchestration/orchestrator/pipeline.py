# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compatibility entry for old pipeline Recipes; new runs use platform execution."""

from corsi.orchestration.execution import IndependentExecution
from corsi.orchestration.execution import normalize_config as normalize_config
from corsi.orchestration.execution import prepare as prepare


class PipelineOrchestrator(IndependentExecution):
    namespace = "pipeline"


Orchestrator = PipelineOrchestrator
