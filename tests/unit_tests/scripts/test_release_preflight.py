# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for scripts/release_preflight.py helpers and guardrails."""

from __future__ import annotations

import json
import re
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from scripts import release_preflight

pytestmark = pytest.mark.unit


def _write_wheel(
    path: Path,
    *,
    include_license: bool = True,
    requires_python: str = ">=3.11,<3.14",
    extra_entries: tuple[str, ...] = (),
) -> Path:
    meta_lines = [
        "Metadata-Version: 2.3",
        "Name: corsi",
        "Version: 0.1.0",
        "Description-Content-Type: text/markdown",
        "Project-URL: Homepage, https://openjiuwen.com",
        "Project-URL: Repository, https://gitcode.com/openJiuwen/co-rsi.git",
        "Classifier: Development Status :: 4 - Beta",
    ]
    if requires_python:
        meta_lines.append(f"Requires-Python: {requires_python}")
    metadata = "\n".join(meta_lines) + "\n\n# CO-RSI\n"
    with zipfile.ZipFile(path, "w") as archive:
        for entry in (*release_preflight.REQUIRED_WHEEL_ENTRIES, *extra_entries):
            archive.writestr(entry, "# stub\n")
        archive.writestr("corsi-0.1.0.dist-info/METADATA", metadata)
        if include_license:
            for suffix in release_preflight.REQUIRED_LICENSE_ENTRIES:
                archive.writestr(f"corsi-0.1.0{suffix}", "license\n")
    return path


def test_parse_args_defaults_and_release_flags() -> None:
    defaults = release_preflight._parse_args([])
    assert defaults.mode is None
    assert defaults.dist_dir is None
    assert defaults.online is False
    assert defaults.python_versions is None
    assert defaults.require_twine is False

    parsed = release_preflight._parse_args(
        [
            "--mode",
            "release",
            "--dist-dir",
            "dist",
            "--online",
            "--python-versions",
            "3.11,3.12,3.13",
        ]
    )
    assert parsed.mode == "release"
    assert parsed.dist_dir == Path("dist")
    assert parsed.online is True
    assert release_preflight._parse_python_versions(parsed.python_versions) == ("3.11", "3.12", "3.13")


def test_audit_wheel_checks_licenses_and_requires_python(tmp_path: Path) -> None:
    valid = _write_wheel(tmp_path / "valid.whl")
    release_preflight.audit_wheel(valid)

    reordered = _write_wheel(tmp_path / "reordered.whl", requires_python="<3.14,>=3.11")
    release_preflight.audit_wheel(reordered)

    no_lic = _write_wheel(tmp_path / "no_lic.whl", include_license=False)
    with pytest.raises(RuntimeError, match="missing required license metadata"):
        release_preflight.audit_wheel(no_lic)

    no_py = _write_wheel(tmp_path / "no_py.whl", requires_python="")
    with pytest.raises(RuntimeError, match="Requires-Python"):
        release_preflight.audit_wheel(no_py)


def test_check_twine_behavior_when_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(release_preflight.shutil, "which", lambda name: None)
    wheel = tmp_path / "corsi-0.1.0-py3-none-any.whl"
    sdist = tmp_path / "corsi-0.1.0.tar.gz"
    wheel.write_bytes(b"w")
    sdist.write_bytes(b"s")

    release_preflight.check_twine(wheel, sdist, required=False, online=False, uv_bin="uv")

    with pytest.raises(RuntimeError, match="twine executable not found"):
        release_preflight.check_twine(wheel, sdist, required=True, online=False, uv_bin="uv")


