# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Input-resource and backend field checks without running a Recipe."""

from corsi.application.doctor import failed, input_resource_checks


def test_generated_exemption_exact_and_only_before_preparation(tmp_path):
    resource = dict(field="dataset", path=str(tmp_path / "future"), kind="file")
    resources = {"evaluation.benchmark": [resource]}
    generated = [dict(resource, field="evaluation.benchmark.config.dataset")]
    before = input_resource_checks({}, resources, generated=generated)
    assert before[0]["status"] == "skip" and not failed(before)
    assert failed(input_resource_checks({}, resources))
    assert failed(input_resource_checks({}, resources, generated=[dict(generated[0], field="other")]))
    (tmp_path / "future").write_text("{}")
    assert input_resource_checks({}, resources)[0]["status"] == "pass"
    assert input_resource_checks({}, resources, resume=True)[0]["status"] == "skip"


def test_directory_permissions_and_no_mutation(tmp_path, monkeypatch):
    import corsi.application.doctor as doctor

    resources = {"target.adapter": [dict(field="folder", path=str(tmp_path), kind="directory")]}
    monkeypatch.setattr(doctor.os, "access", lambda path, mode: False)
    result = input_resource_checks({}, resources)
    assert result[0]["status"] == "fail"
    assert result[0]["evidence"]["failures"][0]["reason"] == "Required input is not readable or accessible"
    assert list(tmp_path.iterdir()) == []


def test_native_backend_still_checks_its_declared_runtime_fields(tmp_path):
    from corsi.application.doctor import environment_checks

    config = dict(
        target=dict(
            adapter=dict(
                module="corsi.adapters.target.harness.legacy",
                name="SnapshotHarness",
                config=dict(backend="liteagent", python_executable=str(tmp_path / "missing")),
            )
        )
    )
    result = next(c for c in environment_checks(config) if c["id"] == "agent.backend")
    assert result["status"] == "fail"
    assert "python_executable" in result["evidence"]["missing"]


def test_declared_file_rejects_missing_path_and_directory(tmp_path):
    path = tmp_path / "input.json"
    resources = {"target.adapter": [dict(field="dataset_path", path=str(path), kind="file")]}

    [missing] = input_resource_checks({}, resources)
    assert missing["status"] == "fail"
    field = "target.adapter.config.dataset_path"
    assert missing["evidence"]["failures"] == [
        dict(field=field, kind="file", reason="Required input does not exist"),
    ]

    path.mkdir()
    [directory] = input_resource_checks({}, resources)
    assert directory["status"] == "fail"
    assert directory["evidence"]["failures"] == [
        dict(field=field, kind="file", reason="Expected a regular file"),
    ]


def test_missing_worker_credential_does_not_create_output(recipe_config, tmp_path, monkeypatch):
    from corsi.application.doctor import environment_checks
    from corsi.kernel.recipe import normalize_recipe

    config = normalize_recipe(recipe_config, base_dir=tmp_path, components=False).config
    config["worker"]["client"]["config"]["api_key_env"] = "CORSI_TEST_MISSING"
    monkeypatch.delenv("CORSI_TEST_MISSING", raising=False)
    output = tmp_path / "out"

    checks = environment_checks(config, run_dir=output)

    credentials = next(check for check in checks if check["id"] == "model.credentials")
    assert credentials["status"] == "fail"
    assert credentials["evidence"]["CORSI_TEST_MISSING"] is False
    assert not output.exists()
