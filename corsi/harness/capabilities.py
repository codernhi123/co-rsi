# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declarative role capability flags for Harness backends."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class HarnessCapabilities:
    """Declare which runtime roles and transport a Harness backend supports."""

    supports_target: bool = True
    supports_worker: bool = False
    supports_session: bool = False
    supports_source_build: bool = False
    transport: Literal["acp", "command"] = "acp"
