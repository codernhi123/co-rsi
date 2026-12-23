# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source registration, archive integrity, publication and candidate isolation."""

import asyncio
import hashlib
import io
import json
import os
import tarfile

import pytest

from corsi.harness.jiuwenswarm.source import CORE_FILE, IO_FILE, build, validate_candidate
from corsi.harness.registry import harness


def _hotpot_ahe_fixture():
    return {
        "name": "jiuwenswarm-hotpotqa-subtrees-ahe",
        "target": {
            "kind": "agent",
            "backend": "jiuwenswarm-source",
            "resources": "joint",
            "system_prompt": "",
            "runtime": {
                "source_layout": "harness-subtrees",
                "container_image": "corsi-jiuwenswarm:latest",
                "max_calls": 24,
                "max_tokens": 32768,
                "max_turns": 24,
                "model_only_network": True,
                "prompt_profile": "qa_skill_v1",
                "reasoning_effort": "high",
                "timeout": 540,
                "trusted_model_gateway": True,
                "upstream_stream": True,
            },
        },
        "worker": {"execution": "process", "max_turns": 1},
        "scope": {
            "editable": ["code", "prompt", "skill"],
            "readonly": [],
            "modules": {
                "process_cli": [CORE_FILE, IO_FILE],
                "prompt_construction": [
                    "sources/jiuwenswarm/jiuwenswarm/agents/harness/common/prompt/**",
                    "sources/jiuwenswarm/jiuwenswarm/agents/harness/code/prompt/**",
                    "sources/jiuwenswarm/jiuwenswarm/agents/harness/work/prompt/**",
                ],
                "turn_context_and_skill_selection": [
                    "sources/jiuwenswarm/jiuwenswarm/server/runtime/agent_adapter/user_turn.py",
                ],
                "answer_assembly": [
                    "sources/jiuwenswarm/jiuwenswarm/channels/process_cli/machine_result.py",
                ],
                "instructions": ["prompts/system.md"],
                "skills": ["skills/answer_contract/**"],
            },
        },
        "orchestrator": {
            "use": "ahe",
            "config": {"target_score": 1.0, "use_debugger": True, "debugger_max_tasks": 8},
            "operators": {
                "rollout": {
                    "module": "corsi.orchestration.operator.rollout.epoch_batch",
                    "name": "EpochBatchSampler",
                    "config": {"batch_size": 2, "num_epochs": 1},
                },
                "diagnose": {"use": "ahe_debugger"},
                "optimize": {
                    "module": "corsi.algorithm.ahe.operators.optimize.ahe_liteagent_mutator",
                    "name": "AHELiteAgentMutator",
                    "config": {
                        "optimization_object": {"kind": "harness"},
                        "objective": "Improve task solving.",
                    },
                },
                "filter": {"use": "ahe_manifest_filter"},
            },
        },
        "loop": {"max_attempts": 1, "max_retries": 0, "run_seed": 42},
        "evaluation": {
            "benchmark": {
                "use": "hotpotqa",
                "config": {
                    "source": "local",
                    "seed": 42,
                    "counts": {"train": 2, "val": 1, "test": 1},
                    "splits": {split: f"hotpotqa/{split}.jsonl" for split in ("train", "val", "test")},
                },
            },
            "repetitions": 1,
        },
    }


