# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze the executable grading logic as well as its task configuration."""

import hashlib
import sys
from pathlib import Path


def implementation_identity(*extra_files):
    root = Path(__file__).parent
    core_names = (
        "checks.py",
        "probe_registry.py",
        "reward_batch.py",
        "validation_cases.py",
        "evidence.py",
        "comparison.py",
        "client.py",
        "identity.py",
        "office.py",
        "office_data.py",
        "render.py",
        "recalculate.py",
        "planning.py",
        "retrieval.py",
        "tool_judge.py",
        "paper_profile.py",
        "collection.py",
        "locations.py",
        "pagination_ocr.py",
        "gateway_usage.py",
        "statistical.py",
        "policy.py",
        "probes.py",
    )
    paths = [root / name for name in core_names]
    paths.extend(Path(path) for path in extra_files)
    sources = {}
    for path in paths:
        if path.is_file():
            key = f"{path.parent.name}/{path.name}"
            sources[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(python=sys.version, sources=sources)
