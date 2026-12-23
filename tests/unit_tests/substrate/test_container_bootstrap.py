# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify source/wheel container context resolution, build cache, locking, mirrors, and staged diagnostics."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from corsi.substrate.container import (
    ContainerBuildError,
    classify_build_failure,
    collect_build_args,
    ensure_image,
    image_ref,
    input_digest,
    list_images,
    resolve_platform,
)
from corsi.substrate.sandbox import local_broker

pytestmark = pytest.mark.unit


def _make_fake_wheel_package(pkg: Path) -> None:
    runtime = pkg / "substrate" / "container" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "pyproject.toml").write_text('[project]\nname = "corsi"\n', encoding="utf-8")
    (runtime / "Dockerfile").write_text("FROM scratch AS framework\n", encoding="utf-8")
    (runtime / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (runtime / "README.md").write_text("# CO-RSI\n", encoding="utf-8")
    (runtime / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")
    (runtime / "Third_Party_Open_Source_Software_Notice.txt").write_text("Notice\n", encoding="utf-8")
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (pkg / "__pycache__").mkdir(exist_ok=True)
    (pkg / "__pycache__" / "ignored.pyc").write_bytes(b"pyc")
    (pkg / ".env").write_text("SECRET=skip\n", encoding="utf-8")
    (pkg / ".env.example").write_text("SECRET=\n", encoding="utf-8")


def test_wheel_mode_materializes_complete_build_context_and_reuses_digest_cache(tmp_path):
    pkg = tmp_path / "site-packages" / "corsi"
    _make_fake_wheel_package(pkg)

    digest = input_digest(root=None, package_dir=pkg)
    ref = image_ref("framework", digest=digest, platform="linux/arm64")
    built_state: dict[str, dict] = {}
    commands: list[list[str]] = []

    def inspect_fn(name: str) -> dict | None:
        return built_state.get(name)

    def docker_fn(*args: str, optional: bool = False) -> str | None:
        return "buildx v0.18"

    def run_fn(command: list[str], **_kwargs) -> None:
        commands.append(command)
        context = Path(command[-1])
        assert (context / "pyproject.toml").is_file()
        assert (context / "uv.lock").is_file()
        assert (context / "README.md").is_file()
        assert (context / "LICENSE").is_file()
        assert (context / "Third_Party_Open_Source_Software_Notice.txt").is_file()
        for root_asset in (
            "pyproject.toml",
            "uv.lock",
            "README.md",
            "LICENSE",
            "Third_Party_Open_Source_Software_Notice.txt",
        ):
            assert not (context / "corsi" / "substrate" / "container" / "runtime" / root_asset).exists()
        assert (context / "corsi" / "__init__.py").is_file()
        assert (context / "corsi" / ".env.example").is_file()
        assert not (context / "corsi" / ".env").exists()
        assert not (context / "corsi" / "__pycache__").exists()
        assert command[command.index("--file") + 1] == context / "corsi/substrate/container/runtime/Dockerfile"
        built_state[ref] = {
            "Id": "sha256:wheel-built",
            "Os": "linux",
            "Architecture": "arm64",
            "Config": {"Labels": {"org.corsi.source": digest, "org.opencontainers.image.version": "0.1.0"}},
        }

    first = ensure_image(
        "framework",
        platform="linux/arm64",
        root=None,
        package_dir=pkg,
        cache_dir=tmp_path / "locks",
        release_version="0.1.0",
        env={
            "CORSI_APT_MIRROR": "https://mirrors.tuna.tsinghua.edu.cn/debian",
            "UV_DEFAULT_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
        },
        inspect_fn=inspect_fn,
        docker_fn=docker_fn,
        run_fn=run_fn,
    )
    assert first is not None
    assert first["cached"] is False
    assert first["image_id"] == "sha256:wheel-built"
    assert len(commands) == 1
    assert "--build-arg" in commands[0]
    assert "APT_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian" in commands[0]
    assert "UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple" in commands[0]
    assert "HTTPS_PROXY=http://127.0.0.1:7890" in commands[0]

    # Mirror/proxy env must not alter content digest, and second run hits local cache without running docker build
    assert input_digest(root=None, package_dir=pkg) == digest
    second = ensure_image(
        "framework",
        platform="linux/arm64",
        root=None,
        package_dir=pkg,
        cache_dir=tmp_path / "locks",
        release_version="0.1.0",
        inspect_fn=inspect_fn,
        docker_fn=docker_fn,
        run_fn=lambda *_args, **_kwargs: pytest.fail("Second run must reuse cached image"),
    )
    assert second is not None
    assert second["cached"] is True
    assert second["image_id"] == "sha256:wheel-built"


def test_concurrent_builds_deduplicate_under_file_lock(tmp_path):
    pkg = tmp_path / "site-packages" / "corsi"
    _make_fake_wheel_package(pkg)
    digest = input_digest(root=None, package_dir=pkg)
    ref = image_ref("framework", digest=digest, platform="linux/amd64")

    built: dict[str, dict] = {}
    build_count = 0
    started = threading.Event()
    errors: list[BaseException] = []

    def inspect_fn(name: str) -> dict | None:
        return built.get(name)

    def run_fn(_cmd: list[str], **_kwargs) -> None:
        nonlocal build_count
        build_count += 1
        started.set()
        time.sleep(0.15)
        built[ref] = {
            "Id": "sha256:shared",
            "Os": "linux",
            "Architecture": "amd64",
            "Config": {"Labels": {"org.corsi.source": digest, "org.opencontainers.image.version": "0.1.0"}},
        }

    def worker() -> None:
        try:
            res = ensure_image(
                "framework",
                platform="linux/amd64",
                root=None,
                package_dir=pkg,
                cache_dir=tmp_path / "locks",
                release_version="0.1.0",
                inspect_fn=inspect_fn,
                docker_fn=lambda *_a, **_k: "buildx",
                run_fn=run_fn,
            )
            assert res is not None and res["image_id"] == "sha256:shared"
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t1.start()
    assert started.wait(timeout=3)
    t2 = threading.Thread(target=worker)
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    assert build_count == 1


def test_platform_resolution_mirrors_and_staged_build_diagnostics(tmp_path):
    assert resolve_platform("jiuwenswarm", "linux/arm64") == "linux/amd64"
    assert resolve_platform("framework", "linux/arm64", override="linux/amd64") == "linux/amd64"
    assert {item["target"] for item in list_images()} >= {"framework", "jiuwenswarm", "codex", "dsh", "pi", "claude"}
    assert collect_build_args({"NPM_CONFIG_REGISTRY": "https://registry.npmmirror.com"}) == {
        "NPM_CONFIG_REGISTRY": "https://registry.npmmirror.com"
    }

    for sample, expected_stage in (
        ("apt-get update: unable to fetch some archives", "apt_install"),
        ("uv sync failed connecting to pypi", "uv_sync"),
        ("npm ci network error", "npm_install"),
        ("tls handshake timed out", "network_or_mirror"),
    ):
        stage, recovery = classify_build_failure(sample, target="framework", platform="linux/amd64")
        assert stage == expected_stage
        assert "corsi image build framework --platform linux/amd64" in recovery

    pkg = tmp_path / "site-packages" / "corsi"
    _make_fake_wheel_package(pkg)
    with pytest.raises(ContainerBuildError) as offline_exc:
        ensure_image(
            "framework",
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
    assert "corsi image build framework" in offline_exc.value.recovery_command

    with pytest.raises(ContainerBuildError) as build_exc:
        ensure_image(
            "framework",
            platform="linux/amd64",
            root=None,
            package_dir=pkg,
            cache_dir=tmp_path / "locks",
            release_version="0.1.0",
            inspect_fn=lambda _ref: None,
            docker_fn=lambda *_a, **_k: "buildx",
            run_fn=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("uv sync failed contacting pypi")),
        )
    assert build_exc.value.stage == "uv_sync"
    assert "UV_DEFAULT_INDEX" in build_exc.value.recovery_command


def test_local_broker_image_builds_locally_without_source_checkout_or_registry(tmp_path, monkeypatch):
    digest = input_digest(root=None)
    ref = image_ref("framework", digest=digest, platform="linux/arm64")
    monkeypatch.setenv("CORSI_RUNTIME_DIR", str(tmp_path / "broker-cache"))
    monkeypatch.delenv("CORSI_IMAGE_REPOSITORY", raising=False)

    built_images: dict[str, dict] = {}
    monkeypatch.setattr(local_broker, "inspect_image", lambda name: built_images.get(name))
    monkeypatch.setattr(local_broker, "docker", lambda *args, **_kw: "buildx")

    def fake_build(command: list[str], **_kwargs) -> None:
        context = Path(command[-1])
        assert (context / "pyproject.toml").is_file()
        assert (context / "uv.lock").is_file()
        built_images[ref] = {
            "Id": "wheel-local-image-id",
            "Os": "linux",
            "Architecture": "arm64",
            "Config": {
                "Labels": {
                    "org.corsi.source": digest,
                    "org.opencontainers.image.version": local_broker.version("corsi"),
                }
            },
        }

    monkeypatch.setattr(local_broker, "run_supervised", fake_build)
    assert local_broker.image("framework", "linux/arm64", None, digest, lambda: False, False, probe=False) == (
        "wheel-local-image-id"
    )
