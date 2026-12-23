# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PI candidate import resolves dependencies from its pinned install."""


def test_pi_source_mount_resolves_dependencies_from_the_pinned_install(tmp_path, monkeypatch):
    from corsi.harness.pi import source
    from corsi.harness.source_artifact import sha256_file
    from tests.support.sandbox_broker import archive

    artifact = tmp_path / "candidate.tar"
    artifact.write_bytes(archive("dist/cli.js", b"candidate CLI bytes"))
    install = tmp_path / "install"
    (install / "node_modules").mkdir(parents=True)
    dependency = install / "node_modules/locked-package"
    dependency.write_text("pinned dependency")
    monkeypatch.setattr(source, "ARTIFACT", artifact)
    descriptor = {"key": "a" * 64, "sha256": sha256_file(artifact)}

    runtime = source.checked_runtime(descriptor, tmp_path, install)

    assert (runtime / "dist/cli.js").read_bytes() == b"candidate CLI bytes"
    assert (runtime / "node_modules/locked-package").resolve() == dependency
    assert (runtime / "node_modules/locked-package").read_text() == "pinned dependency"
