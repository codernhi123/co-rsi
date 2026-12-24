# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public doctor behavior, side-effect boundaries and shared validation."""

import json
import os

import pytest
import yaml

from corsi.application.doctor import diagnose
from corsi.cli import main
from corsi.kernel.recipe import load_recipe
from tests.support.recipe import make_config


def test_active_cancel_before_launch_returns_cancelled(monkeypatch, capsys):
    result = diagnose(active=True, cancelled=lambda: True)
    from corsi.cli import doctor_exit_code

    assert doctor_exit_code(result) == 130


def test_model_probe_local_server_exactly_one_bounded_request(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from corsi.application.doctor_probes import model_probe

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setenv("CORSI_PROBE_TEST_KEY", "local-only-test-key")
    try:
        model_probe(
            {
                "worker": {
                    "api_base": f"http://127.0.0.1:{server.server_port}/v1",
                    "model": "local",
                    "api_key_env": "CORSI_PROBE_TEST_KEY",
                }
            },
            None,
            lambda: False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert len(requests) == 1
    assert requests[0]["max_tokens"] == 16 and requests[0]["stream"] is False


def test_model_probe_does_not_follow_redirects(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.error import HTTPError

    from corsi.application.doctor_probes import ModelProbe

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/second-service")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setenv("CORSI_REDIRECT_TEST", "local-key")
    try:
        with pytest.raises(HTTPError):
            ModelProbe().request(
                dict(
                    api_base=f"http://127.0.0.1:{server.server_port}/v1",
                    model="local",
                    api_key_env="CORSI_REDIRECT_TEST",
                )
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert requests == ["/v1/chat/completions"]


@pytest.mark.parametrize("token_limit", [None, 1000])
@pytest.mark.usefixtures("local_component_checks")
def test_missing_model_price_warns_and_allows_cost_policy_downgrade(tmp_path, capsys, token_limit):
    from corsi.kernel.assembly import create_run

    config = make_config(tmp_path)
    prices = tmp_path / "prices.yaml"
    prices.write_text("unit: per_million_tokens\nproviders: {}\n")
    config["loop"]["budget"] = dict(cost_limit=1, token_limit=token_limit, currency="USD", price_file=str(prices))
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(config))
    args = ["doctor", "--recipe", str(path), "--components", "--format", "json"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert next(c for c in result["checks"] if c["id"] == "model.prices")["status"] == "warn"
    assert main(args + ["--strict"]) == 1
    capsys.readouterr()
    with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
        assert run.directory.exists()
        assert run._kernel.meter.token_limit == token_limit
    from tests.support.recipe import journal

    policy = journal(tmp_path / "run", run.run_id).get("recipe:cost-policy")
    assert policy["cost_limit_ignored_reason"]
    from corsi.report.reporting import read_report

    usage = read_report(tmp_path / "run")["usage"]
    assert usage["configured_cost_limit"] == "1"
    assert usage["effective_cost_limit"] is None and usage["cost_limit_ignored"]
    assert usage["cost_limit_ignored_reason"] == policy["cost_limit_ignored_reason"]


def test_broker_liteagent_does_not_require_provider_secrets_on_scheduler(monkeypatch):
    from corsi.application.doctor import environment_checks

    monkeypatch.delenv("CORSI_TEST_BROKER_KEY", raising=False)
    monkeypatch.delenv("CORSI_TEST_BROKER_BASE", raising=False)
    monkeypatch.setenv("CORSI_TEST_BROKER_MODEL", "fixture")
    config = dict(
        target=dict(
            adapter=dict(
                module="corsi.adapters.target.local",
                name="LocalTarget",
                config=dict(
                    backend="liteagent",
                    container_image="local:test",
                    api_key_env="CORSI_TEST_BROKER_KEY",
                    base_url_env="CORSI_TEST_BROKER_BASE",
                    model_env="CORSI_TEST_BROKER_MODEL",
                ),
            )
        )
    )
    monkeypatch.setattr("corsi.application.doctor.shutil.which", lambda name: None)
    checks = environment_checks(config)
    assert next(c for c in checks if c["id"] == "container.runtime")["status"] == "fail"
    credentials = next(c for c in checks if c["id"] == "model.credentials")
    assert credentials["status"] == "fail"
    assert set(credentials["evidence"]) == {
        "CORSI_TEST_BROKER_KEY",
        "CORSI_TEST_BROKER_BASE",
        "CORSI_TEST_BROKER_MODEL",
    }
    config["target"]["adapter"]["config"]["container_image"] = None
    credentials = next(c for c in environment_checks(config) if c["id"] == "model.credentials")
    assert credentials["status"] == "fail"


@pytest.mark.skipif(os.name != "posix", reason="fixture Docker command is a POSIX script")
def test_deep_docker_probe_cancellation_confirms_cleanup(tmp_path, monkeypatch):
    from corsi.application.doctor_probes import container_probe

    marker = tmp_path / "container"
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
case "$1" in
    image) exit 0 ;;
    create) touch "$CORSI_TEST_DOCKER_MARKER"; sleep 30 ;;
    rm) rm "$CORSI_TEST_DOCKER_MARKER" ;;
    *) exit 2 ;;
esac
""")
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    monkeypatch.setenv("CORSI_TEST_DOCKER_MARKER", str(marker))

    with pytest.raises(InterruptedError):
        container_probe("local:fixture", marker.exists)
    assert not marker.exists()


def test_bad_data_does_not_run_scope_or_components(tmp_path, monkeypatch):
    path = tmp_path / "recipe.yaml"
    data = make_config(tmp_path)
    data["orchestrator"]["operators"].pop("gate")
    path.write_text(yaml.safe_dump(data))
    from corsi.kernel.dispatch import preflight

    monkeypatch.setattr(preflight, "scope_self_check", lambda **kw: pytest.fail("Invalid data launched scope"))
    result = diagnose(recipe=path, components=True)
    from corsi.cli import doctor_exit_code

    assert doctor_exit_code(result) == 2
    assert any(c["id"] == "host.python" and c["status"] == "pass" for c in result["checks"])
    assert any(c["id"] == "process.scope" and c["status"] == "blocked" for c in result["checks"])
