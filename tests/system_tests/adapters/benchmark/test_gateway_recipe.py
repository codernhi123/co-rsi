import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from tests.support.replay import chat_json_response, dynamic_replay_server
from tests.system_tests.adapters.benchmark.test_public_completion_recipe import rows


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.replay_e2e
def test_gateway_hybrid_actual_http_ledger_and_resume(recipe_config, tmp_path, monkeypatch):
    calls = []

    def respond(request):
        calls.append(request.body)
        answer = dict(status="pass", score=1, reason="Observed required text", evidence_refs=["answer"])
        return {
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body_json": chat_json_response(
                message={"role": "assistant", "content": json.dumps(answer)},
                usage={"prompt_tokens": 17, "completion_tokens": 9, "total_tokens": 26},
                model="fixture",
            ),
        }

    monkeypatch.setenv("CORSI_TEST_KEY", "fixture")
    native_rows = rows()
    for row in native_rows:
        row["plan"]["checks"] = row["plan"]["checks"][:1]
        row["plan"]["checks"][0].update(method="llm", params={"rubric": "Verify required text exists"})
    n = tmp_path / "native.json"
    n.write_text(json.dumps(native_rows))
    c = tmp_path / "checks.json"
    c.write_text(json.dumps(rows()))
    v = recipe_config
    v["target"]["adapter"] = dict(module="tests.support.configured_judge", name="TextTarget")
    v["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.hybrid.benchmark",
        name="HybridBenchmark",
        config=dict(
            native=dict(
                module="tests.support.gateway_native",
                name="GatewayNative",
                config=dict(
                    manifest=str(n),
                    model=dict(name="fixture", base_url_env="CORSI_TEST_ENDPOINT", api_key_env="CORSI_TEST_KEY"),
                ),
            ),
            checks={"manifest": str(c)},
            native_requirements={"required_pass": 1},
        ),
    )
    v["evaluation"]["primary_metric"] = "native.quality_lower_bound"
    v["loop"]["max_attempts"] = 0
    directory = tmp_path / "run"
    with dynamic_replay_server(respond, host="127.0.0.1", protocol="chat", model="fixture") as server:
        monkeypatch.setenv("CORSI_TEST_ENDPOINT", server.base_url)
        with create_run(normalize_recipe(v, base_dir=tmp_path), run_dir=directory) as run:
            report = run.evaluate(run.root_id, "val", evaluation_id="gateway-val")
        assert report["complete"] and report["metrics"]["native_pass"] == 1
        with resume_run(directory) as run:
            assert run.evaluate(run.root_id, "val", evaluation_id="gateway-val") == report
        assert len(calls) == 1
        records = []
        for p in directory.rglob("*.json"):
            try:
                d = json.loads(p.read_text())
            except (ValueError, UnicodeError):
                continue
            if isinstance(d, dict) and d.get("context", {}).get("purpose") == "grading_usage":
                if d.get("model") == "fixture" and "call_id" in d:
                    records.append(d)
        unique = {r["call_id"]: r for r in records}
        assert len(unique) == 1
        fact = next(iter(unique.values()))
        assert fact["metering"] == "gateway" and fact["usage"]["known_tokens"] == 26 and fact["granularity"] == "detail"