def test_main_release_mode_fails_fast_on_develop_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / "corsi").mkdir(parents=True)
    for asset in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "Third_Party_Open_Source_Software_Notice.txt"):
        shutil.copy2(release_preflight.ROOT / asset, fake_repo / asset)
    pyproject_path = fake_repo / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    pyproject_path.write_text(
        re.sub(r'mode = "(?:develop|release)"', 'mode = "develop"', pyproject_text, count=1),
        encoding="utf-8",
    )
    (fake_repo / "corsi" / "__init__.py").write_text('__version__ = "0.1.0.dev0"\n', encoding="utf-8")

    called = {"build": False}

    def _unexpected_build(*args, **kwargs):
        called["build"] = True
        raise AssertionError("build_distributions must not run when dependency mode audit fails")

    monkeypatch.setattr(release_preflight, "ROOT", fake_repo)
    monkeypatch.setattr(release_preflight, "build_distributions", _unexpected_build)
    with pytest.raises(RuntimeError, match="Dependency mode audit failed"):
        release_preflight.main(["--mode", "release"])
    assert called["build"] is False


def test_discovered_algorithms_match_live_directory() -> None:
    algo_dir = release_preflight.ROOT / "corsi" / "algorithm"
    actual = tuple(sorted(p.name for p in algo_dir.iterdir() if p.is_dir() and not p.name.startswith("__")))
    assert release_preflight.ALL_ALGORITHMS == actual
    assert set(release_preflight.GA_ALGORITHMS) < set(release_preflight.ALL_ALGORITHMS)
    assert len(release_preflight.EXPERIMENTAL_ALGORITHMS) == len(actual) - len(release_preflight.GA_ALGORITHMS)


def test_discovered_examples_and_kinds_react_dynamically_to_catalog(tmp_path: Path) -> None:
    assert release_preflight.GA_EXAMPLES
    assert {"agent", "workspace"} <= set(release_preflight.GA_EXAMPLES_BY_KIND)
    assert set(release_preflight.GA_EXAMPLES) <= set(release_preflight.EXPECTED_FETCH_EXAMPLES)

    catalog_dir = tmp_path / "corsi" / "application" / "catalog"
    catalog_dir.mkdir(parents=True)
    (catalog_dir / "catalog.yaml").write_text(
        "examples:\n"
        "  alpha:\n"
        "    distribution: fetch\n"
        "    maturity: GA\n"
        "    target_kind: agent\n"
        "  beta:\n"
        "    distribution: fetch\n"
        "    maturity: Experimental\n"
        "    target_kind: agent\n"
        "  gamma:\n"
        "    distribution: fetch\n"
        "    maturity: GA\n"
        "    target_kind: workspace\n",
        encoding="utf-8",
    )
    assert release_preflight._discover_fetch_examples(tmp_path) == frozenset({"alpha", "beta", "gamma"})
    assert release_preflight._discover_ga_examples(tmp_path) == ("alpha", "gamma")
    assert release_preflight._discover_ga_example_kinds(tmp_path) == {
        "agent": ("alpha",),
        "workspace": ("gamma",),
    }


@pytest.mark.parametrize("forbidden", ("corsi/harness/AGENTS.md", "corsi/harness/CLAUDE.md"))
def test_audit_wheel_blocks_internal_dev_docs_and_keeps_seed_agents(tmp_path: Path, forbidden: str) -> None:
    valid = _write_wheel(tmp_path / "clean.whl")
    release_preflight.audit_wheel(valid)

    bad = _write_wheel(tmp_path / f"bad-{Path(forbidden).stem}.whl", extra_entries=(forbidden,))
    with pytest.raises(RuntimeError, match="forbidden internal dev docs"):
        release_preflight.audit_wheel(bad)


@pytest.mark.parametrize("asset", sorted(release_preflight.FORBIDDEN_RUNTIME_ASSET_ENTRIES))
def test_audit_wheel_blocks_bundled_runtime_root_assets(tmp_path: Path, asset: str) -> None:
    bad = _write_wheel(tmp_path / f"bad-runtime-{Path(asset).name}.whl", extra_entries=(asset,))
    with pytest.raises(RuntimeError, match="CONTAINER_NO_FRAMEWORK_BASE"):
        release_preflight.audit_wheel(bad)


