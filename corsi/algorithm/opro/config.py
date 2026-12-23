# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OPRO round configuration."""

from corsi.substrate.configuration import fields, integer

TEXT_PLAN = "corsi.opro.text-history.v1"


def normalize_config(config):
    result = fields(config, dict(candidate_count=8))
    integer(result["candidate_count"], "candidate_count", 1)
    return result
