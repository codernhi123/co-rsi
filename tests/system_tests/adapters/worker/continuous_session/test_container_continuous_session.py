# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise a native-session fixture through the formal run and real Docker Broker."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.substrate.sandbox.docker_api import DockerAPI
from tests.support.container_resources import assert_removed
from tests.support.sandbox_broker import SECRET, service
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config, session_directory

pytestmark = pytest.mark.live_env


class ExitBeforeResult(AgenticMutator):
    def optimize(self, candidate, diagnosis, ctx):
        result = super().optimize(candidate, diagnosis, ctx)
        from corsi.adapters.worker.continuous_session.turn import session_location

        location = session_location(self.config["session"], ctx, self.session_scope(ctx))
        checkpoint_root = Path(location["directory"]) / "broker-checkpoints"
        witness = checkpoint_root / "injected-exit.json"
        if ctx.call_id == "attempt-1" and not witness.exists():
            witness.write_bytes((checkpoint_root.parent / "session.json").read_bytes())
            os._exit(79)
        return result


class ExitBeforeClaim(AgenticMutator):
    def prepare_session(self, workspace, state, prompt_file, ctx):
        from corsi.adapters.worker.continuous_session.turn import session_location

        location = session_location(self.config["session"], ctx, self.session_scope(ctx))
        checkpoint_root = Path(location["directory"]) / "broker-checkpoints"
        witness = checkpoint_root / "injected-exit.json"
        if ctx.call_id == "attempt-1" and not witness.exists():
            witness.write_bytes((checkpoint_root.parent / "session.json").read_bytes())
            os._exit(79)
        return super().prepare_session(workspace, state, prompt_file, ctx)


@pytest.fixture
def container_run(tmp_path, recipe_config, monkeypatch):
    image = os.environ.get("CORSI_SESSION_TEST_IMAGE")
    if not image:
        pytest.skip("Requires the current image with the offline native session fixture installed")
    seed = tmp_path / "seed"
    (seed / "solver.py").rename(seed / "main.py")
    recipe_config["target"]["include"] = ["main.py"]
    recipe_config["scope"]["editable"] = ["main.py"]
    recipe_config["worker"] = None
    operators = recipe_config["orchestrator"]["operators"]
    operators["filter"]["config"]["required_entries"] = {"main.py": True}
    operators["optimize"] = {
        "module": "corsi.orchestration.operator.optimize.agentic_mutator",
        "name": "AgenticMutator",
        "config": dict(
            config(tmp_path),
            sandbox=dict(profile="container", image=image),
        ),
    }
    broker_root = tmp_path / "broker"
    broker = ExperimentBroker(
        broker_root,
        SECRET,
        {
            "offline-no-model": dict(
                llm=dict(
                    api_key="synthetic",
                    base_url="http://127.0.0.1:9/v1",
                    model_name="offline-no-model",
                    max_tokens=16,
                ),
                max_calls=1,
                timeout=5,
            )
        },
        [image],
    )
    with service(broker) as url:
        auth = tmp_path / "auth"
        auth.write_text(SECRET)
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(auth))
        yield recipe_config, broker_root


