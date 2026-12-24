# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the slimmed container image registry, Dockerfile, compose, and builder."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from corsi.substrate.container import (
    DOCKERFILE,
    IMAGE_SPECS,
    TARGETS,
    ContainerBuildError,
    classify_build_failure,
    collect_build_args,
    ensure_image,
    get_image_spec,
    image_ref,
    input_digest,
    list_images,
    resolve_platform,
    resolve_target,
)

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]


def _make_fake_wheel_package(pkg: Path) -> None:
    runtime = pkg / "substrate" / "container" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "pyproject.toml").write_text('[project]\nname = "corsi"\n', encoding="utf-8")
    (runtime / "Dockerfile").write_text("FROM scratch AS liteagent\n", encoding="utf-8")
    (runtime / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (runtime / "README.md").write_text("# CO-RSI\n", encoding="utf-8")
    (runtime / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")
    (runtime / "Third_Party_Open_Source_Software_Notice.txt").write_text("Notice\n", encoding="utf-8")
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")


def test_registry_contains_only_optional_liteagent_target() -> None:
    assert [spec.target for spec in IMAGE_SPECS] == ["liteagent"]
    assert TARGETS == {"corsi-liteagent:latest": "liteagent"}
    assert get_image_spec("liteagent").aliases == ("corsi-liteagent:latest",)
    assert resolve_target("corsi-liteagent:latest") == "liteagent"
    assert [item["target"] for item in list_images()] == ["liteagent"]

    for removed in (
        "framework",
        "corsi-corsi:latest",
        "jiuwenswarm",
        "corsi-jiuwenswarm:latest",
        "codex",
        "corsi-codex:0.172.0",
        "corsi-codex:latest",
        "dsh",
        "corsi-dsh:0.2.2rc2",
        "pi",
        "corsi-pi:1.6.0",
        "claude",
        "corsi-claude:2.1.332",
    ):
        with pytest.raises(ValueError, match="Unknown managed container target"):
            get_image_spec(removed)


def test_dockerfile_and_compose_are_slimmed_to_liteagent_only() -> None:
    dockerfile_text = (_REPO_ROOT / DOCKERFILE).read_text(encoding="utf-8")
    from_lines = [line.strip() for line in dockerfile_text.splitlines() if line.strip().upper().startswith("FROM ")]
    assert len(from_lines) == 1
    assert from_lines[0].endswith("AS liteagent")
    for forbidden in ("jiuwenswarm", "codex", "dsh", "claude", "node", "npm", "apt-get", "git"):
        assert forbidden not in dockerfile_text.lower()

    compose_data = yaml.safe_load((_REPO_ROOT / "compose.yaml").read_text(encoding="utf-8"))
    services = compose_data["services"]
    assert list(services.keys()) == ["corsi-liteagent"]
    svc = services["corsi-liteagent"]
    assert svc["image"] == "corsi-liteagent:latest"
    assert svc["build"]["target"] == "liteagent"
    assert svc["profiles"] == ["liteagent"]


def test_liteagent_build_cache_platform_and_diagnostics(tmp_path: Path) -> None:
    pkg = tmp_path / "site-packages" / "corsi"
    _make_fake_wheel_package(pkg)
    digest = input_digest(root=None, package_dir=pkg)
    ref = image_ref("liteagent", digest=digest, platform="linux/arm64")

    assert resolve_platform("liteagent", "linux/arm64") == "linux/arm64"
    assert resolve_platform("liteagent", "linux/arm64", override="linux/amd64") == "linux/amd64"
    assert collect_build_args(
        {
            "UV_DEFAULT_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "APT_MIRROR": "https://ignored",
            "NPM_CONFIG_REGISTRY": "https://ignored",
        }
    ) == {
        "UV_DEFAULT_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
    }

    stage, recovery = classify_build_failure(
        "uv sync failed contacting pypi",
        target="liteagent",
        platform="linux/arm64",
    )
    assert stage == "uv_sync"
    assert "corsi image build liteagent --platform linux/arm64" in recovery

    built_state: dict[str, dict] = {}
    commands: list[list[str]] = []

    def run_fn(command: list[str], **_kwargs) -> None:
        commands.append(command)
        assert "--build-context" not in command
        built_state[ref] = {
            "Id": "sha256:liteagent-built",
            "Os": "linux",
            "Architecture": "arm64",
            "Config": {"Labels": {"org.corsi.source": digest, "org.opencontainers.image.version": "0.1.0"}},
        }

    first = ensure_image(
        "liteagent",
        platform="linux/arm64",
        root=None,
        package_dir=pkg,
        cache_dir=tmp_path / "locks",
        release_version="0.1.0",
        inspect_fn=built_state.get,
        docker_fn=lambda *_a, **_k: "buildx",
        run_fn=run_fn,
    )
    assert first is not None and first["cached"] is False
    assert len(commands) == 1

    second = ensure_image(
        "liteagent",
        platform="linux/arm64",
        root=None,
        package_dir=pkg,
        cache_dir=tmp_path / "locks",
        release_version="0.1.0",
        inspect_fn=built_state.get,
        docker_fn=lambda *_a, **_k: "buildx",
        run_fn=lambda *_a, **_k: pytest.fail("Cached liteagent image must be reused"),
    )
    assert second is not None and second["cached"] is True

    with pytest.raises(ContainerBuildError) as offline_exc:
        ensure_image(
            "liteagent",
            platform="linux/amd64",
            root=None,
            package_dir=pkg,
            cache_dir=tmp_path / "locks",
            offline=True,
            release_version="0.1.0",
            inspect_fn=lambda _ref: None,
            docker_fn=lambda *_a, **_k: "buildx",
        )
    assert offline_exc.value.stage == "offline_cache_miss"