def _local_hotpotqa(tmp_path, value):
    root = tmp_path / "hotpotqa"
    root.mkdir()
    for split, count in value["evaluation"]["benchmark"]["config"]["counts"].items():
        rows = [
            dict(
                id=f"{split}-{i}",
                question=f"What is {split} record {i}?",
                answer="answer",
                context=[["Fixture", ["Supporting context."]]],
            )
            for i in range(count)
        ]
        (root / f"{split}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )


@pytest.fixture
def fixed_layout_experiment(tmp_path, monkeypatch):
    from corsi.harness.jiuwenswarm import source

    monkeypatch.setattr(source, "load_environment", lambda _: dict(files_sha256="baseline"))
    counts = dict(train=2, val=1, test=1)
    value = dict(
        name="fixed-layout-ahe",
        target=dict(
            kind="agent",
            backend="jiuwenswarm-source",
            system_prompt="",
            runtime=dict(
                source_layout=source.BEHAVIOR_LAYOUT,
                source_environment=str(tmp_path),
                container_image="fixture:jiuwen",
                model_only_network=True,
                trusted_model_gateway=True,
            ),
        ),
        worker=dict(execution="process", max_turns=1),
        scope=dict(
            editable=["code", "prompt", "skill"],
            readonly=[],
            modules=dict(
                process_cli=[CORE_FILE, IO_FILE],
                instructions=["prompts/system.md"],
                skills=["skills/**"],
            ),
        ),
        orchestrator=dict(
            use="ahe",
            config=dict(),
            operators=dict(
                rollout=dict(
                    module="corsi.orchestration.operator.rollout.epoch_batch",
                    name="EpochBatchSampler",
                    config=dict(batch_size=2, num_epochs=2),
                ),
                diagnose=dict(use="ahe_debugger"),
                optimize=dict(
                    use="ahe_liteagent_mutator",
                    config=dict(
                        optimization_object=dict(kind="harness"),
                        objective="Improve task solving.",
                    ),
                ),
                filter=dict(use="ahe_manifest_filter"),
            ),
        ),
        loop=dict(max_attempts=2, max_retries=0, run_seed=42),
        evaluation=dict(
            benchmark=dict(
                use="hotpotqa",
                config=dict(
                    source="local",
                    seed=42,
                    counts=counts,
                    splits={split: f"hotpotqa/{split}.jsonl" for split in counts},
                ),
            ),
            repetitions=1,
        ),
    )
    _local_hotpotqa(tmp_path, value)
    return value


def test_source_registration_has_target_only_and_declared_code_scope():
    from corsi.adapters.target.harness.jiuwenswarm import run_source_in_workspace
    from corsi.harness.components import backend_rules
    from corsi.harness.registry import resolve

    selected = harness("jiuwenswarm-source")
    assert selected.worker is None and selected.artifact_mounts
    assert resolve(selected.workspace_entry) is run_source_in_workspace
    assert backend_rules(selected) == dict(backend_rules(harness("jiuwenswarm")), code=["jiuwenswarm/**"])
    assert not selected.external


def test_source_candidate_rejects_extra_files_and_empty_code(tmp_path):
    from types import SimpleNamespace

    from corsi.harness.jiuwenswarm import materialize_benchmark
    from corsi.harness.jiuwenswarm.source import validate_container_resources

    validate_candidate({CORE_FILE: SimpleNamespace(content=b"print('candidate')")}, {})
    for files in (
        {CORE_FILE: SimpleNamespace(content=b" ")},
        {CORE_FILE: SimpleNamespace(content=b"ok"), "outside.py": b"bad"},
    ):
        with pytest.raises(ValueError):
            validate_candidate(files, {})
    legacy = materialize_benchmark(tmp_path / "legacy")
    validate_container_resources(legacy)
    resources = materialize_benchmark(tmp_path / "resources", profile="resources")
    validate_container_resources(resources)
    with pytest.raises(ValueError, match="tool"):
        validate_container_resources(resources, prompt_profile="qa_text_v1")


def test_source_configuration_freezes_image_and_environment(tmp_path, monkeypatch):
    from corsi.harness.harness_options import native_options, normalize_native
    from corsi.harness.jiuwenswarm import source

    monkeypatch.setattr(source, "load_environment", lambda _: dict(files_sha256="fixed-baseline"))
    config = dict(
        backend="jiuwenswarm-source",
        source_environment=str(tmp_path),
        container_image="fixture:jiuwen",
        model_only_network=True,
        trusted_model_gateway=True,
    )
    frozen = normalize_native(config, tmp_path)
    assert frozen["source_build_identity"]["task_image"] == "fixture:jiuwen"
    assert normalize_native(frozen, tmp_path) == frozen
    from corsi.harness.jiuwenswarm import release_identity
    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmSourceAdapter
    from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm

    assert frozen["runtime_identity"] == release_identity()
    assert JiuwenSwarmSourceAdapter(llm(), **native_options(frozen)).runtime_identity == release_identity()
    with pytest.raises(ValueError, match="swebench_source"):
        normalize_native(dict(config, workspace_transport="agentos"), tmp_path)
    for mode in ("normal", "code"):
        workspace = normalize_native(
            dict(config, source_resources="swebench_source", workspace_transport="agentos", workspace_mode=mode),
            tmp_path,
        )
        assert normalize_native(workspace, tmp_path) == workspace
        adapter = JiuwenSwarmSourceAdapter(llm(), **native_options(workspace))
        assert (adapter.workspace_transport, adapter.workspace_mode) == ("agentos", mode)
    drifted = dict(release_identity(), runtime_version="3")
    with pytest.raises(ValueError, match="Frozen JiuwenSwarm runtime identity changed"):
        normalize_native(dict(frozen, runtime_identity=drifted), tmp_path)
    with pytest.raises(ValueError, match="Frozen JiuwenSwarm runtime identity changed"):
        JiuwenSwarmSourceAdapter(llm(), **dict(native_options(frozen), runtime_identity=drifted))
    options = native_options(frozen)
    assert options["source_build_identity"] == frozen["source_build_identity"]
    assert "source_dir" not in options and "python_executable" not in options
    multi = normalize_native(dict(config, source_layout="process-cli"), tmp_path)
    assert multi["source_build_identity"]["source_layout"] == "process-cli"
    assert normalize_native(multi, tmp_path) == multi
    joint = normalize_native(dict(config, source_resources="joint"), tmp_path)
    assert joint["prompt_profile"] == "qa_skill_v1"
    assert normalize_native(joint, tmp_path) == joint
    assert native_options(joint)["source_resources"] == "joint"
    frozen["container_image"] = "fixture:changed"
    with pytest.raises(ValueError, match="Frozen jiuwenswarm-source build identity"):
        normalize_native(frozen, tmp_path)


@pytest.mark.parametrize("profile", ["qa_text_v1", "qa_skill_v1"])
def test_jiuwen_frozen_prompt_profile_uses_current_identity(tmp_path, profile):
    from corsi.harness.harness_options import native_options, normalize_native
    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
    from corsi.harness.jiuwenswarm.runtime.profile import prompt_profile_identity
    from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm

    config = dict(
        backend="jiuwenswarm",
        container_image="fixture:jiuwen",
        model_only_network=True,
        trusted_model_gateway=True,
        prompt_profile=profile,
    )
    current = normalize_native(config, tmp_path)
    expected = prompt_profile_identity(profile)
    assert current["prompt_profile_identity"] == expected
    assert JiuwenSwarmAdapter(llm(), **native_options(current)).profile_identity == expected
    with pytest.raises(ValueError, match="prompt profile runtime identity changed"):
        normalize_native(dict(current, prompt_profile_identity=dict(expected, profile_version="1")), tmp_path)


def test_jiuwen_source_image_preflight_requires_matching_runtime_release(monkeypatch):
    from corsi.adapters.target.harness import jiuwenswarm as target
    from corsi.harness.jiuwenswarm import release_identity

    current = release_identity()
    payload = dict(
        backend="jiuwenswarm-source",
        config=dict(
            api_key="task-local-placeholder",
            base_url="http://model-egress:8080/v1",
            model_name="fixture",
            max_tokens=120,
        ),
        max_turns=1,
        max_calls=1,
        deadline=10,
        timeout=3,
        enable_file_tools=False,
        upstream_stream=False,
        source_artifact={},
        runtime_identity=current,
    )
    monkeypatch.setattr(target, "time", lambda: 0)
    monkeypatch.setattr(target, "checked_environment", lambda deadline: {"deadline": deadline})

    assert target.preflight(payload, source_build=True)[1:] == ({"deadline": 3}, 3)
    for drifted in (dict(current, runtime_version="3"), dict(current, task_policy_sha256="0" * 64)):
        with pytest.raises(ValueError, match="runtime identity differs from its controller"):
            target.preflight(dict(payload, runtime_identity=drifted), source_build=True)
    payload.pop("runtime_identity")
    with pytest.raises(ValueError, match="Invalid Jiuwen Task payload fields"):
        target.preflight(payload, source_build=True)


@pytest.mark.parametrize(
    ("error", "closed", "ready", "settled_event"),
    [
        (None, True, True, None),
        (None, False, False, None),
        ({"code": "TURN_LIMIT_EXCEEDED"}, True, True, ("workspace_stop", "turn_limit")),
        ({"code": "TURN_LIMIT_EXCEEDED"}, False, False, None),
        (
            {"code": "RUNTIME_ERROR", "message": "Agent tool allowlist denied: bash"},
            True,
            True,
            ("workspace_stop", "tool_denied"),
        ),
        (
            {"code": "RUNTIME_ERROR", "message": "APIError: Incomplete model response"},
            True,
            True,
            ("jiuwen_workspace_settled", "pending_gateway_stop"),
        ),
        ({"code": "RUNTIME_ERROR", "message": "Unexpected process output"}, True, False, None),
    ],
)
def test_source_workspace_reports_settlement_separately_from_native_error(
    tmp_path,
    monkeypatch,
    error,
    closed,
    ready,
    settled_event,
):
    from corsi.adapters.target.harness import jiuwenswarm as target

    options = {"prompt_profile": "qa_text_v1"}
    source, working = tmp_path / "source", tmp_path / "checkout"
    checked = object()
    monkeypatch.setattr(target, "preflight", lambda payload, *, source_build: checked)
    native_error = json.dumps(error) if error is not None else None
    lifecycle = {
        "type": "process_lifecycle",
        "lifecycle": {
            "process_exited": True,
            "scope_closed": closed,
            "cleanup_error": None,
        },
    }

    def execute(payload, question, candidate, checkout, private, preflight, **settings):
        assert (payload, question, candidate, checkout, private, preflight) == (
            options,
            "answer",
            source,
            working,
            tmp_path,
            checked,
        )
        assert settings == dict(
            source_build=True,
            allowed_tools=None,
            compact_observations=True,
            runs_root=tmp_path / "runs",
        )
        return dict(output="42", steps=[lifecycle], usage={}, error=native_error)

    monkeypatch.setattr(target, "execute", execute)
    result = target.run_source_in_workspace(options, "answer", source, working, tmp_path)
    assert result["error"] == native_error
    assert result["ready_for_result"] is ready
    assert result.get("settled_error", False) is bool(settled_event and settled_event[0] == "workspace_stop")
    steps = [lifecycle]
    if settled_event:
        steps.append(dict(type=settled_event[0], reason=settled_event[1]))
    assert result["steps"] == steps


def test_fixed_layout_ahe_compiles_combined_editable_scope(tmp_path, fixed_layout_experiment):
    import yaml

    from corsi.application.experiment import plan_experiment
    from corsi.contracts.models import ScopeSpec
    from corsi.substrate.storage.scope_guard import ScopeGuard

    value = fixed_layout_experiment
    assert "resources" not in value["target"]
    path = tmp_path / "ahe.yaml"
    path.write_text(yaml.safe_dump(value))
    plan = plan_experiment(path, tmp_path / "prepared")
    frozen_target = plan["recipe"]["target"]["adapter"]["config"]
    assert frozen_target["source_resources"] == "joint"
    assert frozen_target["prompt_profile"] == "qa_skill_v1"
    assert "resources" not in plan["resolved"]["config"]["target"]
    scope = plan["recipe"]["scope"]
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    for resource in (CORE_FILE, IO_FILE, "prompts/system.md", "skills/new_skill/SKILL.md"):
        assert guard.resolve(resource) == "editable"
    assert guard.resolve("agent.yaml") != "editable"
    assert guard.resolve("sources/jiuwenswarm/elsewhere.py") != "editable"
    from corsi.application.recipe.scope import query_experiment_scope

    assert query_experiment_scope(value, {})["selection"]["scope"] == scope

    # A new experiment can select source-only modules without inheriting the
    # previously derived loading mode; the already frozen Recipe stays joint.
    from copy import deepcopy

    from corsi.harness.harness_options import normalize_native

    next_value = deepcopy(plan["resolved"]["config"])
    next_value["scope"].update(
        modules={"process_cli": [CORE_FILE, IO_FILE]}, editable=["code"], readonly=[]
    )
    next_value["orchestrator"]["operators"]["filter"].get("config", {}).pop("required_entries", None)
    path.write_text(yaml.safe_dump(next_value))
    next_plan = plan_experiment(path, tmp_path / "next")
    next_target = next_plan["recipe"]["target"]["adapter"]["config"]
    assert "source_resources" not in next_target
    assert "prompt_profile" not in next_target
    assert normalize_native(frozen_target, tmp_path)["source_resources"] == "joint"

    # Every configured AHE step needs a full Train rollout, even though AHE
    # reuses the preceding evaluation instead of executing the parent twice.
    from types import SimpleNamespace

    from corsi.orchestration.operator.rollout.epoch_batch import EpochBatchSampler

    rollout = plan["recipe"]["orchestrator"]["operators"]["rollout"]["config"]
    sampler = EpochBatchSampler(**rollout)
    tasks = [
        SimpleNamespace(task_id=str(index))
        for index in range(value["evaluation"]["benchmark"]["config"]["counts"]["train"])
    ]
    for step in range(value["loop"]["max_attempts"]):
        sampled = sampler.plan_rollout(
            None,
            tasks,
            (),
            SimpleNamespace(call_id=f"attempt-{step}", config={}),
        )
        assert set(sampled.task_ids) == {task.task_id for task in tasks}


def test_behavior_layout_freezes_sources_and_modules_only_change_write_scope(
    tmp_path, monkeypatch, fixed_layout_experiment
):
    import yaml

    from corsi.application.experiment import ExperimentError, plan_experiment
    from corsi.harness.harness_options import normalize_native
    from corsi.harness.jiuwenswarm import source

    value = fixed_layout_experiment
    paths = source.declared_behavior_sources()
    behavior_file = paths[2]
    value["scope"]["modules"]["behavior"] = [behavior_file]
    config = tmp_path / "behavior.yaml"
    config.write_text(yaml.safe_dump(value))
    recipe = plan_experiment(config, tmp_path / "first")["recipe"]
    frozen = recipe["target"]["adapter"]["config"]
    assert source.source_paths(frozen["source_build_identity"]) == paths
    assert behavior_file in recipe["scope"]["editable"]
    assert set(paths[3:]) <= set(recipe["scope"]["readonly"])

    del value["scope"]["modules"]["behavior"]
    config.write_text(yaml.safe_dump(value))
    narrower = plan_experiment(config, tmp_path / "second")["recipe"]
    assert narrower["target"]["adapter"]["config"] == frozen
    assert behavior_file in narrower["scope"]["readonly"]
    assert behavior_file not in narrower["scope"]["editable"]
    future_file = "sources/jiuwenswarm/jiuwenswarm/extra_behavior.py"
    value["scope"]["modules"]["outside"] = [future_file]
    config.write_text(yaml.safe_dump(value))
    with pytest.raises(ExperimentError, match="outside editable components"):
        plan_experiment(config, tmp_path / "outside")

    monkeypatch.setattr(source, "declared_behavior_sources", lambda: (*paths, future_file))
    restored = normalize_native(frozen, tmp_path)["source_build_identity"]
    assert source.source_paths(restored) == paths
    assert restored == frozen["source_build_identity"]


def test_explicit_source_only_profile_does_not_silently_switch(tmp_path, fixed_layout_experiment):
    import yaml

    from corsi.application.experiment import ExperimentError, plan_experiment

    value = fixed_layout_experiment
    value["target"].update(resources="text")
    path = tmp_path / "explicit.yaml"
    path.write_text(yaml.safe_dump(value))
    with pytest.raises((ExperimentError, ValueError)):
        plan_experiment(path, tmp_path / "prepared")


def test_archive_recovery_checks_exact_content_and_members(tmp_path):
    expected = {"expected.py": dict(sha256=hashlib.sha256(b"code").hexdigest(), executable=False)}
    for member in ("expected.py", "../outside.py"):
        archive = tmp_path / (member.replace("/", "_") + ".tar.gz")
        with tarfile.open(archive, "w:gz") as stream:
            entry = tarfile.TarInfo(member)
            entry.mode = 0o644
            entry.size = 4
            stream.addfile(entry, io.BytesIO(b"code"))
        if member == "expected.py":
            build.verify_archive(archive, expected)
            with pytest.raises(ValueError, match="differs"):
                build.verify_archive(archive, {"expected.py": dict(sha256="changed", executable=False)})
        else:
            with pytest.raises(ValueError, match="member"):
                build.verify_archive(archive, expected)


@pytest.fixture
def source_environment(tmp_path):
    if os.name != "posix":
        pytest.skip("Source publication requires real POSIX flock and permissions")
    tmp_path.chmod(0o700)
    for name in ("upstream", "artifacts", "locks", "artifact-identities"):
        (tmp_path / name).mkdir()
    source = tmp_path / "upstream" / CORE_FILE
    source.parent.mkdir(parents=True)
    source.write_bytes(b"baseline")
    (tmp_path / "upstream" / IO_FILE).write_bytes(b"baseline io")
    (tmp_path / "baseline-files.json").write_text(json.dumps(build.tree_identity(tmp_path / "upstream")))
    identity = dict(definition=build._definition(), files_sha256=build.sha256_file(tmp_path / "baseline-files.json"))
    (tmp_path / "environment.json").write_text(json.dumps(identity))
    return tmp_path, dict(identity, task_image="fixture:jiuwen")


@pytest.mark.parametrize("mode", ["normal", "code"])
def test_native_harness_publishes_only_selected_product_source(source_environment, mode):
    from corsi.harness.harness_options import native_options, normalize_native
    from corsi.harness.jiuwenswarm import source
    from corsi.harness.jiuwenswarm.runner import JiuwenSwarmSourceAdapter
    from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm

    root, identity = source_environment
    layout = "native-" + mode
    path = source.NATIVE_LAYOUTS[layout][1]
    upstream = root / "upstream" / path
    upstream.parent.mkdir(parents=True)
    upstream.write_bytes(b"SYSTEM_PROMPT = 'original'")
    manifest = root / "baseline-files.json"
    manifest.write_text(json.dumps(build.tree_identity(root / "upstream")))
    identity.pop("task_image")
    identity["files_sha256"] = build.sha256_file(manifest)
    (root / "environment.json").write_text(json.dumps(identity))
    config = dict(
        backend="jiuwenswarm-source",
        source_layout=layout,
        source_environment=str(root),
        container_image="fixture:jiuwen",
        model_only_network=True,
        trusted_model_gateway=True,
    )
    frozen = normalize_native(config, root)
    assert normalize_native(frozen, root) == frozen
    adapter = JiuwenSwarmSourceAdapter(llm(), **native_options(frozen))
    assert adapter.native_harness and adapter.workspace_mode == mode and adapter.workspace_transport == "agentos"
    candidate = source.materialize_benchmark(
        root / "candidate", source_environment=root, source_build_identity=adapter.source_build_identity
    )
    assert not (candidate / "prompts").exists() and not (candidate / "skills").exists()
    (candidate / path).write_bytes(b"SYSTEM_PROMPT = 'candidate'")
    artifact, paths = asyncio.run(adapter.build_candidate(candidate, 30))
    assert paths == (path,)
    with tarfile.open(root / "artifacts" / (artifact["key"] + ".tar.gz")) as archive:
        assert archive.extractfile(path).read() == b"SYSTEM_PROMPT = 'candidate'"
        assert archive.extractfile(CORE_FILE).read() == b"baseline"
    assert upstream.read_bytes() == b"SYSTEM_PROMPT = 'original'"
    for invalid in (dict(workspace_transport="cli"), dict(source_resources="swebench_source")):
        with pytest.raises(ValueError, match="Native Jiuwen"):
            normalize_native(dict(config, **invalid), root)
    if mode == "normal":
        import yaml

        from corsi.application.experiment import plan_experiment
        from tests.support.paths import PROJECT

        example = PROJECT / "examples/swebench/jiuwenswarm-native-normal-arm64.yaml"
        recipe = yaml.safe_load(example.read_bytes())
        recipe["target"]["runtime"]["source_environment"] = str(root)
        trial = root / "native.yaml"
        trial.write_text(yaml.safe_dump(recipe))
        plan = plan_experiment(trial, root / "prepare")
        assert plan["recipe"]["scope"]["editable"] == [path]


def test_source_publication_reuses_and_restores_receipt(source_environment):
    root, identity = source_environment

    async def run():
        first, second = await asyncio.gather(
            build.candidate_artifact(root, identity, b"candidate", 30),
            build.candidate_artifact(root, identity, b"candidate", 30),
        )
        assert first == second
        receipt = root / "artifacts" / (first["key"] + ".json")
        receipt.unlink()
        assert await build.candidate_artifact(root, identity, b"candidate", 30) == first
        assert json.loads(receipt.read_bytes()) == first
        # A crash before the independent identity is published leaves only the
        # completed archive. Recovery must verify and adopt those exact bytes.
        (root / "artifact-identities" / (first["key"] + ".json")).unlink()
        receipt.unlink()
        assert await build.candidate_artifact(root, identity, b"candidate", 30) == first
        assert (root / "upstream" / CORE_FILE).read_bytes() == b"baseline"
        return first

    descriptor = asyncio.run(run())
    (root / "artifacts" / (descriptor["key"] + ".tar.gz")).unlink()
    (root / "artifacts" / (descriptor["key"] + ".json")).unlink()
    with pytest.raises(ValueError, match="missing"):
        asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))