def test_container_session_resumes_verified_history_after_interrupted_turn(tmp_path, container_run):
    recipe, broker_root = container_run
    recipe["loop"].update(max_attempts=3, max_retries=0, stage_timeout=12)
    recipe["orchestrator"]["operators"]["optimize"]["config"]["session"]["driver"]["mode"] = "hang-second-attempt"
    with create_run(normalize_recipe(recipe, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert len(result["versions"]) == 3
        archive = run._kernel.archive
        assert archive.get("attempt-1:terminal")["event"]["status"] == "failed"
        facts_paths = archive.directory.glob("executions/*/artifacts/session-continuity.json")
        facts = [json.loads(path.read_bytes()) for path in facts_paths]
        assert {fact["attempt_id"] for fact in facts} == {"attempt-0", "attempt-2"}
        assert {fact["native_session_id"] for fact in facts} == {"offline-native-session"}
        assert sorted(fact["sequence"] for fact in facts) == [1, 2]
        assert any(fact["resumed"] for fact in facts)
        diffs_paths = archive.directory.glob("executions/*/artifacts/agentic-diff.json")
        diffs = [json.loads(path.read_bytes()) for path in diffs_paths]
        assert len(diffs) == 2
        assert all(row["files"][0]["path"] == "main.py" for row in diffs)
    with resume_run(tmp_path / "run") as run:
        restored = run.run()
        assert restored["selected_version"] == result["selected_version"]
    root = session_directory(tmp_path) / "broker-checkpoints"
    state = json.loads((root / "2/offline-native.json").read_bytes())
    assert [row["attempt_id"] for row in state["history"]] == ["attempt-0", "attempt-2"]
    assert "# edited by offline turn" in state["history"][1]["parent"]
    receipts = [json.loads(path.read_bytes()) for path in broker_root.glob("*.json")]
    assert len(receipts) == 3
    for receipt in receipts:
        assert receipt["cleanup_confirmed"]
        assert_removed(DockerAPI(), receipt["resources"])


@pytest.mark.parametrize("window", ["before_claim", "before_result", "after_result"])
def test_container_session_recovers_outer_publication_windows(tmp_path, container_run, window):
    recipe, broker_root = container_run
    recipe["loop"].update(max_attempts=3, max_retries=1, stage_timeout=30)
    optimize = recipe["orchestrator"]["operators"]["optimize"]
    if window != "after_result":
        optimize.update(
            module=__name__,
            name="ExitBeforeClaim" if window == "before_claim" else "ExitBeforeResult",
        )
    run_dir = tmp_path / "run"
    root = session_directory(tmp_path) / "broker-checkpoints"
    with create_run(normalize_recipe(recipe, base_dir=tmp_path), run_dir=run_dir) as run:

        def stop_after_interrupted_execution(label):
            second = run._kernel.journal.get("attempt-1:optimize:start:0")
            if label == "optimize:result" and second is not None:
                raise RuntimeError("stop before retry")

        run._kernel.checkpoint = stop_after_interrupted_execution
        with pytest.raises(RuntimeError, match="stop before retry"):
            run.run()
        if window == "before_claim":
            witness = json.loads((root / "injected-exit.json").read_bytes())
            assert witness["status"] == "active" and witness["sequence"] == 1
        else:
            witness = json.loads((root.parent / "session.json").read_bytes())
            assert witness["status"] == "ready" and witness["sequence"] == 2
            assert witness["attempts"] == ["attempt-0", "attempt-1"]
        assert run._kernel.journal.get("attempt-1:optimize") is None
        started = run._kernel.journal.get("attempt-1:optimize:start:0")
        assert started is not None
        token = hashlib.sha256(started["execution_id"].encode()).hexdigest()
        execution = run._kernel.executor.directory / token
        assert (execution / "finished.json").is_file()
        assert (execution / "result.json").exists() == (window == "after_result")
    receipts = [json.loads(path.read_bytes()) for path in broker_root.glob("*.json")]
    interrupted = [row for row in receipts if row["execution_id"] == started["execution_id"] + ":edit"]
    assert len(interrupted) == (0 if window == "before_claim" else 1)
    for receipt in interrupted:
        assert receipt["cleanup_confirmed"]
        assert_removed(DockerAPI(), receipt["resources"])

    with resume_run(run_dir) as run:
        result = run.run()
        journal = run._kernel.journal
        status = journal.get("attempt-1:optimize:execution:0")["status"]
        retry = journal.get("attempt-1:optimize:execution:1")
        if window == "after_result":
            assert status == "completed" and retry is None
        else:
            assert status == "failed" and retry["status"] == "completed"
        assert journal.get("attempt-1:optimize:execution:2") is None
        assert len(result["versions"]) == 4
    checkpoint = json.loads((root / "3/offline-native.json").read_bytes())
    assert [row["attempt_id"] for row in checkpoint["history"]] == ["attempt-0", "attempt-1", "attempt-2"]
    assert checkpoint["history"][1]["parent"].count("# edited by offline turn") == 1
    assert checkpoint["history"][2]["parent"].count("# edited by offline turn") == 2
    receipts = [json.loads(path.read_bytes()) for path in broker_root.glob("*.json")]
    expected_count = 4 if window == "before_result" else 3
    assert len(receipts) == expected_count
    for receipt in receipts:
        assert receipt["cleanup_confirmed"]
        assert_removed(DockerAPI(), receipt["resources"])
    with resume_run(run_dir) as run:
        assert run.run()["versions"] == result["versions"]
    assert len(list(broker_root.glob("*.json"))) == expected_count
