# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local checks for Agent case cards."""

import json

from tests.support.rsi_lab import lab as lab


def test_bootstrap_keeps_live_preflight_out_of_catalog(lab, monkeypatch):
    api, core, root = lab
    catalog = {"success": True, "experiments": [{"path": "demo", "backend": "agent"}]}
    monkeypatch.setattr(core, "build_catalog", lambda root, force: catalog)
    checks = []

    def images(args, timeout):
        checks.append(args)
        return ""

    monkeypatch.setattr(core, "docker_text", images)
    light = api.dispatch("GET", "/api/bootstrap", {"light": "1"}, default_root=str(root))
    assert light["catalog_pending"] and not checks
    full = api.dispatch("GET", "/api/bootstrap", default_root=str(root))
    assert full["experiments"][0]["preflight"]["missing_images"]
    assert len(checks) == 1
    assert "settings" not in catalog and "preflight" not in catalog["experiments"][0]


def test_preflight_reads_live_images_without_changing_catalog(lab, monkeypatch):
    _, core, root = lab
    rows = [dict(path="example", backend="agent", case_images=["worker:local"] * 2)]
    outputs = iter([None, "", "runner:latest\nworker:local\n"])
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: next(outputs))

    def check():
        return core.case_preflight(root, rows, {"image": "runner"})[0]["preflight"]

    offline = check()
    assert not offline["docker"] and not offline["missing_images"]
    assert check()["missing_images"] == ["runner", "worker:local"]
    assert check() == dict(docker=True, missing_images=[], missing_environment=[])
    assert "preflight" not in rows[0]


def test_artifact_checks_auxiliary_image_and_reports_names_only(lab, monkeypatch):
    _, core, root = lab
    folder = root / "examples" / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "rsi-lab-artifact.yaml"
    path.write_text(
        "runtime_image: localhost:5000/demo\n"
        "required_environment: [DEMO_KEY, DEMO_URL]\n"
        "environment_fallbacks: {DEMO_KEY: DEMO_DEFAULT}\n"
        "docker_images: [paper-tex:min]\n",
        encoding="utf-8",
    )
    (folder / "recipe.yaml").write_text("{}", encoding="utf-8")
    (folder / "plugin-runtime.Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / ".env").write_text("DEMO_DEFAULT=private-value\n", encoding="utf-8")
    monkeypatch.delenv("DEMO_URL", raising=False)
    monkeypatch.delenv("DEMO_KEY", raising=False)
    monkeypatch.setattr(core, "_artifact_templates", lambda root: ({"artifact:demo": (root, path)}, []))
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: "localhost:5000/demo:latest")
    rows = [dict(path="artifact:demo", optimization_objects=["artifact"])]
    check = core.case_preflight(root, rows, {})[0]["preflight"]
    assert check["missing_images"] == ["paper-tex:min"]
    assert "build" not in check
    monkeypatch.setattr(core, "docker_text", lambda args, timeout: "")
    missing = core.case_preflight(root, rows, {})[0]["preflight"]
    assert missing["build"] == "docker build -f examples/demo/plugin-runtime.Dockerfile -t localhost:5000/demo ."
    assert check["missing_environment"] == ["DEMO_URL"]
    assert "private-value" not in json.dumps(check)
    path.unlink()
    assert core.case_preflight(root, rows, {})[0]["preflight"]["unknown"]


def test_worker_preflight_matches_launch_without_writing_credentials(lab):
    _, core, root = lab
    models = core.models
    worker = dict(id="editor", version="v1", api_key="private", base_url="https://example.org", model="editor")
    config = dict(revision="rev", default_id="default", roles={"worker": {"profile": "editor"}}, profiles=[worker])
    folder = models.directory(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "connections.json").write_text(json.dumps(config), encoding="utf-8")
    manifest = {"recipe_environment": {"worker.model": "MODEL_NAME"}, "required_environment": ["WORKER_API_KEY"]}
    path, values = models.preview_artifact_environment(root, manifest)
    assert path is None and not list(folder.rglob("*.env"))
    preview, keys = core._artifact_environment(path, manifest, overrides=values)
    actual, _ = core._artifact_environment(models.artifact_environment(root, {}, manifest), manifest)
    assert keys == ["MODEL_NAME", "WORKER_API_KEY"]
    assert all(preview[key] == actual[key] for key in keys)
    assert preview["MODEL_NAME"] == "editor"
