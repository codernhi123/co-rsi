# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Retired legacy JiuwenSwarm source-task Broker entry."""


def source_runtime(descriptor, private, metadata):
    del descriptor, private, metadata
    raise RuntimeError(
        "The legacy JiuwenSwarm source-task Broker runner has been retired. "
        "Use the ACP JiuwenSwarmRuntimeProvider instead."
    )
