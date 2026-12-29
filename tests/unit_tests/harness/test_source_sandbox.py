# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for host toolchain preflight and os_light isolated Harness source builds."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.harness import node_source, source_sandbox
from corsi.harness.codex.source import build as codex_build
from corsi.harness.dsh.source import build as dsh_build
from corsi.harness.pi.source import build as pi_build

pytestmark = pytest.mark.unit


def test_host_platform_supported_and_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(source_sandbox._platform, "machine", lambda: "x86_64")
    assert source_sandbox.host_platform() == ("linux", "amd64", "linux/amd64")

    monkeypatch.setattr(source_sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(source_sandbox._platform, "machine", lambda: "arm64")
    assert source_sandbox.host_platform() == ("darwin", "arm64", "darwin/arm64")

    monkeypatch.setattr(source_sandbox.sys, "platform", "win32")
    with pytest.raises(ValueError, match="Unsupported host platform"):
        source_sandbox.host_platform()

    monkeypatch.setattr(source_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(source_sandbox._platform, "machine", lambda: "riscv64")
    with pytest.raises(ValueError, match="Unsupported host architecture"):
        source_sandbox.host_platform()


def test_parse_major_version_handles_common_cli_formats() -> None:
    assert source_sandbox.parse_major_version("v24.22.3") == 24
    assert source_sandbox.parse_major_version("11.28.5") == 11
    assert source_sandbox.parse_major_version("rustc 1.99.1 (abc123 2026-01-01)") == 1
    assert source_sandbox.parse_major_version("unknown") is None


def test_require_host_tool_reports_missing_with_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_sandbox.shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="install cargo"):
        source_sandbox.require_host_tool("cargo", install_hint="install cargo")


def test_require_host_tool_preserves_multicall_symlink_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "rustup"
    target.write_text("#!/bin/sh\necho 'cargo 1.99.1'\n", encoding="utf-8")
    target.chmod(0o755)
    shim = tmp_path / "cargo"
    shim.symlink_to(target)
    monkeypatch.setattr(source_sandbox.shutil, "which", lambda name: str(shim) if name == "cargo" else None)
    resolved, version = source_sandbox.require_host_tool("cargo")
    assert resolved == str(shim)
    assert Path(resolved).name == "cargo"
    assert version == "cargo 1.99.1"


def test_build_isolated_argv_online_passthrough(tmp_path: Path) -> None:
    wrapped = source_sandbox.build_isolated_argv(
        ["cargo", "build"],
        cwd=tmp_path,
        writable_dirs=(tmp_path,),
        online=True,
    )
    assert wrapped == ["cargo", "build"]


def test_build_isolated_argv_linux_bwrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_rustup = tmp_path / "custom-rustup"
    custom_rustup.mkdir()
    extra_src = tmp_path / "src-ro"
    extra_src.mkdir()
    monkeypatch.setenv("RUSTUP_HOME", str(custom_rustup))
    monkeypatch.setattr(source_sandbox, "host_platform", lambda: ("linux", "amd64", "linux/amd64"))
    monkeypatch.setattr(source_sandbox, "check_os_light_available", lambda: "/usr/bin/bwrap")
    wrapped = source_sandbox.build_isolated_argv(
        ["cargo", "build", "--offline"],
        cwd=tmp_path,
        writable_dirs=(tmp_path,),
        extra_read_paths=(extra_src,),
        online=False,
    )
    assert wrapped[0] == "/usr/bin/bwrap"
    assert not any(wrapped[i : i + 3] == ["--ro-bind", "/", "/"] for i in range(len(wrapped) - 2))
    assert any(wrapped[i : i + 3] == ["--ro-bind-try", "/usr", "/usr"] for i in range(len(wrapped) - 2))
    rustup_real = str(custom_rustup.resolve())
    extra_real = str(extra_src.resolve())
    assert any(wrapped[i : i + 3] == ["--ro-bind", rustup_real, rustup_real] for i in range(len(wrapped) - 2))
    assert any(wrapped[i : i + 3] == ["--ro-bind", extra_real, extra_real] for i in range(len(wrapped) - 2))
    tmpfs_idx = wrapped.index("--tmpfs")
    extra_idx = wrapped.index(extra_real)
    bind_idx = wrapped.index("--bind")
    assert extra_idx > tmpfs_idx
    assert bind_idx > tmpfs_idx
    assert "--unshare-net" in wrapped
    assert "--unshare-user" in wrapped
    assert wrapped[-3:] == ["cargo", "build", "--offline"]


def test_build_isolated_argv_macos_seatbelt_denies_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom_rustup = tmp_path / "custom-rustup"
    custom_rustup.mkdir()
    monkeypatch.setenv("RUSTUP_HOME", str(custom_rustup))
    monkeypatch.setattr(source_sandbox, "host_platform", lambda: ("darwin", "arm64", "darwin/arm64"))
    monkeypatch.setattr(source_sandbox, "check_os_light_available", lambda: "/usr/bin/sandbox-exec")
    wrapped = source_sandbox.build_isolated_argv(
        ["pnpm", "build"],
        cwd=tmp_path,
        writable_dirs=(tmp_path,),
        online=False,
    )
    assert wrapped[:2] == ["/usr/bin/sandbox-exec", "-p"]
    sbpl = wrapped[2]
    assert "(deny default)" in sbpl
    assert "(deny network*)" in sbpl
    assert str(tmp_path.resolve()) in sbpl
    assert str(custom_rustup.resolve()) in sbpl
    assert wrapped[-2:] == ["pnpm", "build"]


def test_node_source_check_host_toolchain_validates_major_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    assert dsh_build.RECIPE.required_tools == (("node", 24), ("pnpm", 11))
    assert pi_build.RECIPE.required_tools == (("node", 24), ("npm", 11))

    monkeypatch.setattr(node_source, "host_platform", lambda: ("linux", "amd64", "linux/amd64"))
    monkeypatch.setattr(node_source, "check_os_light_available", lambda: "/usr/bin/bwrap")
    versions = {"node": ("/usr/bin/node", "v24.22.3"), "pnpm": ("/usr/bin/pnpm", "11.28.5")}
    monkeypatch.setattr(node_source, "require_host_tool", lambda name, **_kw: versions[name])
    info = node_source.check_host_toolchain(dsh_build.RECIPE)
    assert info["platform"] == "linux/amd64"
    assert info["builder"] == "host-node:v24.22.3+pnpm:11.28.5"

    versions["pnpm"] = ("/usr/bin/pnpm", "9.0.0")
    with pytest.raises(ValueError, match="require pnpm major version 11"):
        node_source.check_host_toolchain(dsh_build.RECIPE)


def test_node_source_build_uses_os_light_without_temp_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    store = tmp_path / "store"
    product = tmp_path / "product"
    for d in (source, store, product):
        d.mkdir()
    script = tmp_path / "build.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    recipe = node_source.NodeSourceRecipe(
        "dsh",
        "DSH",
        script,
        "core.ts",
        lambda: {},
        lambda _: {},
        required_tools=(("node", 24),),
    )
    seen: dict[str, object] = {}

    def fake_isolate(argv, **kwargs):
        seen["online"] = kwargs["online"]
        seen["raw_argv"] = list(argv)
        return list(argv)

    class FakeProcessRun:
        def __init__(self) -> None:
            self.process = SimpleNamespace(returncode=0)
            self.cleanup_error = None

        async def execute(self, argv, _stdin, *, cwd, env, timeout, output_limit):
            seen["env"] = dict(env)
            seen["cwd"] = cwd
            assert timeout > 0
            assert output_limit > 0
            return b"ok", b""

    monkeypatch.setattr(node_source, "build_isolated_argv", fake_isolate)
    monkeypatch.setattr(node_source, "ProcessRun", FakeProcessRun)
    monkeypatch.setattr(node_source, "_disk", lambda _p, _l: 20 * 1024**3)

    metrics = asyncio.run(
        node_source._build(
            recipe,
            {"tool_dirs": ("/usr/bin",)},
            source,
            store,
            product,
            prepare=False,
            timeout=30,
            cancelled=lambda: False,
        )
    )
    assert metrics["jobs"] == node_source.JOBS
    assert seen["online"] is False
    assert seen["env"]["CORSI_STORE_DIR"] == str(store.resolve())
    assert seen["env"]["CORSI_PRODUCT_DIR"] == str(product.resolve())
    assert seen["env"]["npm_config_offline"] == "true"
    assert (product / "build.log").read_bytes() == b"ok"


