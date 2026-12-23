# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared hardware ResourceProbe adapters."""

from __future__ import annotations

from .ascend_npu import AscendNpuProbe
from .nvidia_gpu import NvidiaGpuProbe

__all__ = ["AscendNpuProbe", "NvidiaGpuProbe"]
