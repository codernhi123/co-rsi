# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for rrsi."""

ORCHESTRATORS = {
    "rrsi": "corsi.algorithm.rrsi.orchestrator",
}

CHECKPOINTS = {
    "rrsi": "corsi.algorithm.rrsi.checkpoint",
}

OPERATORS = (
    ("optimize", "rrsi_patch", "corsi.algorithm.rrsi.operators.optimize.rrsi_patch", "RRSIPatch"),
    ("filter", "rrsi_critic", "corsi.algorithm.rrsi.operators.filter.rrsi_critic", "RRSICritic"),
    ("gate", "rrsi_gate", "corsi.algorithm.rrsi.operators.gate.rrsi_gate", "RRSIGate"),
)
