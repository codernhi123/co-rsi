# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixtures for unit tests."""

import pytest


@pytest.fixture
def configuration_checks(monkeypatch, local_component_checks):
    """Check configuration semantics without rechecking the host process backend.

    Only for pure normalization tests. Runtime/preflight acceptance and the
    independent registered-recipe oracle must use the real self-check.
    """
    from corsi.kernel.dispatch import preflight

    def skip_host_probe(*, cancelled):
        if not (not cancelled()):
            raise AssertionError("Cancellation requires the real preflight")

    monkeypatch.setattr(preflight, "scope_self_check", skip_host_probe)
