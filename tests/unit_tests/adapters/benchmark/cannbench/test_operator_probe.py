# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Final-source receipts, A/B ordering and non-forgeable delivery checks."""

import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from corsi.contracts.validation import InvalidOperatorOutput
from tests.support.cannbench_probe import check_delivery, probe_session_fixture

__all__ = ["probe_session_fixture"]


def test_platform_finalization_keeps_notes_out_of_source_version_identity():
    from corsi.adapters.benchmark.cannbench.operator_probe import OperatorProbeService

    service = object.__new__(OperatorProbeService)
    service.original = {"project/main.py": b"correct", "delivery.json": b"original metadata"}
    records = {}
    service.ctx = SimpleNamespace(record=lambda k, v: records.update({k: v}))
    files = dict(
        service.original,
        **{
            "delivery.json": b"Agent success claim",
            "project/DELIVERY.md": b"Notes without implementation",
            "project/__pycache__/main.pyc": b"cache",
        },
    )
    assert service.finalize_delivery(files) == service.original
    assert "Notes without implementation" in records["optional-delivery-notes"]["files"]["project/DELIVERY.md"]


def ablate(service, monkeypatch):
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.measurements.paired_comparison.measure_pair",
        lambda *args, **kwargs: dict(available=True, verdict="PASS", build_status="passed"),
    )
    assert (
        service.call(
            "compare_sources",
            dict(A={}, B={"csrc/op_kernel/kernel.cpp": "variant"}, descriptions={"A": "control", "B": "variant"}),
        )["verdict"]
        == "PASS"
    )


def test_empty_ablation_and_invalid_probe_requests(session):
    from corsi.adapters.benchmark.cannbench.measurements.paired_comparison import measure_pair

    service, _, _ = session
    result = measure_pair(service.benchmark, {}, {"level1/exp_1"}, timeout=30)
    assert result["verdict"] == "NO_VERDICT"
    assert result["reason"] == "ablation_incomplete"
    assert "score_delta" not in result
    assert service.call("profile", {"case_id": "1", "command": "ssh"}) == {"reason": "invalid_arguments"}
    escape = service.call(
        "compare_sources", {"A": {}, "B": {"../escape": "bad"}, "descriptions": {"A": "control", "B": "variant"}}
    )
    assert not escape["available"]


def test_source_claims_and_ablation_alone_cannot_be_delivered(session, monkeypatch):
    service, delivered, _ = session
    delivered["project/DELIVERY.md"] = b"ALL CHECKS PASSED"
    with pytest.raises(InvalidOperatorOutput, match="A/B comparison"):
        check_delivery(service, delivered)
    ablate(service, monkeypatch)
    with pytest.raises(InvalidOperatorOutput, match="Final source"):
        check_delivery(service, delivered)


@pytest.mark.parametrize("build,correct", [("passed", "passed")])
def test_final_receipt_requires_build_and_correctness_and_matches_bytes(session, monkeypatch, build, correct):
    service, delivered, records = session
    ablate(service, monkeypatch)
    monkeypatch.setattr(
        CannBench,
        "measure_probe",
        lambda *a, **k: dict(available=correct == "passed", build_status=build, correctness_status=correct),
    )
    value = service.call("profile", {"case_id": "1"})
    if build != "passed" or correct != "passed":
        assert "delivery_source_sha256" not in value
        with pytest.raises(InvalidOperatorOutput):
            check_delivery(service, delivered)
        return
    assert value["delivery_source_sha256"]
    check_delivery(service, delivered)
    assert records["profiling-probe-2"]["result"]["correctness_status"] == "passed"
    check_delivery(service, dict(delivered, **{"project/DELIVERY.md": b"Updated notes"}))
    with pytest.raises(InvalidOperatorOutput, match="Final source"):
        check_delivery(
            service,
            dict(delivered, **{"project/csrc/op_kernel/kernel.cpp": b"later unverified edit"}),
        )


def test_case_probe_before_ablation_must_be_repeated_after_ablation(session, monkeypatch):
    service, delivered, _ = session
    monkeypatch.setattr(
        CannBench,
        "measure_probe",
        lambda *a, **k: dict(available=True, build_status="passed", correctness_status="passed"),
    )
    first = service.call("profile", {"case_id": "1"})
    assert first["measurement_reuse"]["hit"] is False
    assert first["delivery_source_sha256"]
    ablate(service, monkeypatch)
    with pytest.raises(InvalidOperatorOutput):
        check_delivery(service, delivered)
    reused = service.call("profile", {"case_id": "1"})
    assert reused["measurement_reuse"]["hit"] is True
    assert reused["delivery_source_sha256"]
    check_delivery(service, delivered)


def test_worker_does_not_trust_private_measurement_directory(session):
    from corsi.adapters.worker.agentic.cli import launch, normalize_agent

    service, _, _ = session
    state = service.workspace.parent / "state"
    prompt = state / "TASK.md"
    prompt.write_text("Use the named platform tool")
    argv = launch(
        normalize_agent({"command": "isolated-workswarm"}),
        service.workspace,
        state,
        prompt,
        "session",
        tool_arguments=["--corsi-stage-tools", "/tmp/socket", "60"],
    )["argv"]
    trusted = [argv[i + 1] for i, value in enumerate(argv) if value == "--trusted-dir"]
    assert trusted == [str(service.workspace)]
    assert str(service.benchmark.directory) not in trusted