@pytest.mark.parametrize("field", ["release", "packaging"])
def test_source_environment_rejects_an_old_definition(source_environment, field):
    root, _ = source_environment
    receipt = root / "environment.json"
    identity = json.loads(receipt.read_bytes())
    if field == "release":
        identity["definition"]["release"]["runtime_version"] = "3"
    else:
        identity["definition"]["packaging"] = "1"
    receipt.write_text(json.dumps(identity))
    with pytest.raises(ValueError, match="JiuwenSwarm source environment definition changed"):
        build.load_environment(root)


def test_source_changed_baseline_and_expired_budget_fail(source_environment):
    root, identity = source_environment
    with pytest.raises(TimeoutError):
        asyncio.run(build.candidate_artifact(root, identity, b"candidate", 0))
    (root / "upstream" / CORE_FILE).write_bytes(b"polluted")
    with pytest.raises(ValueError, match="baseline differs"):
        asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))


def test_source_publication_recovers_after_product_commit_and_rejects_corruption(source_environment, monkeypatch):
    root, identity = source_environment
    publish = build.write_json_atomic

    def crash(path, value):
        if path.parent.name == "artifact-identities":
            raise RuntimeError("injected publication interruption")
        return publish(path, value)

    monkeypatch.setattr(build, "write_json_atomic", crash)
    with pytest.raises(RuntimeError, match="publication interruption"):
        asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))
    (product,) = (root / "artifacts").glob("*.tar.gz")
    assert not list((root / "artifacts").glob("*.json"))
    assert not list((root / "artifact-identities").glob("*.json"))
    with tarfile.open(product) as archive:
        assert archive.extractfile(CORE_FILE).read() == b"candidate"
    monkeypatch.setattr(build, "write_json_atomic", publish)
    recovered = asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))
    assert recovered["sha256"] == hashlib.sha256(product.read_bytes()).hexdigest()
    product.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="missing or changed"):
        asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))
    assert product.read_bytes() == b"corrupted"