def test_codex_check_host_toolchain_and_build_source_lock_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_build, "host_platform", lambda: ("darwin", "arm64", "darwin/arm64"))
    monkeypatch.setattr(codex_build, "check_os_light_available", lambda: "/usr/bin/sandbox-exec")
    tools = {
        "cargo": ("/usr/bin/cargo", f"cargo {codex_build.TOOLCHAIN}"),
        "rustc": ("/usr/bin/rustc", f"rustc {codex_build.TOOLCHAIN} (abc)"),
        "clang": ("/usr/bin/clang", "Apple clang 16.0"),
        "cmake": ("/usr/bin/cmake", "cmake 3.30"),
    }
    monkeypatch.setattr(codex_build, "require_host_tool", lambda name, **_kw: tools[name])
    monkeypatch.setattr(
        codex_build.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    info = codex_build.check_host_toolchain()
    assert info["target_triple"] == "aarch64-apple-darwin"
    assert info["platform"] == "darwin/arm64"
    assert info["use_rustup_plus"] is False

    source = tmp_path / "source"
    cargo = tmp_path / "cargo"
    target = tmp_path / "target"
    (source / "codex-rs").mkdir(parents=True)
    cargo.mkdir()
    target.mkdir()
    orig_lock = source / "codex-rs" / "Cargo.lock"
    orig_lock.write_text("original", encoding="utf-8")
    override_lock = tmp_path / "release-Cargo.lock"
    override_lock.write_text("override", encoding="utf-8")

    observed: dict[str, object] = {}

    class FakeProcessRun:
        def __init__(self) -> None:
            self.process = SimpleNamespace(returncode=0)
            self.cleanup_error = None

        async def execute(self, argv, _stdin, *, cwd, env, timeout, output_limit):
            del timeout, output_limit
            observed["lock_during_build"] = orig_lock.read_text(encoding="utf-8")
            observed["argv"] = list(argv)
            observed["cwd"] = cwd
            observed["env"] = dict(env)
            return b"built", b""

    monkeypatch.setattr(codex_build, "build_isolated_argv", lambda argv, **_kw: list(argv))
    monkeypatch.setattr(codex_build, "ProcessRun", FakeProcessRun)
    monkeypatch.setattr(codex_build, "_disk", lambda _p: 40 * 1024**3)

    asyncio.run(
        codex_build._build_source(
            info,
            source,
            cargo,
            target,
            online=True,
            timeout=30,
            cancelled=lambda: False,
            lockfile=override_lock,
        )
    )
    assert observed["lock_during_build"] == "override"
    assert orig_lock.read_text(encoding="utf-8") == "original"
    assert "--offline" not in observed["argv"]
    assert observed["env"]["CARGO_HOME"] == str(cargo.resolve())
    assert observed["env"]["CARGO_TARGET_DIR"] == str(target.resolve())
