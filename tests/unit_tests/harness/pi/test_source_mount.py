# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PI candidate import resolves dependencies from its pinned install."""


def test_pi_source_mount_resolves_dependencies_from_the_pinned_install(tmp_path, monkeypatch):
    import io
    import tarfile

    from corsi.harness.pi import source
    from corsi.harness.source_artifact import sha256_file

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as stream:
        info = tarfile.TarInfo("dist/cli.js")
        data = b"candidate CLI bytes"
        info.size = len(data)
        stream.addfile(info, io.BytesIO(data))
    artifact = tmp_path / "candidate.tar"
    artifact.write_bytes(buf.getvalue())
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
