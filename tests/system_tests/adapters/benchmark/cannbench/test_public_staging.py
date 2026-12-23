# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public validation of a root-owned shared staging resource."""

import os

import pytest

from tests.support.cannbench_probe import check_delivery, probe_session_fixture

pytestmark = pytest.mark.live_env

__all__ = ["probe_session_fixture"]


@pytest.mark.skipif(os.name != "posix" or os.getuid() != 0, reason="Root isolated staging")
def test_public_probe_accepts_registered_shared_context_and_reports_untrusted_links(session, monkeypatch):
    from corsi.adapters.worker.agentic.workspace import staging

    service, delivered, records = session
    measured = []

    def validate(*args, **kwargs):
        measured.append(True)
        return dict(
            available=True,
            complete=True,
            operator_matches=True,
            build_status="passed",
            correctness_status="passed",
        )

    monkeypatch.setattr("corsi.adapters.benchmark.cannbench.measurements.public_validation.validate_suite", validate)
    with staging(service.original, service.max_bytes, shared_readonly={"context/task.json"}) as (_, workspace, _):
        service.workspace = workspace
        (workspace / "project/csrc/op_kernel/kernel.cpp").write_bytes(delivered["project/csrc/op_kernel/kernel.cpp"])
        receipt = service.call("validate_public", {})
        assert receipt["correctness_status"] == "passed", receipt
        assert measured == [True]
        check_delivery(service, delivered, "public")
        (workspace / "unexpected-link").symlink_to("/etc/passwd")
        rejected = service.call("validate_public", {})
        assert rejected["available"] is False
        assert rejected["failure_log"]["available"] is True
        assert "symlink" in rejected["failure_log"]["text"]
        assert rejected["failure_log"]["error_type"] == "InvalidOperatorOutput"
        assert measured == [True]
