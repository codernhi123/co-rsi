# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Snapshot fixture shared by the direct operator tests."""

import pytest

from corsi.substrate.storage.scope_guard import ScopeGuard
from tests.unit_tests.substrate.solver_snapshot import solver_snapshot


@pytest.fixture
def solver_workspace(tmp_path):
    store, root, scope = solver_snapshot(tmp_path)
    return store, root, ScopeGuard(scope)
