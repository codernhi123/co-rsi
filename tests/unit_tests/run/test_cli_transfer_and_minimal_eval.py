# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal eval.yaml defaults and CLI-only frozen resource transfer contracts."""

import json
from copy import deepcopy

import pytest
import yaml

from corsi import cli
from corsi.application import experiment_run
from corsi.application.experiment import ExperimentError, load_experiment, plan_experiment, prepare_experiment
from corsi.application.recipe.loader import run_mode
from corsi.application.resource_transfer import selected_resources, transfer_inputs
from corsi.contracts.models import FileState
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run import publish
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.run.experiment_configurations import configuration, write_config
from tests.unit_tests.run.synthetic_benchmark_plan import install_synthetic_benchmark

ALT_PROMPT = "prompts/alternate.md"


def _minimal_eval_doc(base_config):
    src_bench = base_config["evaluation"]["benchmark"]
    benchmark = {k: src_bench[k] for k in ("use", "variant") if k in src_bench}
    benchmark["config"] = dict(counts=dict(train=2, val=1, test=1), seed=42)
    return dict(
        name="minimal-eval",
        target=deepcopy(base_config["target"]),
        evaluation=dict(benchmark=benchmark),
    )


def _source_run_from_baseline(tmp_path, monkeypatch, *, changes=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    install_synthetic_benchmark(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "offline")

    bench_override = dict(evaluation=dict(benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1)))))
    base_cfg = configuration(method="gepa", mode="baseline", overrides=bench_override)
    eval_path = tmp_path / "eval.yaml"
    eval_path.write_text(yaml.safe_dump(_minimal_eval_doc(base_cfg), sort_keys=False), encoding="utf-8")

    baseline = prepare_experiment(eval_path, tmp_path / "baseline/input", offline=True)
    source = baseline.parent / "source"
    files = {
        path.relative_to(source).as_posix(): FileState(path.read_bytes(), executable=bool(path.stat().st_mode & 0o111))
        for path in source.rglob("*")
        if path.is_file()
    }
    applied = changes if changes is not None else {
        ALT_PROMPT: FileState(b"Evolved alternate prompt.\n", executable=True),
        "skills/main/SKILL.md": FileState(b"Evolved skill.\n"),
    }
    run = tmp_path / "source-run"
    store = SnapshotStore(run, FileRules(lambda _: True, "resource export"))
    root = store.save(build_snapshot(files))
    selected = store.save(build_snapshot({**files, **applied}, parent=root))
    archive = Archive(run, "source-run", snapshots={"source-run": store})
    journal = Journal(archive)
    publish(run)
    recipe_cfg = normalize_recipe(yaml.safe_load(baseline.read_bytes()), base_dir=baseline.parent).config
    journal.put("recipe:identity", dict(run_id="source-run", implementations={}, config=recipe_cfg))
    journal.put("recipe:root", dict(root_id=root.snapshot_id))
    journal.put("run:finished", dict(reason="attempt_limit", selected_version=selected.snapshot_id))
    return eval_path, run, files, applied


def test_minimal_eval_yaml_omits_orchestrator_loop_scope_and_repetitions(tmp_path, monkeypatch, local_component_checks):
    install_synthetic_benchmark(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "offline")

    base_cfg = configuration(
        method="gepa",
        mode="baseline",
        overrides=dict(evaluation=dict(benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1))))),
    )
    eval_path = tmp_path / "eval.yaml"
    eval_path.write_text(yaml.safe_dump(_minimal_eval_doc(base_cfg), sort_keys=False), encoding="utf-8")

    loaded = load_experiment(eval_path)
    config = loaded["config"]
    assert run_mode(config) == "baseline"
    assert config["orchestrator"] == dict(use="evaluation", config={}, operators={})
    assert {
        k: config["loop"][k] for k in ("max_attempts", "run_seed", "max_retries", "budget")
    } == dict(max_attempts=0, run_seed=42, max_retries=0, budget={})
    assert config["loop"]["stage_timeout"] > 0
    assert config["evaluation"]["repetitions"] == 1
    assert "scope" not in config

    plan = plan_experiment(eval_path, tmp_path / "planned")
    assert plan["recipe"]["orchestrator"] == dict(use="evaluation", config={}, operators={})
    prepared = prepare_experiment(eval_path, tmp_path / "prepared/input", offline=True)
    recipe = yaml.safe_load(prepared.read_text(encoding="utf-8"))
    assert recipe["orchestrator"] == dict(use="evaluation", config={}, operators={})
    assert recipe["loop"]["max_attempts"] == 0