def test_source_cancellation_waits_for_packaging_thread(source_environment, monkeypatch):
    import fcntl
    import threading

    root, identity = source_environment
    first = asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30))
    entered = threading.Event()
    load = build.load_environment

    def observed_load(directory):
        result = load(directory)
        entered.set()
        return result

    monkeypatch.setattr(build, "load_environment", observed_load)
    with (root / "locks" / (first["key"] + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        async def cancel_waiter():
            job = asyncio.create_task(build.candidate_artifact(root, identity, b"candidate", 30))
            assert await asyncio.to_thread(entered.wait, 5)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(job, 5)

        asyncio.run(cancel_waiter())
    assert asyncio.run(build.candidate_artifact(root, identity, b"candidate", 30)) == first


@pytest.mark.parametrize("edit_code", [True, False])
def test_swebench_source_component_scope_uses_declared_paths(edit_code):
    from corsi.application.evolution import compile_policy
    from corsi.contracts.models import ScopeSpec
    from corsi.harness.jiuwenswarm.source import (
        SWEBENCH_SKILL,
        SWEBENCH_SOURCE_PROFILE,
        SYSTEM_PROMPT,
        validate_experiment_profile,
    )
    from corsi.substrate.storage.scope_guard import ScopeGuard

    declarations = dict(prompt=[SYSTEM_PROMPT], skill=[SWEBENCH_SKILL], code=[CORE_FILE, IO_FILE])
    policy = dict(
        editable=["prompt", "skill", "code"] if edit_code else ["prompt", "skill"],
        readonly=[] if edit_code else ["code"],
    )
    validate_experiment_profile(SWEBENCH_SOURCE_PROFILE, "repository_patch", policy, strategy="component_rca")

    profile = dict(
        scope=policy,
        target=dict(runtime=dict(trusted_model_gateway=True)),
        orchestrator=dict(
            use="default",
            operators=dict(
                diagnose=dict(module="corsi.orchestration.operator.diagnose.component_rca", name="ComponentDiagnose"),
                optimize=dict(module="corsi.orchestration.operator.optimize.component_rca", name="ComponentOptimize"),
                filter=dict(use="resource_guard"),
            ),
        ),
    )
    scope, _ = compile_policy(profile, [], declarations, backend="jiuwenswarm-source")
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    resources = [SYSTEM_PROMPT, SWEBENCH_SKILL, CORE_FILE, IO_FILE]
    assert guard.visible_paths(resources) == tuple(resources)
    assert guard.resolve(SYSTEM_PROMPT) == guard.resolve(SWEBENCH_SKILL) == "editable"
    assert guard.resolve(CORE_FILE) == guard.resolve(IO_FILE) == ("editable" if edit_code else "readonly")
    assert guard.resolve("components.yaml") == "no_access"
    if edit_code:
        profile["target"]["runtime"]["trusted_model_gateway"] = False
        with pytest.raises(ValueError, match="Executable/config resources require trusted_model_gateway"):
            compile_policy(profile, [], declarations, backend="jiuwenswarm-source")


def test_swebench_source_joint_ahe_still_requires_explicit_modules():
    from corsi.harness.jiuwenswarm.source import SWEBENCH_SOURCE_PROFILE, validate_experiment_profile

    policy = dict(strategy="ahe", editable_components=["code", "prompt", "skill"], readonly_components=[])
    with pytest.raises(ValueError, match="requires explicit modules"):
        validate_experiment_profile(SWEBENCH_SOURCE_PROFILE, "repository_patch", policy)


@pytest.mark.parametrize("arm,diagnose", [("dsh-ahe", "SwebenchAHEDebugger"), ("ahe-control", "SwebenchPatchDebugger")])
@pytest.mark.parametrize("scale", ["smoke", "formal"])
def test_swebench_source_uses_ahe(source_environment, arm, diagnose, scale):
    import yaml

    from corsi.application.experiment import load_experiment, plan_experiment
    from corsi.contracts.models import ScopeSpec
    from corsi.substrate.storage.scope_guard import ScopeGuard
    from tests.support.paths import PROJECT

    root, _ = source_environment
    path = PROJECT / f"examples/swebench/jiuwenswarm-{arm}-{scale}.yaml"
    original = yaml.safe_load(path.read_bytes())
    original["target"]["runtime"]["source_environment"] = str(root)
    resolved = load_experiment(path, content=yaml.safe_dump(original).encode())
    source = resolved["config"]
    if scale == "formal":
        comparison = PROJECT / "examples/swebench/jiuwenswarm-trace-comparison.yaml"
        fixed = yaml.safe_load(comparison.read_bytes())["evaluation"]["benchmark"]
        assert source["evaluation"]["benchmark"] == fixed
        assert source["orchestrator"]["operators"]["rollout"]["config"]["batch_size"] == 24
    ahe = _hotpot_ahe_fixture()
    identity = source["target"]["runtime"]["source_build_identity"]
    assert identity["source_layout"]["name"] == ahe["target"]["runtime"]["source_layout"]
    prompt = "prompts/system.md"
    skill = "skills/repository_repair/SKILL.md"
    assert source["scope"]["modules"] == {
        **{
            name: paths
            for name, paths in ahe["scope"]["modules"].items()
            if all(path.startswith("sources/") for path in paths)
        },
        "system_prompt": [prompt],
        "repository_repair_skill": [skill],
    }
    frozen = root / "frozen.yaml"
    frozen.write_text(yaml.safe_dump(source), encoding="utf-8")
    assert load_experiment(frozen)["sha256"] == resolved["sha256"]
    recipe = plan_experiment(frozen, root / "prepare")["recipe"]
    guard = ScopeGuard(ScopeSpec(**{key + "_globs": value for key, value in recipe["scope"].items()}))
    for path in (prompt, skill, CORE_FILE, IO_FILE):
        assert guard.resolve(path) == "editable"
    assert guard.resolve("components.yaml") == "no_access"
    assert recipe["orchestrator"]["use"] == "ahe"
    operators = recipe["orchestrator"]["operators"]
    if arm == "dsh-ahe":
        assert operators["optimize"]["name"] == "AHEJiuwenSwarmMutator"
        policy = operators["diagnose"]["config"]["policy"]
        assert policy["editable"] == ["code", "prompt", "skill"]
        assert not policy["readonly"]
        options = recipe["worker"]["client"]["config"]
        assert (options["backend"], options["worker_execution"]) == ("jiuwenswarm", "broker")
        assert options["operations"] == ["ask"]
    else:
        assert operators["optimize"]["name"] == "AHELiteAgentMutator"
    assert operators["filter"]["name"] == "JiuwenSourcePromptGuard"
    assert operators["diagnose"]["name"] == diagnose
    assert "gate" not in operators  # AHE owns its attribution gate.


def test_formal_plan_binds_dsh_source_only_to_optimize(source_environment):
    from copy import deepcopy

    import yaml

    from corsi.adapters.benchmark.swebench.reference import bind_reference, child_config
    from corsi.application.experiment import plan_experiment
    from corsi.harness.dsh import release_identity
    from tests.support.paths import PROJECT

    root, _ = source_environment
    path = PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-formal.yaml"
    original = yaml.safe_load(path.read_bytes())
    original["target"]["runtime"]["source_environment"] = str(root)
    path = root / "experiment.yaml"
    path.write_text(yaml.safe_dump(original), encoding="utf-8")
    plan = plan_experiment(path, root / "input", operation="run")
    target = deepcopy(plan["recipe"]["target"])
    scope = deepcopy(plan["recipe"]["scope"])
    child = child_config(plan["resolved"]["config"])
    assert child["target"]["backend"] == "dsh"
    assert (
        child["evaluation"]["benchmark"]["config"]["instances"]["test"]
        == original["evaluation"]["benchmark"]["config"]["instances"]["train"]
    )

    reference = dict(
        run_id="dsh", evaluation_id="frozen-test", snapshot_id="dsh-seed", items=[dict(task_id="task", repetition=0)]
    )
    descriptor = dict(
        path=str(root / "reports/dsh-source.json.gz"), sha256="a" * 64, commit=release_identity()["commit"]
    )
    bind_reference(plan, reference, source=descriptor, cancelled=lambda: False)
    checked = plan["checked_recipe"]
    operators = checked.config["orchestrator"]["operators"]
    assert operators["diagnose"]["config"]["reference"] == reference
    assert "reference_source" not in operators["diagnose"]["config"]
    assert operators["optimize"]["config"]["reference_source"] == descriptor
    stage = "orchestrator.operators.optimize"
    assert checked.implementations[stage]["required_worker_backend"] == "jiuwenswarm"
    assert checked.input_resources[stage] == [dict(field="reference_source.path", path=descriptor["path"], kind="file")]
    assert plan["recipe"]["target"] == target
    assert plan["recipe"]["scope"] == scope


def test_multi_file_publication_tracks_both_overrides(source_environment):
    root, identity = source_environment
    identity = dict(identity, source_layout="process-cli")
    both = {CORE_FILE: b"candidate entry", IO_FILE: b"candidate io"}

    async def run():
        candidate = await build.candidate_artifact(root, identity, both, 30)
        for path in both:
            changed = await build.candidate_artifact(root, identity, dict(both, **{path: b"other"}), 30)
            assert changed["key"] != candidate["key"]
        assert await build.candidate_artifact(root, identity, both, 30) == candidate
        with tarfile.open(root / "artifacts" / (candidate["key"] + ".tar.gz")) as archive:
            for path, content in both.items():
                assert archive.extractfile(path).read() == content

    asyncio.run(run())
    assert (root / "upstream" / CORE_FILE).read_bytes() == b"baseline"
    assert (root / "upstream" / IO_FILE).read_bytes() == b"baseline io"


def test_subtree_experiment_and_artifact_roundtrip(source_environment):
    from copy import deepcopy
    from types import SimpleNamespace

    import yaml

    from corsi.application.experiment import ExperimentError, plan_experiment
    from corsi.contracts.models import ScopeSpec
    from corsi.harness.harness_options import normalize_native
    from corsi.harness.jiuwenswarm import source
    from corsi.substrate.storage.scope_guard import ScopeGuard

    root, _ = source_environment
    excluded = source.subtree_exclusions()[0]
    initial = excluded.rsplit("/", 1)[0] + "/obsolete.py"
    created = initial.replace("obsolete.py", "helper.py")
    for path in (initial, excluded):
        destination = root / "upstream" / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"original")
    (root / "baseline-files.json").write_text(json.dumps(build.tree_identity(root / "upstream")))
    (root / "environment.json").write_text(
        json.dumps(dict(definition=build._definition(), files_sha256=build.sha256_file(root / "baseline-files.json")))
    )
    path = root / "experiment.yaml"
    experiment = _hotpot_ahe_fixture()
    _local_hotpotqa(root, experiment)
    experiment["target"]["runtime"]["source_environment"] = str(root)
    path.write_text(yaml.safe_dump(experiment))
    recipe = plan_experiment(path, root / "prepare")["recipe"]
    target = recipe["target"]["adapter"]["config"]
    identity = target["source_build_identity"]
    guard = ScopeGuard(ScopeSpec(**{key + "_globs": val for key, val in recipe["scope"].items()}))
    assert guard.resolve(created) == "editable"
    assert guard.resolve("skills/answer_contract/SKILL.md") == "editable"
    assert guard.resolve("skills/answer_contract.md") == "hidden"
    assert guard.resolve(excluded) == "no_access"
    alias = excluded.removesuffix(".py") + "/__init__.py"
    assert guard.resolve(alias) == "no_access"
    assert set(source.source_paths(identity)) == {CORE_FILE, IO_FILE, initial}
    assert normalize_native(target, root)["source_build_identity"] == identity
    altered = deepcopy(target)
    altered["source_build_identity"]["source_layout"]["paths"].remove(initial)
    with pytest.raises(ValueError, match="paths differ from the source baseline"):
        normalize_native(altered, root)

    experiment["scope"]["modules"]["prompt_construction"] = [created]
    path.write_text(yaml.safe_dump(experiment))
    narrower = plan_experiment(path, root / "narrower")["recipe"]
    scope = narrower["scope"]
    narrowed = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    assert narrowed.resolve(created) == "editable"
    assert narrowed.resolve(initial) == "readonly"
    assert narrower["target"]["adapter"]["config"]["source_build_identity"] == identity

    experiment["scope"]["modules"]["disallowed"] = [excluded]
    path.write_text(yaml.safe_dump(experiment))
    with pytest.raises(ExperimentError, match="exceed"):
        plan_experiment(path, root / "disallowed")

    a = {CORE_FILE: b"baseline", IO_FILE: b"baseline io", initial: b"original"}
    b = {CORE_FILE: b"modified", IO_FILE: b"baseline io", created: b""}
    for candidate in (a, b):
        files = {name: SimpleNamespace(content=data) for name, data in candidate.items()}
        files["prompts/system.md"] = SimpleNamespace(content=b"prompt")
        source.validate_candidate(files, target)
        with pytest.raises(ValueError):
            source.validate_candidate(dict(files, **{excluded: SimpleNamespace(content=b"bad")}), target)
    first = asyncio.run(build.candidate_artifact(root, identity, a, 30))
    second = asyncio.run(build.candidate_artifact(root, identity, b, 30))
    for denied in (excluded, alias):
        with pytest.raises(ValueError, match="frozen subtree layout"):
            asyncio.run(build.candidate_artifact(root, identity, dict(b, **{denied: b"bad"}), 30))
    with pytest.raises(ValueError, match="frozen subtree layout"):
        asyncio.run(
            build.candidate_artifact(root, identity, {name: data for name, data in b.items() if name != CORE_FILE}, 30)
        )
    assert first["key"] != second["key"]
    assert asyncio.run(build.candidate_artifact(root, identity, a, 30)) == first
    with tarfile.open(root / "artifacts" / (second["key"] + ".tar.gz")) as archive:
        assert initial not in archive.getnames()
        assert archive.extractfile(excluded).read() == b"original"
        assert archive.extractfile(created).read() == b""
        assert archive.extractfile(CORE_FILE).read() == b"modified"
