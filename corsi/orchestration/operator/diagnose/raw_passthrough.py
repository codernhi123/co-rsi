# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Preserve all public Train facts without model interpretation or truncation."""

import json

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport


class RawPassthrough(DiagnoseOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        return fields(config, {})

    @staticmethod
    def diagnose(parent, rollout, ctx):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Diagnosis requires the selected parent's Train feedback")
        return DiagnosisReport(parent.snapshot_id, json.dumps(rollout, ensure_ascii=False, sort_keys=True))
