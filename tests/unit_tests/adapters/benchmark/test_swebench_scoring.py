# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
import os
import subprocess
import tarfile
from hashlib import sha256
from io import BytesIO

import pytest

from corsi.adapters.benchmark.swebench.scoring import (
    DependencySetupError,
    OfflineDependencyError,
    ScoringError,
    prediction,
    score_report,
    scoring_identity,
)


@pytest.mark.parametrize(
    ("dependency_setup", "instance_logged", "failure", "retry"),
    [
        (True, False, b"requests.exceptions.ConnectionError: unreachable", True),
        (True, True, b"requests.exceptions.ConnectionError: unreachable", False),
    ],
)
def test_official_scoring_only_retries_network_errors_in_dependency_setup(
    tmp_path,
    monkeypatch,
    dependency_setup,
    instance_logged,
    failure,
    retry,
):
    from corsi.adapters.benchmark.swebench import official

    calls = []
    waits = []
    if instance_logged:
        (tmp_path / "logs" / "run_evaluation").mkdir(parents=True)

    def run(command, *, stderr, timeout, **kwargs):
        calls.append(timeout)
        if len(calls) == 1:
            if dependency_setup:
                stderr.write(b'File "test_spec.py", line 215, in make_test_spec\n')
                stderr.write(b'File "python.py", line 141, in get_requirements_by_commit\n')
            stderr.write(failure + b"\n")
            return subprocess.CompletedProcess(command, 1)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(official.subprocess, "run", run)
    monkeypatch.setattr(official.time, "sleep", waits.append)
    if not retry:
        with pytest.raises(subprocess.CalledProcessError) as caught:
            official._run_evaluation(["scorer"], tmp_path, 30)
        assert caught.value.stderr == failure.split(b":", 1)[0].decode()
        assert len(calls) == 1 and not waits
    else:
        official._run_evaluation(["scorer"], tmp_path, 30)
        assert len(calls) == 2 and 0 < calls[1] <= calls[0] <= 30
        assert waits == [2]


@pytest.mark.parametrize("included_status", [503])
def test_official_cli_surfaces_transient_http_errors_for_nested_requirements(
    monkeypatch,
    included_status,
):
    import runpy
    from types import SimpleNamespace

    pytest.importorskip("swebench")
    requests = pytest.importorskip("requests")
    from swebench.harness.test_spec import python as test_spec

    from corsi.adapters.benchmark.swebench import official

    repo = "django/django"
    requirements = {
        "missing.txt": (404, ""),
        "requirements.txt": (200, "-r included.txt\nbase==1"),
        "included.txt": (included_status, "extra==2"),
    }
    requests_made = []
    collected = []

    def get(url, *, headers, timeout):
        filename = url.rsplit("/", 1)[-1]
        requests_made.append((filename, timeout))
        status, body = requirements[filename]
        return SimpleNamespace(status_code=status, text=body)

    def dispatch(*args, **kwargs):
        collected.append(test_spec.get_requirements_by_commit(repo, f"http-{included_status}"))

    monkeypatch.setitem(test_spec.MAP_REPO_TO_REQS_PATHS, repo, ["missing.txt", "requirements.txt"])
    monkeypatch.setattr(test_spec, "requests", requests)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(runpy, "run_module", dispatch)
    try:
        if included_status == 200:
            official.run_official_cli()
            assert collected == ["extra==2\nbase==1"]
        else:
            with pytest.raises(DependencySetupError, match=f"HTTP {included_status}"):
                official.run_official_cli()
            assert collected == []
        assert requests_made == [(name, official.DEPENDENCY_REQUEST_TIMEOUT) for name in requirements]
    finally:
        test_spec.get_requirements_by_commit.cache_clear()