def test_audit_wheel_blocks_dockerfiles_and_raw_frontend(tmp_path: Path) -> None:
    assert len(release_preflight.SUBPACKAGES) == 12
    assert "mcp" in release_preflight.SUBPACKAGES
    assert len(release_preflight.PUBLIC_CLI_COMMANDS) == 16
    assert "image" not in release_preflight.PUBLIC_CLI_COMMANDS

    bad_df = _write_wheel(tmp_path / "bad-dockerfile.whl", extra_entries=("corsi/harness/liteagent.Dockerfile",))
    with pytest.raises(RuntimeError, match="must not contain Dockerfiles"):
        release_preflight.audit_wheel(bad_df)

    bad_fe = _write_wheel(tmp_path / "bad-frontend.whl", extra_entries=("corsi/lab/frontend/package.json",))
    with pytest.raises(RuntimeError, match=r"corsi/lab/frontend/"):
        release_preflight.audit_wheel(bad_fe)


def test_audit_sdist_checks_changelog_root_files_and_dockerfile(tmp_path: Path) -> None:
    def _build_sdist(dest: Path, names: tuple[str, ...]) -> Path:
        src_dir = tmp_path / dest.stem
        src_dir.mkdir()
        for name in names:
            target = src_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("ok\n", encoding="utf-8")
        with tarfile.open(dest, "w:gz") as archive:
            for name in names:
                archive.add(src_dir / name, arcname=f"corsi-0.1.0/{name}")
        return dest

    valid_sdist = _build_sdist(tmp_path / "valid.tar.gz", release_preflight.REQUIRED_SDIST_FILES)
    release_preflight.audit_sdist(valid_sdist)

    without_changelog = tuple(item for item in release_preflight.REQUIRED_SDIST_FILES if item != "CHANGELOG.md")
    bad_sdist = _build_sdist(tmp_path / "missing-changelog.tar.gz", without_changelog)
    with pytest.raises(RuntimeError, match="CHANGELOG.md"):
        release_preflight.audit_sdist(bad_sdist)

    without_dockerfile = tuple(
        item for item in release_preflight.REQUIRED_SDIST_FILES if item != "containers/liteagent.Dockerfile"
    )
    bad_df_sdist = _build_sdist(tmp_path / "missing-dockerfile.tar.gz", without_dockerfile)
    with pytest.raises(RuntimeError, match=r"containers/liteagent\.Dockerfile"):
        release_preflight.audit_sdist(bad_df_sdist)


def test_liteagent_dockerfile_guards_mirror_and_proxy_args() -> None:
    dockerfile = release_preflight.ROOT / "containers" / "liteagent.Dockerfile"
    text = dockerfile.read_text(encoding="utf-8")
    expected_vars = (
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    )
    for var in expected_vars:
        assert f"ARG {var}" in text
        assert f'ARG {var}=""' not in text

    run_blocks = [block for block in text.split("\nRUN ")[1:]]
    assert len(run_blocks) == 2
    for block in run_blocks:
        for var in expected_vars:
            assert f"unset {var}" in block


def test_parse_args_accepts_evidence_dir() -> None:
    parsed = release_preflight._parse_args(["--evidence-dir", "/tmp/ev"])
    assert parsed.evidence_dir == Path("/tmp/ev")


