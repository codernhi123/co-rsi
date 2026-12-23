# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for rrsi experience fixtures."""

import json

from corsi.kernel.recipe import normalize_recipe
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe


def configured(tmp_path, *, stall_window=None, **worker_options):
    value = recipe(tmp_path, **worker_options)
    if stall_window is not None:
        value["orchestrator"]["config"]["stall_window"] = stall_window
    value["experience"] = dict(operator=dict(use="facts_only"))
    return normalize_recipe(value, base_dir=tmp_path)


def proposals(tmp_path):
    payloads = [
        json.loads(json.loads(line)[1]["content"]) for line in (tmp_path / "worker.jsonl").read_text().splitlines()
    ]
    return [payload for payload in payloads if "evolution" in payload]
