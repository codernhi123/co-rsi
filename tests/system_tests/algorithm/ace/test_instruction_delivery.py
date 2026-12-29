# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resume a committed reflection and deliver the selected nondefault instruction."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from corsi.application.experiment_run import execute
from corsi.harness.registry import HARNESSES
from tests.support.liteagent_http import provider
from tests.support.liteagent_search import offline_scene as offline_scene
from tests.unit_tests.run.experiment_configurations import configuration

pytestmark = pytest.mark.replay_e2e

MARKER = "REUSABLE_METHOD_RULE"


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.usefixtures("offline_scene")
def test_resume_delivers_selected_alternate_instruction_to_test(tmp_path, monkeypatch):
    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(
            HARNESSES["liteagent"],
            instruction_file="prompts/alternate.md",
            resources="tests.support.liteagent_search:materialize_alternate",
        ),
    )
    workers = []
    requests = []

    def reply(response):
        request = requests[-1]
        text = str(request["messages"])
        if request["model"] == "worker-test":
            workers.append(text)
            private_markers = ("VAL_QUESTION_", "TEST_QUESTION_", "GATE_QUESTION_", "SEALED_QUESTION_")
            assert all(marker not in text for marker in private_markers)
            if "[ACE: reflect]" in text:
                output = dict(reasoning="Train evidence", key_insight="Apply a reusable rule", bullet_tags=[])
            elif "[ACE: curate]" in text:
                output = dict(
                    reasoning="Train evidence",
                    operations=[dict(type="ADD", section="general", content=MARKER)],
                )
            else:
                pytest.fail(f"Unexpected ACE Worker request: {text}")
            response["choices"][0]["message"]["content"] = json.dumps(output)
        else:
            response["choices"][0]["message"]["content"] = "42" if MARKER in text else "wrong"

    config = tmp_path / "method.yaml"
    config.write_text(
        yaml.safe_dump(
            configuration(
                method="ace",
                mode="evolution",
                harness="liteagent",
                dataset="sampled",
                overrides=dict(
                    benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
                    evolution=dict(modules=dict(instruction=["prompts/alternate.md"])),
                    orchestrator=dict(config=dict(num_epochs=1, batch_size=1, max_reflection_rounds=2, eval_steps=1)),
                    agent=dict(
                        target=dict(max_turns=1, max_tokens=256),
                        worker=dict(execution="process", container_image=None, max_tokens=4096, upstream_stream=True),
                    ),
                ),
            )
        )
    )
    # Standalone authored YAML directory remains self-contained without an explicit template file.
    standalone = tmp_path / "standalone"
    standalone.mkdir()
    config = config.rename(standalone / config.name)
    assert list(standalone.iterdir()) == [config]
    root = tmp_path / "experiment"
    with provider(transform=reply) as (llm, recorded):
        requests = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME="worker-test",
        ).items():
            monkeypatch.setenv(key, value)
        prepared, code = execute(root, config=config, offline=True, prepare_only=True)
        assert code == 0 and prepared["model_calls"] == 0 and not requests
        from corsi.algorithm.ace.operators.optimize import ace_playbook_updater
        from corsi.application.experiment import load_experiment
        from corsi.application.recipe.scope import query_experiment_scope
        from corsi.kernel.assembly import PreparedRun

        recipe = yaml.safe_load((root / "input/recipe.yaml").read_text())
        preview = query_experiment_scope(load_experiment(config)["config"], {})["selection"]
        updater = recipe["orchestrator"]["operators"]["optimize"]
        assert preview["operators"]["optimize"] == updater
        assert updater["name"] == "ACEPlaybookUpdater"
        assert updater["config"]["optimization_object"]["paths"] == ["prompts/alternate.md"]
        original = PreparedRun.run

        def interrupt(self):
            def stop(label):
                if label == "call:committed" and self._kernel.journal.get(
                    "call:attempt-0-reflection-0:diagnose:terminal"
                ):
                    raise RuntimeError("interrupt after committed reflection")

            self._kernel.checkpoint = stop
            return original(self)

        with monkeypatch.context() as patch:
            patch.setattr(PreparedRun, "run", interrupt)
            with pytest.raises(RuntimeError, match="interrupt after committed reflection"):
                execute(root, resume=True, audit_final=True)
        assert len(workers) == 1 and "[ACE: reflect]" in workers[0]
        saved = Path.read_bytes

        def changed_source(module):
            source = Path(module.__file__).resolve()

            def read(path):
                raw = saved(path)
                return raw + b"\n# changed during interruption\n" if path.resolve() == source else raw

            return read

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", changed_source(ace_playbook_updater))
            result, code = execute(root, resume=True, audit_final=True)
        report = json.loads((root / "reports/report.json").read_bytes())
        assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1, dict(
            code=code,
            score=result.get("metrics"),
            failures=[row.get("terminal", {}).get("event", {}).get("reason") for row in report["attempts"]],
            workers=len(workers),
        )
        assert report["selected_version"] != report["root_id"] and workers
        assert all(r["stream"] for r in requests if r["model"] == "worker-test")
        assert sum("[ACE: reflect]" in prompt for prompt in workers) == 2
        assert sum("[ACE: curate]" in prompt for prompt in workers) == 1
        assert report["operators"]["optimize"]["name"] == "ACEPlaybookUpdater"
        optimize_requests = []
        for path in (root / "run/executions").glob("*/request.json"):
            request = json.loads(path.read_bytes())
            if request.get("method") == "edit":
                optimize_requests.append(request)
        assert len(optimize_requests) == 2  # tally and curate, with no tally model request
        assert {req["operator"]["name"] for req in optimize_requests} == {"ACEPlaybookUpdater"}
        curate = next(row for row in report["attempts"] if row["attempt_id"] == "attempt-0-curate")
        terminal = curate["terminal"]["event"]
        assert terminal["parent"]["snapshot_id"] == report["root_id"]
        assert terminal["candidate"]["snapshot_id"] == report["selected_version"]
        events = (row["event"] for row in curate["records"])
        optimized = next(
            event
            for event in events
            if event["kind"] == "call_result" and (event.get("metadata") or {}).get("stage") == "optimize"
        )
        assert optimized["metadata"]["snapshot_id"] == report["selected_version"]
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, actual_diff

        store = SnapshotStore(root / "run", FileRules(lambda _: True, "test"), create=False)
        before = store.load(terminal["parent"]["snapshot_id"]).files
        after = store.load(terminal["candidate"]["snapshot_id"]).files
        (change,) = actual_diff(before, after)
        assert change.path == "prompts/alternate.md" and change.kind == "modified"
        target_requests = (request for request in requests if request["model"] == "target-test")
        retries = [
            request
            for request in target_requests
            if "REFLECTION FROM THE PREVIOUS ATTEMPT:" in str(request["messages"])
        ]
        (retry,) = retries
        assert "Apply a reusable rule" in str(retry["messages"])
        trains = [e for e in report["evaluations"] if e["split"] == "train"]
        assert len(trains) == 2 and all(e["complete"] and e["valid"] == e["planned"] == 1 for e in trains)
        (final,) = [row for row in report["evaluations"] if row["split"] == "test"]
        assert final["complete"] and final["snapshot_id"] == report["selected_version"]
        before = len(requests)
        restored, code = execute(root, resume=True, audit_final=True)
        assert code == 0 and restored["metrics"] == result["metrics"] and len(requests) == before
        assert not (root / "input/source/prompts/system.md").exists()
        assert "ACE" in (root / "README.md").read_text()