def test_source_snapshot_detects_manifest_or_lock_drift(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'corsi'\n", encoding="utf-8")
    uv_lock = tmp_path / "uv.lock"
    uv_lock.write_text("version = 1\n", encoding="utf-8")

    before = release_preflight.capture_source_snapshot(tmp_path)
    release_preflight.assert_source_snapshot_unchanged(tmp_path, before)

    assert (
        release_preflight._redact_remote_url("https://user:secret@gitcode.com/openJiuwen/co-rsi.git")
        == "https://gitcode.com/openJiuwen/co-rsi.git"
    )

    uv_lock.write_text("version = 2\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="uv_lock_sha256"):
        release_preflight.assert_source_snapshot_unchanged(tmp_path, before)


def test_smoke_test_pip_install_invokes_pip_install_and_pip_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorded: list[list[str]] = []

    def _fake_run(argv, *, cwd, env=None, check=True):
        recorded.append(argv)
        return None

    monkeypatch.setattr(release_preflight, "_run", _fake_run)
    wheel = tmp_path / "corsi-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")

    release_preflight.smoke_test_pip_install(wheel, tmp_path / "scratch")

    assert len(recorded) == 5
    assert recorded[0][1:3] == ["-m", "venv"]
    assert recorded[1][1:5] == ["-m", "pip", "install", "--no-cache-dir"]
    assert recorded[1][5] == str(wheel)
    assert recorded[2][1:4] == ["-m", "pip", "check"]
    assert recorded[3][1] == "-c"
    assert recorded[4][1] == "--version"


def test_write_evidence_manifest_records_sizes_hashes_and_pip_status(tmp_path: Path) -> None:
    wheel = tmp_path / "corsi-0.1.0-py3-none-any.whl"
    sdist = tmp_path / "corsi-0.1.0.tar.gz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes-longer")
    snapshot = {
        "head_sha": "abc123",
        "remotes": {"origin": "https://gitcode.com/openJiuwen/co-rsi.git"},
        "pyproject_sha256": "p1",
        "uv_lock_sha256": "u1",
    }

    manifest_path = release_preflight.write_evidence_manifest(
        tmp_path / "evidence",
        snapshot=snapshot,
        wheel_path=wheel,
        sdist_path=sdist,
        uv_bin="uv",
        online=False,
        mode="release",
        python_versions=("3.11", "3.13"),
        pip_track_status="SKIPPED_OFFLINE",
    )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["head_sha"] == "abc123"
    assert data["wheel"]["size_bytes"] == len(b"wheel-bytes")
    assert data["sdist"]["size_bytes"] == len(b"sdist-bytes-longer")
    assert data["checks"]["uv_pip_check"] == "PASS"
    assert data["checks"]["standard_pip_install_and_check"] == "SKIPPED_OFFLINE"
    assert data["python_versions"] == ["3.11", "3.13"]


def test_validate_uv_lock_and_catalog_static_guards(tmp_path: Path) -> None:
    import yaml

    # Real repo passes all three static guards (offline uv.lock check).
    release_preflight.validate_uv_lock(release_preflight.ROOT, online=False)
    assert release_preflight.validate_catalog_recipes(release_preflight.ROOT)
    assert release_preflight.validate_catalog_container_probes(release_preflight.ROOT)

    # Bare docker probe on container_image is rejected.
    bad_cat = tmp_path / "corsi" / "application" / "catalog"
    bad_cat.mkdir(parents=True)
    (bad_cat / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "examples": {
                    "shell_container": {
                        "readiness_tier": "container_image",
                        "preflight_probes": [{"kind": "binary", "name": "docker"}],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="bare docker probe"):
        release_preflight.validate_catalog_container_probes(tmp_path)

    # Concrete arch_images docker_image probe passes.
    (bad_cat / "catalog.yaml").write_text(
        yaml.safe_dump(
            {
                "examples": {
                    "pinned_container": {
                        "readiness_tier": "container_image",
                        "preflight_probes": [
                            {"kind": "binary", "name": "docker"},
                            {"kind": "docker_image", "arch_images": {"arm64": "py@sha256:a", "amd64": "py@sha256:b"}},
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert release_preflight.validate_catalog_container_probes(tmp_path) == ["pinned_container"]

    # Non-recipe file referenced as catalog recipe is rejected.
    bad_recipe = tmp_path / "examples" / "demo" / "rsi-lab-artifact.yaml"
    bad_recipe.parent.mkdir(parents=True)
    bad_recipe.write_text("runner: demo-product\ntitle: Demo\n", encoding="utf-8")
    (bad_cat / "catalog.yaml").write_text(
        yaml.safe_dump({"examples": {"demo": {"recipe": "examples/demo/rsi-lab-artifact.yaml"}}}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="failed to parse"):
        release_preflight.validate_catalog_recipes(tmp_path)

    # Missing uv.lock raises FileNotFoundError.
    with pytest.raises(FileNotFoundError, match=r"uv\.lock"):
        release_preflight.validate_uv_lock(tmp_path, online=False)
