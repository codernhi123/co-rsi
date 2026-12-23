# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Continue from the most recently accepted version, without a best-score reset."""

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.substrate.configuration import fields


class LatestAccepted(SelectOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @staticmethod
    def select(versions, history, ctx):
        if not versions:
            raise ValueError("No eligible incumbent")
        return Selection(max(versions, key=lambda v: (v.accepted_order, v.snapshot_id)).snapshot_id)
