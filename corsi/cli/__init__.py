# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Command-line entry point for CO-RSI."""

from corsi.cli.main import (
    CliConfigurationError,
    CliTerminationUncertain,
    _model_environment,
    doctor_exit_code,
    main,
)

__all__ = [
    "CliConfigurationError",
    "CliTerminationUncertain",
    "_model_environment",
    "doctor_exit_code",
    "main",
]
