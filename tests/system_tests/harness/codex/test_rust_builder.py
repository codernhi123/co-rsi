# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build and cancel Codex source artifacts via host Rust toolchain + os_light sandbox."""

import asyncio
import json
import sys

import pytest

from corsi.harness.codex.source import CORE_FILE, build
from tests.support.codex_source import source_environment as source_environment

pytestmark = pytest.mark.live_env


def test_rust_builder_cancellation_terminates_process(tmp_path):
    try:
        toolchain_info = build.check_host_toolchain()
    except ValueError as exc:
        pytest.skip(f"Host Rust toolchain or os_light unavailable: {exc}")
    source, cargo, target = (tmp_path / name for name in ("source", "cargo", "target"))
    for path in (source, cargo, target):
        path.mkdir()
    crate = source / "codex-rs"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "codex"\nversion = "0.1.0"\nedition = "2021"\n[profile.dev-small]\ninherits = "dev"\n'
    )
    (crate / "Cargo.lock").write_text('version = 4\n[[package]]\nname = "codex"\nversion = "0.1.0"\n')
    (crate / "src" / "main.rs").write_text("fn main() {}")
    marker = target / "started"
    (crate / "build.rs").write_text(
        f'fn main() {{ std::fs::write({json.dumps(str(marker))}, b"started").unwrap();'
        " std::thread::sleep(std::time::Duration::from_secs(60)); }"
    )

    async def run():
        task = asyncio.create_task(
            build._build_source(
                toolchain_info,
                source,
                cargo,
                target,
                online=False,
                timeout=90,
                cancelled=lambda: False,
            )
        )
        try:
            async with asyncio.timeout(30):
                while not marker.exists():
                    if task.done():
                        await task
                    await asyncio.sleep(0.1)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())
    assert not (target / build.PROFILE / "codex").exists()


def test_native_rust_cold_and_incremental_cache_with_small_crate(
    source_environment,
):
    try:
        toolchain_info = build.check_host_toolchain()
    except ValueError as exc:
        pytest.skip(f"Host Rust toolchain or os_light unavailable: {exc}")
    root, identity, source_file = source_environment
    identity["builder"] = toolchain_info["builder"]
    identity["platform"] = toolchain_info["platform"]
    upstream = root / "upstream"
    crate = upstream / "codex-rs"
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "codex"\nversion = "0.1.0"\nedition = "2021"\n'
        '[[bin]]\nname = "codex"\npath = "core/src/session/world_state.rs"\n'
        '[profile.dev-small]\ninherits = "dev"\n'
    )
    (crate / "Cargo.lock").write_text('version = 4\n[[package]]\nname = "codex"\nversion = "0.1.0"\n')
    original = b'fn main() { println!("base"); }'
    source_file.write_bytes(original)
    baseline_target = root / "base-target"
    (baseline_target / build.PROFILE / "codex").unlink()

    async def run():
        cold = await build._build_source(
            toolchain_info,
            upstream,
            root / "cargo",
            baseline_target,
            online=False,
            timeout=60,
            cancelled=lambda: False,
        )
        identity["baseline_binary_sha256"] = build.binary_sha256(baseline_target / build.PROFILE / "codex")
        (root / "environment.json").write_text(json.dumps(identity))
        published = [
            await build.candidate_artifact(root, identity, CORE_FILE, original.replace(b"base", variant), timeout=60)
            for variant in (b"base", b"candidate-one", b"candidate-two")
        ]
        metrics = [json.loads((root / "artifacts" / (item["key"] + ".metrics.json")).read_text()) for item in published]
        sys.stdout.write(  # noqa: TID251 -- JSON build metrics
            json.dumps(
                {
                    "cold": cold,
                    "incremental": [item["build"] for item in metrics[1:]],
                    "retained_bytes": sum(item["artifact_bytes"] for item in metrics),
                }
            )
            + "\n"
        )
        assert len({item["sha256"] for item in published}) == 3
        assert all(item["build"]["elapsed_seconds"] > 0 for item in metrics[1:])
        assert not list(root.glob("build-*"))

    asyncio.run(run())
    assert source_file.read_bytes() == original
