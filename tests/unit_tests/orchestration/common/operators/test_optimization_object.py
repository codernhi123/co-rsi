# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared optimization object configuration validation."""

import pytest

from corsi.orchestration.operator.shared.optimization_object import normalize_object
from corsi.substrate.configuration import ConfigurationError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "value",
    [
        None,
        dict(kind="code", paths=["x"]),
        dict(kind="instruction", paths=["../x"]),
    ],
)
def test_bad_object_config(value):
    with pytest.raises(ConfigurationError):
        normalize_object(value, "instruction")
