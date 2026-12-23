# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Selected project files reach the registered source Target's actual build input."""

import asyncio
import json
import subprocess
import tarfile
from importlib import import_module

import pytest

from corsi.adapters.shared.backends import create_target
from corsi.adapters.target.harness import source as bridge
from corsi.application.evolution import compile_policy
from corsi.contracts.models import ScopeSpec
from corsi.harness import node_source
from corsi.harness.components import (
    backend_rules,
    freeze_declaration,
    read_component_file,
    resource_files,
)
from corsi.harness.registry import harness, resolve
from corsi.harness.source_artifact import sha256_file
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import git_executable


@pytest.mark.parametrize(
    ("name", "build_file", "api"),
    [
        ("codex", "codex-rs/Cargo.lock", "responses"),
        ("pi", "package-lock.json", "chat_completions"),
    ],
)
def test_registered_project_candidate(tmp_path, monkeypatch, name, build_file, api):
    selected = harness(name + "-source")
    source = import_module(f"corsi.harness.{name}.source")
    build = import_module(f"corsi.harness.{name}.source.build")
    root = tmp_path / "environment"
    root.mkdir(mode=0o700)
    upstream = root / "upstream"
    checkout = upstream / "sources/jiuwenswarm" if name == "jiuwenswarm" else upstream
    core = source.CORE_FILE.removeprefix("sources/jiuwenswarm/")
    instruction = selected.instruction_file
    files = {core: b"entry", build_file: b"baseline", "obsolete.txt": b"delete", instruction: b"upstream instructions"}
    for path, data in files.items():
        destination = checkout / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    (root / "artifacts").mkdir()
    if name == "jiuwenswarm":
        for folder in ("artifact-identities", "locks"):
            (root / folder).mkdir()
        manifest = root / "baseline-files.json"
        manifest.write_text(json.dumps(build.tree_identity(upstream)))
        identity = dict(definition=build._definition(), files_sha256=sha256_file(manifest))
    else:
        subprocess.run([git_executable(), "init", "-q", checkout], check=True)
        subprocess.run([git_executable(), "-C", checkout, "add", "."], check=True)
        subprocess.run(
            [
                git_executable(),
                "-C",
                checkout,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "source",
            ],
            check=True,
        )
        commit = subprocess.check_output([git_executable(), "-C", checkout, "rev-parse", "HEAD"], text=True).strip()
        (checkout / "ignored-cache").write_text("outside project")
        (checkout / ".git/info/exclude").write_text("ignored-cache\n")
        release = (
            dict(build.release_identity(), commit=commit)
            if name == "codex"
            else dict(build.RECIPE.release_identity(), commit=commit)
        )
        if name == "codex":
            monkeypatch.setattr(build, "release_identity", lambda: release)
            monkeypatch.setattr(build, "MIN_FREE", 0)
            lock = root / "release-Cargo.lock"
            lock.write_bytes(b"prepared release lock")
            (root / "cargo").mkdir()
            (root / "base-target").mkdir()
            identity = dict(
                release=release,
                toolchain=build.TOOLCHAIN,
                profile=build.PROFILE,
                platform="fixture",
                builder_image="fixture",
                lock_sha256=sha256_file(lock),
            )
        else:
            monkeypatch.setattr(source, "release_identity", lambda: release)
            monkeypatch.setattr(node_source, "MIN_FREE", 0)
            for folder in ("prepared", "store"):
                (root / folder).mkdir()
            if name == "pi":
                data = root / "prepared/packages/ai/src/providers/data"
                data.mkdir(parents=True)
                (data / "generated.json").write_text("{}")
            identity = dict(release=release, builder="fixture", build_script=sha256_file(build.RECIPE.script))
    (root / "environment.json").write_text(json.dumps(identity))
    seed = resolve(selected.resources)(tmp_path / "seed", source_environment=root)
    declaration, _ = read_component_file(seed / "components.yaml")
    assert declaration["code"] == [f"{name}/**"]
    peripheral_instruction = (seed / selected.instruction_file).read_bytes()
    assert peripheral_instruction != files[instruction]
    assert "code" not in backend_rules(harness(name))
    assert (seed / f"{name}/{instruction}").read_bytes() == files[instruction]
    assert not (seed / f"{name}/ignored-cache").exists()
    assert not (seed / f"{name}/.git").exists()

    paths = [f"{name}/{build_file}", f"{name}/obsolete.txt", f"{name}/new-script.sh"]
    narrowed = backend_rules(selected, {"code": paths})

    def scope_for(declarations):
        compiled, _ = compile_policy(
            dict(
                orchestrator=dict(use="ahe", operators={}),
                target=dict(kind="agent", backend=name + "-source", runtime=dict(trusted_model_gateway=True)),
                scope=dict(
                    editable=["code"],
                    readonly=[],
                    modules={"build": declarations["code"]},
                ),
                loop=dict(max_attempts=1),
            ),
            selected.no_access,
            declarations,
            backend=name + "-source",
        )
        return ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))

    assert scope_for(declaration).resolve(f"{name}/node_modules/cache") == "no_access"
    with pytest.raises(ValueError, match="Private path"):
        resolve(selected.candidate_check)({f"{name}/node_modules/cache": None}, {})
    scope = scope_for(narrowed)
    assert scope.resolve(f"{name}/{instruction}") == "hidden"
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "project fixture"))
    parent = store.capture(seed, resource_files(seed))
    with store.edit(parent, scope) as work:
        work.write_bytes(paths[0], b"changed build input")
        work.delete(paths[1])
        work.write_bytes(paths[2], b"#!/bin/sh\n")
        (work.path / paths[2]).chmod(0o755)
        candidate = store.create_candidate(
            parent,
            work,
            validate=lambda fs: resolve(selected.candidate_check)(fs, {}),
        ).snapshot

    observed = []

    def inspect(checkout):
        assert (checkout / build_file).read_bytes() == b"changed build input"
        assert not (checkout / "obsolete.txt").exists()
        assert not (checkout / "ignored-cache").exists()
        assert (checkout / "new-script.sh").stat().st_mode & 0o111
        assert (checkout / instruction).read_bytes() == files[instruction]
        observed.append(name)

    async def rust_builder(image, platform, checkout, cargo, target, *, online, lockfile, **options):
        assert not online and lockfile is None
        inspect(checkout)
        result = target / build.PROFILE / "codex"
        result.parent.mkdir()
        result.write_bytes(b"candidate binary")
        return {}

    async def node_builder(recipe, image, checkout, store, product, *, project, prepare, **options):
        assert project and not prepare
        inspect(checkout)
        (product / "runtime.tar.gz").write_bytes(b"candidate archive")
        (product / "build.log").touch()
        return {}

    if name == "codex":
        monkeypatch.setattr(build, "_container", rust_builder)
    elif name != "jiuwenswarm":
        monkeypatch.setattr(node_source, "_build", node_builder)

    dispatches = []

    async def dispatch(adapter, peripherals, question, ctx, *, source_artifact, remaining_timeout):
        assert (peripherals / selected.instruction_file).read_bytes() == peripheral_instruction
        assert not (peripherals / name).exists()
        key = source_artifact["key"]
        product = root / "artifacts" / (key + (".codex" if name == "codex" else ".tar.gz"))
        assert sha256_file(product) == source_artifact["sha256"]
        if name == "jiuwenswarm":
            with tarfile.open(product) as stream:
                assert stream.extractfile("sources/jiuwenswarm/" + build_file).read() == b"changed build input"
                assert "sources/jiuwenswarm/obsolete.txt" not in stream.getnames()
                assert stream.getmember("sources/jiuwenswarm/new-script.sh").mode == 0o755
                assert stream.extractfile("sources/jiuwenswarm/" + instruction).read() == files[instruction]
        dispatches.append(source_artifact)
        return "evaluated", [], None, None

    monkeypatch.setattr(bridge, "run_task", dispatch)
    options = dict(
        timeout=30,
        container_image="fixture",
        upstream_stream=True,
        max_calls=2,
        source_environment=str(root),
        source_build_identity=identity,
    )
    if name in ("codex", "jiuwenswarm"):
        options.update(model_only_network=True, trusted_model_gateway=True)
    if name == "jiuwenswarm":
        options["source_build_identity"] = dict(identity, task_image="fixture")
    else:
        options["runtime_identity"] = (
            resolve(selected.task).release_identity()
            if name != "codex"
            else (import_module("corsi.harness.codex").release_identity())
        )
    model = dict(model_name="fixture", api_key="fixture", base_url="http://fixture", max_tokens=64)
    if name != "jiuwenswarm":
        model["model_api"] = api
    adapter = create_target(model, name + "-source", **options)
    with store.materialize(candidate) as run:
        for _ in range(2):
            assert asyncio.run(adapter.arun_task(run, "question", tmp_path))[0] == "evaluated"
        (run / name).rename(run / "project")
        freeze_declaration(run, dict(declaration, code=["project/**"]))
        result = asyncio.run(adapter.arun_task(run, "question", tmp_path))
        assert result[0] == "evaluated", result[3]
    assert dispatches[0] == dispatches[1] == dispatches[2]
    assert observed == ([] if name == "jiuwenswarm" else [name])
    assert (checkout / build_file).read_bytes() == b"baseline"