def test_cli_prepare_from_run_auto_and_subset_ablation(tmp_path, monkeypatch, capsys, local_component_checks):
    eval_path, source_run, initial_files, applied = _source_run_from_baseline(tmp_path, monkeypatch)

    full_out = tmp_path / "eval-full"
    code = cli.main(
        [
            "prepare",
            "--config",
            str(eval_path),
            "--output",
            str(full_out),
            "--offline",
            "--from-run",
            str(source_run),
        ]
    )
    assert code == 0
    capsys.readouterr()

    meta = json.loads((full_out / "reports/experiment.json").read_text(encoding="utf-8"))
    assert meta["transfer"] == {"from": str(source_run.resolve()), "resources": ["prompt", "skill"]}
    yaml_text = (full_out / "reports/experiment.yaml").read_text(encoding="utf-8")
    assert "transfer" not in yaml.safe_load(yaml_text)
    provenance = json.loads((full_out / "input/transfer-provenance.json").read_text(encoding="utf-8"))
    assert provenance["resources"] == ["prompt", "skill"]
    assert (full_out / "input/source" / ALT_PROMPT).read_bytes() == applied[ALT_PROMPT].content
    assert (full_out / "input/source/skills/main/SKILL.md").read_bytes() == applied["skills/main/SKILL.md"].content

    loaded = load_experiment(eval_path)["config"]
    proof_full, orig_full, _ = transfer_inputs(full_out, loaded, transfer=meta["transfer"])
    assert proof_full["resources"] == ["prompt", "skill"]
    assert set(orig_full) == set(initial_files)

    # Digest protection still holds on resume after transfer prepare.
    meta_tampered = dict(meta, transfer={"from": str(source_run.resolve()), "resources": ["prompt"]})
    (full_out / "reports/experiment.json").write_text(json.dumps(meta_tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="Frozen"):
        experiment_run.execute(full_out, resume=True, prepare_only=True, offline=True)

    # Subset ablation via --resources prompt keeps skill at baseline.
    subset_out = tmp_path / "eval-prompt-only"
    code_sub = cli.main(
        [
            "prepare",
            "--config",
            str(eval_path),
            "--output",
            str(subset_out),
            "--offline",
            "--from-run",
            str(source_run),
            "--resources",
            "prompt",
        ]
    )
    assert code_sub == 0
    capsys.readouterr()
    sub_meta = json.loads((subset_out / "reports/experiment.json").read_text(encoding="utf-8"))
    assert sub_meta["transfer"] == {"from": str(source_run.resolve()), "resources": ["prompt"]}
    assert (subset_out / "input/source" / ALT_PROMPT).read_bytes() == applied[ALT_PROMPT].content
    assert (
        subset_out / "input/source/skills/main/SKILL.md"
    ).read_bytes() == initial_files["skills/main/SKILL.md"].content
    proof_sub, _, _ = transfer_inputs(subset_out, loaded, transfer=sub_meta["transfer"])
    assert proof_sub["resources"] == ["prompt"]


def test_cli_evaluate_threads_from_run_and_resources_to_execute(tmp_path, monkeypatch, capsys):
    captured = {}
    eval_path = write_config(tmp_path / "eval.yaml", mode="baseline")
    source_run = tmp_path / "source-run"
    source_run.mkdir()

    def fake_execute(output, **kwargs):
        captured["output"] = output
        captured.update(kwargs)
        return dict(output=str(output), command="evaluate"), 0

    monkeypatch.setattr(experiment_run, "execute", fake_execute)
    code = cli.main(
        [
            "evaluate",
            "--config",
            str(eval_path),
            "--output",
            str(tmp_path / "eval-out"),
            "--from-run",
            str(source_run),
            "--resources",
            "skill,prompt",
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert captured["evaluate_only"] is True
    assert captured["transfer"] == {"from": str(source_run), "resources": ["skill", "prompt"]}


def test_cli_and_yaml_reject_invalid_transfer_combinations(tmp_path, capsys):
    eval_path = write_config(tmp_path / "eval.yaml", mode="baseline")
    evo_path = write_config(tmp_path / "evo.yaml", method="gepa", mode="evolution")
    src = tmp_path / "src"
    src.mkdir()

    bad_yaml = tmp_path / "bad.yaml"
    doc = yaml.safe_load(eval_path.read_text(encoding="utf-8"))
    bad_doc = dict(doc, transfer={"from": str(src), "resources": ["prompt"]})
    bad_yaml.write_text(yaml.safe_dump(bad_doc), encoding="utf-8")
    with pytest.raises(ExperimentError, match="Unknown|expected fields"):
        load_experiment(bad_yaml)

    cases = [
        ["prepare", "--config", str(eval_path), "--output", str(tmp_path / "o1"), "--resources", "prompt"],
        ["prepare", "--resume", "--output", str(tmp_path / "o2"), "--from-run", str(src)],
        [
            "evaluate",
            "--output",
            str(tmp_path / "o3"),
            "--snapshot",
            "snap-1",
            "--split",
            "test",
            "--evaluation-id",
            "eval-1",
            "--from-run",
            str(src),
        ],
        ["prepare", "--recipe", str(eval_path), "--output", str(tmp_path / "o4"), "--from-run", str(src)],
        [
            "prepare",
            "--config",
            str(eval_path),
            "--output",
            str(tmp_path / "o5"),
            "--from-run",
            str(src),
            "--resources",
            " , ",
        ],
    ]
    for argv in cases:
        assert cli.main(argv) == 2
        capsys.readouterr()

    out = tmp_path / "not-created"
    code = cli.main(["evaluate", "--config", str(evo_path), "--output", str(out), "--from-run", str(src)])
    assert code == 2
    assert not out.exists()
    capsys.readouterr()


def test_source_run_rejects_fixed_harness_edits_and_empty_changes(tmp_path, monkeypatch, local_component_checks):
    _, no_change_run, _, _ = _source_run_from_baseline(tmp_path / "unchanged", monkeypatch, changes={})
    with pytest.raises(ValueError, match="no evolved resources to transfer"):
        selected_resources(no_change_run)

    _, fixed_edit_run, _, _ = _source_run_from_baseline(
        tmp_path / "fixed",
        monkeypatch,
        changes={"harness/fixed_runner.py": FileState(b"# modified fixed harness\n")},
    )
    with pytest.raises(ValueError, match="Source changed fixed harness files"):
        selected_resources(fixed_edit_run)
