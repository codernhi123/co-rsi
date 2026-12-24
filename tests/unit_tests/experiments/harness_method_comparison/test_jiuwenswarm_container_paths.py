# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep published Linux container paths absolute in authored study configurations."""

import yaml

from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_configurations import configuration


def test_published_linux_container_paths_remain_absolute_after_migration(tmp_path):
    paths = sorted((PROJECT / "examples/swebench").glob("jiuwenswarm-*.yaml"))
    assert paths
    sample_path = tmp_path / "jiuwenswarm-searchqa.yaml"
    sample_path.write_text(
        yaml.safe_dump(configuration(benchmark="searchqa", method="gepa", harness="jiuwenswarm")),
        encoding="utf-8",
    )
    for path in paths:
        authored = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "schema_version" not in authored
        target = authored["target"]
        assert target["kind"] == "agent"
        if target["backend"] == "jiuwenswarm-source":
            assert target["runtime"]["source_environment"].startswith(("/opt/corsi-backends/", "/opt/corsi/"))
        else:
            assert target["backend"] == "jiuwenswarm"
            assert "container_image" not in target["runtime"] or target["runtime"]["container_image"] in {
                "corsi-jiuwenswarm:latest",
                "corsi-jiuwenswarm:arm64",
            }
    authored = yaml.safe_load(sample_path.read_text(encoding="utf-8"))
    assert "schema_version" not in authored
    assert authored["target"]["kind"] == "agent"
    assert authored["target"]["backend"] == "jiuwenswarm"
    assert authored["target"]["environment"] == "/opt/corsi-backends/jiuwenswarm"