def test_each_tool_reads_current_source_and_filter_requires_latest_digest(session, monkeypatch, tmp_path):
    from corsi.adapters.shared.project_bundle import unpack

    service, delivered, _ = session
    ablate(service, monkeypatch)
    measured = []
    kernel = "project/csrc/op_kernel/kernel.cpp"

    def profile(self, bundle, request, *, timeout):
        root = unpack(bundle, tmp_path / f"measured-{len(measured)}")
        measured.append((root / kernel.removeprefix("project/")).read_bytes())
        return dict(available=True, build_status="passed", correctness_status="passed")

    monkeypatch.setattr(CannBench, "measure_probe", profile)
    first = service.call("profile", {"case_id": "1"})
    changed = dict(delivered, **{kernel: b"edited after profiling"})
    (service.workspace / kernel).write_bytes(changed[kernel])
    with pytest.raises(InvalidOperatorOutput, match="Final source"):
        check_delivery(service, changed)
    second = service.call("profile", {"case_id": "1"})
    assert measured == [b"improved source", b"edited after profiling"]
    assert first["delivery_source_sha256"] != second["delivery_source_sha256"]
    check_delivery(service, changed)


def test_ablation_uses_current_sources_and_rejects_protected_overrides(session, monkeypatch):
    service, _, _ = session
    captured = []

    def compare(benchmark, sources, cases, *, timeout):
        captured.append(sources)
        return dict(available=True, verdict="PASS")

    monkeypatch.setattr("corsi.adapters.benchmark.cannbench.measurements.paired_comparison.measure_pair", compare)
    kernel = "csrc/op_kernel/kernel.cpp"
    args = dict(A={}, B={kernel: "candidate arm"}, descriptions=dict(A="control", B="variant"))
    assert service.call("compare_sources", args)["verdict"] == "PASS"
    assert captured[0]["A"][kernel] == b"improved source"
    assert captured[0]["B"][kernel] == b"candidate arm"
    args["B"] = {"setup.py": "not a kernel"}
    assert service.call("compare_sources", args)["reason"] == "ablation_protected_source_changed"
    (service.workspace / "project/setup.py").write_text("modified host setup")
    args["B"] = {kernel: "candidate arm"}
    assert service.call("compare_sources", args)["reason"] == "ablation_protected_source_changed"
    assert len(captured) == 1


@pytest.mark.parametrize("violation", ["symlink"])
def test_tool_rejects_untrusted_workspace_sources(session, monkeypatch, tmp_path, violation):
    service, _, _ = session

    def unexpected(*args, **kwargs):
        pytest.fail("Untrusted source reached the verifier")

    monkeypatch.setattr(CannBench, "measure_probe", unexpected)
    secret = tmp_path / "outside"
    secret.write_text("private data")
    if violation == "readonly":
        (service.workspace / "context/task.json").write_text("changed")
    elif violation == "hardlink":
        import os

        os.link(secret, service.workspace / "project/link")
    else:
        (service.workspace / "project/link").symlink_to(secret)
    value = service.call("profile", {"case_id": "1"})
    assert value["reason"] == "invalid_request_or_measurement_unavailable"
    assert "private data" not in str(value)


def test_named_tools_share_call_budget(session, monkeypatch):
    service, _, records = session
    service.context.config["profiling"]["max_calls"] = 1
    monkeypatch.setattr(CannBench, "measure_probe", lambda *a, **k: dict(available=True))
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.measurements.public_validation.validate_suite",
        lambda *a, **k: pytest.fail("Verifier ran after the shared budget was exhausted"),
    )
    assert service.call("profile", {"case_id": "1"})["available"]
    assert service.call("validate_public", {})["reason"] == "probe_call_budget_exhausted"
    assert records["profiling-probe-2"]["budget_calls_used"] == 1


def test_tools_stop_after_unconfirmed_remote_dispatch(session, monkeypatch):
    service, _, records = session

    def fail(benchmark, *args, **kwargs):
        dispatch = benchmark.write_evidence("dispatch.json", b'{"identity":"test"}')
        from corsi.contracts.benchmark import AdapterError

        evidence = benchmark.write_evidence("status.json", json.dumps({"dispatch": dispatch}).encode())
        raise AdapterError("unconfirmed", facts={"remote_execution": {"evidence": evidence}})

    monkeypatch.setattr(CannBench, "measure_probe", fail)
    monkeypatch.setattr(
        "corsi.adapters.benchmark.cannbench.measurements.public_validation.validate_suite",
        lambda *a, **k: pytest.fail("Verifier ran after an uncertain dispatch"),
    )
    assert service.call("profile", {"case_id": "1"})["reason"] == "remote_execution_uncertain"
    assert records["profiling-remote-1-uncertain"]["dispatch"]["identity"] == "test"
    assert service.call("validate_public", {})["reason"] == "remote_execution_uncertain"


def test_cached_profile_respects_shared_time_spent_reading_sources(session, monkeypatch):
    from corsi.adapters.benchmark.cannbench import tools

    service, _, _ = session
    now = [service.context.deadline - 50]
    monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: now[0]))
    service.context.config["profiling"]["total_timeout"] = 5
    monkeypatch.setattr(CannBench, "measure_probe", lambda *a, **k: dict(available=True))
    assert service.call("profile", {"case_id": "1"})["available"]
    scan = tools.scan_live

    def slow_scan(*args):
        result = scan(*args)
        now[0] += 6
        return result

    monkeypatch.setattr(tools, "scan_live", slow_scan)
    assert service.call("profile", {"case_id": "1"})["reason"] == "probe_time_budget_exhausted"
