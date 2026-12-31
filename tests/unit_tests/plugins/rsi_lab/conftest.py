# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep Lab credentials, workspace registration and history out of the real user home."""

import pytest


@pytest.fixture(autouse=True)
def isolated_lab_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "corsi-home"))