@pytest.fixture
def django_checkout(tmp_path, monkeypatch):
    """Publish a small checkout using the production store layout."""
    from corsi.substrate.sandbox.git_workspace import WORKSPACE_STORE

    repo, commit = "django/django", "a" * 40
    monkeypatch.setenv(WORKSPACE_STORE, str(tmp_path))

    def publish(*, head=commit, link=None, digest_mismatch=False):
        archive = tmp_path / "checkout.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            files = {
                ".git/HEAD": (head + "\n").encode(),
                ".git/config": b"private git config",
                "tests/requirements/py3.txt": b"-r base.txt\nproject==1",
                "tests/requirements/base.txt": b"dependency==2",
            }
            for name, data in files.items():
                entry = tarfile.TarInfo("./" + name)
                if name == "tests/requirements/py3.txt" and link is not None:
                    entry.type = link
                    entry.linkname = "./tests/requirements/base.txt"
                    tar.addfile(entry)
                else:
                    entry.size = len(data)
                    tar.addfile(entry, BytesIO(data))
        digest = "b" * 64 if digest_mismatch else sha256(archive.read_bytes()).hexdigest()
        archive.rename(tmp_path / f"{digest}.tar.gz")
        descriptor = json.dumps(dict(key=digest, sha256=digest))
        (tmp_path / f"{digest}.json").write_text(descriptor)
        key = sha256(f"{repo}:{commit}".encode()).hexdigest()
        (tmp_path / f"checkout-{key}.json").write_text(descriptor)

    return repo, commit, publish


def test_official_cli_loads_fixed_dependency_includes_without_network(monkeypatch, django_checkout):
    import runpy

    pytest.importorskip("swebench")
    requests = pytest.importorskip("requests")
    from swebench.harness.test_spec import python as test_spec

    from corsi.adapters.benchmark.swebench import official

    repo, commit, publish = django_checkout
    publish()

    def unavailable(*args, **kwargs):
        pytest.fail("Frozen dependencies must not go to the network")

    def dispatch(*args, **kwargs):
        assert test_spec.get_requirements_by_commit(repo, commit) == "dependency==2\nproject==1"

    monkeypatch.setattr(test_spec, "requests", requests)
    monkeypatch.setattr(requests, "get", unavailable)
    monkeypatch.setattr(runpy, "run_module", dispatch)
    try:
        official.run_official_cli()
    finally:
        test_spec.get_requirements_by_commit.cache_clear()


def test_lite_preparation_freezes_official_fallback_and_nested_setup_files(monkeypatch, django_checkout, tmp_path):
    import runpy
    from types import SimpleNamespace

    pytest.importorskip("swebench")
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as parquet
    requests = pytest.importorskip("requests")
    from swebench.harness.test_spec import python as test_spec

    from corsi.adapters.benchmark.swebench import dependencies, lite, official, workspace_source
    from corsi.substrate.process.offline import offline_policy

    repo, commit, _ = django_checkout
    base = "b" * 40
    row = dict(repo=repo, base_commit=base, environment_setup_commit=commit, version="1.7")
    selected = [dict(row, instance_id=f"django__django-{number}") for number in range(2)]
    raw = tmp_path / "dataset"
    raw.mkdir()
    parquet.write_table(pa.Table.from_pylist(selected), raw / lite.FILENAME)
    monkeypatch.setattr(lite, "fetch_sources", lambda *args, **kwargs: raw)
    base_lookups = []

    def workspace(repo, commit, **kwargs):
        base_lookups.append((repo, commit))
        return {"key": commit}

    monkeypatch.setattr(workspace_source, "cached_checkout", workspace)
    monkeypatch.setitem(test_spec.MAP_REPO_TO_REQS_PATHS, repo, ["absent.txt", "deps/requirements.txt"])
    calls = []
    files = {
        "absent.txt": (404, "not found"),
        "deps/requirements.txt": (200, "-r ./base.txt\nmain==1"),
        "deps/base.txt": (200, "nested==2"),
    }

    def fetch(url, **kwargs):
        prefix = f"https://raw.githubusercontent.com/{repo}/{commit}/"
        assert url.startswith(prefix)
        path = url.removeprefix(prefix)
        calls.append(path)
        status, body = files[path]
        return SimpleNamespace(status_code=status, text=body)

    monkeypatch.setattr(requests, "get", fetch)
    instances = dict(train=[selected[0]["instance_id"]], val=[], test=[selected[1]["instance_id"]])
    destination = tmp_path / "input"
    lite.prepare(destination, tmp_path, instances, offline=False, cancelled=lambda: False)
    persisted = json.loads((destination / "manifest.json").read_bytes())
    assert [item["instance"] for item in persisted] == selected
    assert base_lookups == [(repo, base)] * 2
    assert calls == list(files)
    assert len(list(tmp_path.glob("scoring-dependency-*.json"))) == len(files)

    def reject_network(*args, **kwargs):
        pytest.fail("Offline scoring must use the frozen response")

    def reject_republish(*args, **kwargs):
        pytest.fail("Existing response records must be reused without touching the store")

    def dispatch(*args, **kwargs):
        assert test_spec.get_requirements(row) == "nested==2\nmain==1"

    monkeypatch.setattr(requests, "get", reject_network)
    monkeypatch.setattr(runpy, "run_module", dispatch)
    monkeypatch.setattr(dependencies, "durable_publish", reject_republish)
    with offline_policy(True):
        official.run_official_cli()
    official.prepare_dependencies(selected, offline=True, cancelled=lambda: False)

    for receipt in tmp_path.glob("scoring-dependency-*.json"):
        record = json.loads(receipt.read_bytes())
        if record["url"].endswith("/deps/base.txt"):
            record["body"] = "changed==3"
            receipt.write_text(json.dumps(record))
    with offline_policy(True), pytest.raises(DependencySetupError, match="checksum changed"):
        official.run_official_cli()


