# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for dgm."""

ORCHESTRATORS = {
    "dgm": "corsi.algorithm.dgm.orchestrator",
}

CHECKPOINTS = {
    "dgm": "corsi.algorithm.dgm.checkpoint",
}

OPERATORS = (
    (
        "select",
        "dgm_archive_selector",
        "corsi.algorithm.dgm.operators.select.dgm_archive_selector",
        "DGMArchiveSelector",
    ),
    ("diagnose", "dgm_reflection", "corsi.algorithm.dgm.operators.diagnose.dgm_reflection", "DGMDiagnose"),
)
