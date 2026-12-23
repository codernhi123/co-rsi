# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compatibility import for the shared judge client; one implementation."""

import sys

from corsi.adapters.benchmark.judge import client as _implementation

sys.modules[__name__] = _implementation