def test_official_offline_environment_lookup_fails_closed_before_dispatch(monkeypatch, django_checkout):
    import runpy

    pytest.importorskip("swebench")
    requests = pytest.importorskip("requests")
    from swebench.harness.test_spec import python as test_spec

    from corsi.adapters.benchmark.swebench import official
    from corsi.substrate.process.offline import offline_policy

    _, commit, _ = django_checkout
    repo = "pydata/xarray"
    row = dict(repo=repo, instance_id="pydata__xarray-test", base_commit="b" * 40, environment_setup_commit=commit)

    def reject_network(*args, **kwargs):
        pytest.fail("Offline scoring must never fetch missing dependencies")

    def dispatch(*args, **kwargs):
        test_spec.get_environment_yml(row, "testbed")

    monkeypatch.setattr(requests, "get", reject_network)
    monkeypatch.setattr(runpy, "run_module", dispatch)
    with offline_policy(True), pytest.raises(OfflineDependencyError, match=f"{repo}@{commit}"):
        official.run_official_cli()
    with pytest.raises(OfflineDependencyError, match=f"{repo}@{commit}"):
        official.prepare_dependencies([dict(row, version="0.12")], offline=True, cancelled=lambda: False)


def test_offline_scoring_dependency_failure_does_not_spend_retries(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.swebench import official

    calls = []
    message = b"Offline SWE-bench scoring dependency is missing: django/django@" + b"a" * 40 + b"/requirements.txt"

    def run(command, *, stderr, **kwargs):
        calls.append(command)
        stderr.write(official.OFFLINE_DEPENDENCY_ERROR_PREFIX + b" " + message + b"\n")
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(official.subprocess, "run", run)
    with pytest.raises(OfflineDependencyError, match="/requirements.txt"):
        official._run_evaluation(["scorer"], tmp_path, 30)
    assert calls == [["scorer"]]


def test_fresh_experiment_scopes_offline_dependency_policy_through_preparation(tmp_path, monkeypatch):
    from corsi.application import experiment, experiment_run
    from corsi.substrate.process.offline import OFFLINE_ENV, is_offline

    config = dict(evaluation=dict(benchmark=dict(use="swebench")), loop=dict(max_attempts=0))
    descriptor = dict(config=config)
    plan = dict(resolved=descriptor, checked_recipe=None)
    monkeypatch.delenv(OFFLINE_ENV, raising=False)
    monkeypatch.setattr(experiment, "validate_experiment", lambda *args, **kwargs: plan)
    monkeypatch.setattr(experiment_run, "_initialize", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(experiment_run, "_configuration", lambda path: None)
    monkeypatch.setattr(experiment_run, "metadata", lambda *args, **kwargs: dict(experiment=descriptor))
    monkeypatch.setattr(experiment_run, "_validate_action", lambda *args: None)
    monkeypatch.setattr(experiment_run, "summarize", lambda path: dict(report_error=None))

    def prepare(path, *, offline, **kwargs):
        assert path == tmp_path and offline
        assert is_offline() and OFFLINE_ENV not in os.environ

    monkeypatch.setattr(experiment_run, "_prepare", prepare)
    result, code = experiment_run.execute(tmp_path, config="fixture.yaml", prepare_only=True, offline=True)
    assert code == 0 and result["model_calls"] == 0
    assert OFFLINE_ENV not in os.environ


@pytest.mark.parametrize("defect", ["symbolic_head", "different_commit", "symlink", "hardlink", "digest", "absent"])
def test_official_cli_falls_back_to_bounded_http_for_unusable_cache(monkeypatch, django_checkout, defect):
    import runpy
    from types import SimpleNamespace

    pytest.importorskip("swebench")
    requests = pytest.importorskip("requests")
    from swebench.harness.test_spec import python as test_spec

    from corsi.adapters.benchmark.swebench import official

    repo, commit, publish = django_checkout
    defective = dict(
        symbolic_head={"head": "ref: refs/heads/main"},
        different_commit={"head": "f" * 40},
        symlink={"link": tarfile.SYMTYPE},
        hardlink={"link": tarfile.LNKTYPE},
        digest={"digest_mismatch": True},
    )
    if defect in defective:
        publish(**defective[defect])
    fetched = []

    def get(url, *, headers, timeout):
        fetched.append((url, timeout))
        return SimpleNamespace(status_code=200, text="remote==3")

    def dispatch(*args, **kwargs):
        assert test_spec.get_requirements_by_commit(repo, commit) == "remote==3"

    monkeypatch.setattr(test_spec, "requests", requests)
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(runpy, "run_module", dispatch)
    try:
        official.run_official_cli()
        url = f"https://raw.githubusercontent.com/{repo}/{commit}/tests/requirements/py3.txt"
        assert fetched == [(url, official.DEPENDENCY_REQUEST_TIMEOUT)]
    finally:
        test_spec.get_requirements_by_commit.cache_clear()


def test_dependency_cache_matches_only_canonical_fixed_github_file(django_checkout):
    from corsi.adapters.benchmark.swebench.workspace_source import cached_dependency

    repo, commit, publish = django_checkout
    publish()
    raw = f"https://raw.githubusercontent.com/{repo}/{commit}/"
    requests = (
        raw + ".git/config",
        raw + "tests/../tests/requirements/py3.txt",
        raw + "tests/requirements/missing.txt",
        raw + "tests/requirements/py3.txt?download=1",
        raw.replace(commit, "main") + "tests/requirements/py3.txt",
        raw.replace("raw.githubusercontent.com", "example.org") + "tests/requirements/py3.txt",
    )
    assert all(cached_dependency(url) is None for url in requests)


def test_preparation_reads_a_configured_legacy_workspace_store(tmp_path, monkeypatch, django_checkout):
    from corsi.adapters.benchmark.swebench.workspace_source import cached_checkout, cached_dependency
    from corsi.substrate.sandbox.git_workspace import LEGACY_WORKSPACE_STORE, WORKSPACE_STORE

    repo, commit, publish = django_checkout
    publish()
    frozen = cached_checkout(repo, commit, offline=True)
    monkeypatch.delenv(WORKSPACE_STORE)
    monkeypatch.setenv(LEGACY_WORKSPACE_STORE, str(tmp_path))

    assert cached_checkout(repo, commit, offline=True) == frozen
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/tests/requirements/base.txt"
    assert cached_dependency(url) == "dependency==2"


def test_patch_and_evaluator_identity():
    first = prediction("demo__repo-1", "first patch")
    second = prediction("demo__repo-1", "second patch")
    pinned = {"dataset_digest": "data", "evaluator_id": "evaluator"}
    assert scoring_identity(first, **pinned) == scoring_identity(first, **pinned)
    assert scoring_identity(first, **pinned) != scoring_identity(second, **pinned)
    assert scoring_identity(first, **pinned) != scoring_identity(
        first, dataset_digest="other", evaluator_id="evaluator"
    )
    assert scoring_identity(first, **pinned) != scoring_identity(first, dataset_digest="data", evaluator_id="other")
    assert prediction("demo__repo-1", "  ")["model_patch"] == ""


@pytest.mark.parametrize(
    ("field", "status", "score"),
    [
        ("resolved_ids", "resolved", 1.0),
    ],
)
def test_official_report_outcomes(field, status, score):
    instance = "demo__repo-1"
    report = {"submitted_ids": [instance], field: [instance]}
    assert score_report(instance, report) == {"status": status, "resolved": score}
    apply_failed = {"submitted_ids": ["demo"], "error_ids": ["demo"]}
    assert score_report("demo", apply_failed, patch_apply_failed=True) == {
        "status": "patch_apply_failed",
        "resolved": 0.0,
    }
    apply_failed["infra_failure_ids"] = ["demo"]
    with pytest.raises(ScoringError):
        score_report("demo", apply_failed, patch_apply_failed=True)


@pytest.mark.parametrize(
    "report",
    [
        {"submitted_ids": ["demo"], "resolved_ids": ["demo"], "unresolved_ids": ["demo"]},
    ],
)
def test_invalid_or_failed_reports_do_not_produce_scores(report):
    with pytest.raises(ScoringError):
        score_report("demo", report)


def test_patch_application_error_is_scored_only_with_official_evidence():
    report = {"submitted_ids": ["demo"], "error_ids": ["demo"]}
    assert score_report("demo", report, patch_apply_failed=True) == {
        "status": "patch_apply_failed",
        "resolved": 0.0,
    }
    report["infra_failure_ids"] = ["demo"]
    with pytest.raises(ScoringError):
        score_report("demo", report, patch_apply_failed=True)


def test_experiment_uses_exact_manifest_and_rejects_changed_digest(tmp_path, monkeypatch):
    from hashlib import sha256

    import yaml

    from corsi.adapters.benchmark.binding import resolve_type
    from corsi.adapters.benchmark.registration import registration
    from corsi.adapters.benchmark.swebench import official
    from corsi.adapters.benchmark.swebench.benchmark import SWEBench
    from corsi.application.experiment import plan_experiment
    from tests.support.paths import PROJECT

    manifest = tmp_path / "dataset.json"
    original = b'[{"split":"test","instance":{}}]'
    manifest.write_bytes(original)
    recipe = yaml.safe_load((PROJECT / "examples/swebench/jiuwenswarm-baseline-smoke.yaml").read_bytes())
    recipe["evaluation"]["benchmark"] = {
        "use": "swebench",
        "config": {
            "source": "local_manifest",
            "seed": 42,
            "counts": {"train": 0, "val": 0, "test": 1},
            "manifest": manifest.name,
            "sha256": sha256(original).hexdigest(),
        },
    }
    experiment = tmp_path / "experiment.yaml"
    experiment.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    plan = plan_experiment(experiment, tmp_path / "input")
    assert plan["data_plan"]["manifest"] == str(manifest)
    provider = registration("swebench").dataset_provider()
    binding = plan["recipe"]["evaluation"]["benchmark"]
    assert resolve_type(binding) is SWEBench
    assert binding["config"] == {"manifest": "dataset/manifest.json"}
    dataset_plan = plan["profile"]["dataset_plan"]
    verifications = []
    monkeypatch.setattr(official, "prepare_dependencies", lambda rows, **kwargs: verifications.extend(rows))
    destination = tmp_path / "frozen"
    destination.mkdir()
    context = dict(root=destination, offline=True, cancelled=lambda: False)
    provider.materialize_dataset(dataset_plan, context)
    assert (destination / "dataset/manifest.json").read_bytes() == original
    assert verifications == [{}]
    manifest.write_bytes(b"[]")
    with pytest.raises(ValueError, match="digest"):
        plan_experiment(experiment, tmp_path / "input")
    with pytest.raises(ValueError, match="digest"):
        provider.materialize_dataset(dataset_plan, context)


@pytest.mark.skipif(os.name == "nt", reason="Formal archive publication requires directory fsync")
def test_recipe_grader_keeps_private_rows_out_of_target_input(tmp_path, monkeypatch):
    from dataclasses import replace

    from corsi.adapters.benchmark.pinned_data import digest, encode
    from corsi.adapters.benchmark.swebench import benchmark
    from corsi.adapters.target.agent import _TaskArtifacts
    from corsi.contracts.benchmark import AdapterError, Task
    from corsi.contracts.models import FileState
    from corsi.kernel.evaluation.evaluator import _execution_result
    from corsi.substrate.preparation import PreparationContext, ScoringContext
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    row = {
        "instance_id": "demo__repo-1",
        "base_commit": "a" * 40,
        "repo": "demo/repo",
        "problem_statement": "Repair ordinary output formatting",
        "test_patch": "private grader patch",
    }
    workspace = {"key": "b" * 64, "sha256": "c" * 64}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                dict(
                    split="test",
                    instance=row,
                    workspace_artifact=workspace,
                )
            ]
        ),
        encoding="utf-8",
    )
    cls = benchmark.SWEBench
    config = cls.resolve_config({"manifest": str(manifest)}, base_dir=tmp_path)
    prepared = cls.prepare(config, PreparationContext(tmp_path, "smoke", "prepare", None))
    assert prepared["schema_version"] == 2
    assert prepared["conditions"]["primary_metric"] == "resolved"
    task = Task(**prepared["tasks"][0])
    descriptor = {"base_commit": row["base_commit"], "artifact": workspace}
    assert prepared["conditions"]["execution"] == {
        "workspace": {"kind": "git"},
        "result": {"kind": "git_patch"},
    }
    assert task.public_input == {"prompt": row["problem_statement"]}
    assert task.execution_input == {"workspace": descriptor}
    assert task.content_id == digest(
        encode(dict(prompt=row["problem_statement"], repo=row["repo"], workspace=descriptor))
    )
    assert prepared["conditions"]["runtime_id"] == digest(
        encode(
            [
                cls.grader_id,
                prepared["private_artifacts"][0]["sha256"],
                [task.to_record()],
            ]
        )
    )
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test harness"))
    root = store.save(build_snapshot({"prompt.txt": FileState(b"Repair the formatting")}))
    context = ScoringContext(
        prepared,
        config,
        directory=tmp_path,
        run_id="smoke",
        root_id=root.snapshot_id,
    )
    grader = cls.create(prepared, context)
    expected_patch = (
        "diff --git a/example.txt b/example.txt\n--- a/example.txt\n+++ b/example.txt\n@@ -1 +1 @@\n-old\n+new\n"
    )

    def fake_evaluation(instance, patch, *, timeout):
        assert instance == row
        assert patch == expected_patch
        assert timeout == 10
        return dict(run_id="evaluation", resolved=1.0, status="resolved")

    class _FakeGitTarget:
        requires_usage = True
        directory = tmp_path
        run_id = "smoke"
        execution = prepared["conditions"]["execution"]

        def execute(self, snapshot_id, target_task, *, timeout):
            del snapshot_id, timeout
            assert target_task.execution_input == {"workspace": descriptor}
            assert self.execution == prepared["conditions"]["execution"]
            patch_ref = _TaskArtifacts(tmp_path, "smoke").write_patch("git_patch", expected_patch.encode("utf-8"))
            return dict(
                status="completed",
                elapsed=0.01,
                output={
                    "task_id": target_task.task_id,
                    "content_id": target_task.content_id,
                    "repetition": target_task.repetition,
                    "model_patch": expected_patch,
                    "external_usage_complete": True,
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                },
                artifacts=[patch_ref],
                result_artifacts={"git_patch": patch_ref},
                usage={"tokens": 10},
                token_usage={
                    "provider": "mock",
                    "model": "test-model",
                    "complete": True,
                    "usage_unknown": False,
                    "usage": {"input_tokens": 7, "output_tokens": 3},
                    "granularity": "aggregate",
                },
            )

    target = _FakeGitTarget()
    monkeypatch.setenv("CORSI_EXECUTION_ID", "execute")
    execution = target.execute(root.snapshot_id, task, timeout=10)
    output = _execution_result(execution, task, root.snapshot_id, target)
    assert output["payload"]["model_patch"] == expected_patch
    assert context.read_execution_artifact(output, "git_patch") == expected_patch.encode()
    named_patch = output["result_artifacts"]["git_patch"]
    assert named_patch in output["artifacts"]

    monkeypatch.setattr(benchmark, "evaluate_patch", fake_evaluation)
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade")
    result = grader.grade(
        task,
        dict(
            output,
            payload=dict(output["payload"], model_patch="untrusted inline patch"),
        ),
        timeout=10,
    )
    assert result["scores"] == {"resolved": 1.0, "tokens": 10}
    evidence = result["artifacts"][0]["path"]
    assert evidence.startswith("grading-evidence/") and evidence.endswith("/swebench-grades/evaluation.json")
    assert (tmp_path / evidence).is_file()
    with pytest.raises(AdapterError, match="mismatched"):
        grader.grade(replace(task, repetition=1), output, timeout=10)
    with pytest.raises(AdapterError, match="mismatched"):
        grader.grade(task, dict(output, result_artifacts={}), timeout=10)

    manifest.write_text(json.dumps([dict(split="test", instance=row)]))
    with pytest.raises(ValueError, match="workspace artifact"):
        cls.prepare(config, PreparationContext(tmp_path, "smoke", "prepare", None))

    def unavailable(*args, **kwargs):
        raise DependencySetupError("dependency network unavailable")

    monkeypatch.setattr(benchmark, "evaluate_patch", unavailable)
    with pytest.raises(AdapterError, match="dependency network unavailable") as exc:
        grader.grade(task, output, timeout=10)
    assert exc.value.retryable and not exc.value.fatal and exc.value.wait == 30
