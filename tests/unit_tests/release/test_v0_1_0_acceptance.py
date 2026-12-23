# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline release acceptance checks covering the five v0.1.0 suites and E01-E07 paths."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import threading
import tomllib
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

import corsi
from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.application.catalog.catalog import get_example, list_examples
from corsi.application.catalog.fetch import fetch_example
from corsi.application.doctor import diagnose
from corsi.application.init import init_project
from corsi.application.plan import build_plan
from corsi.application.recipe.loader import load_config
from corsi.application.recipe.resolver import harness_defaults
from corsi.cli import main as cli_entry
from corsi.harness.registry import HARNESSES
from corsi.kernel.state import run as run_state
from corsi.lab.server import make_server
from corsi.lab.tools import rsi_lab_api
from corsi.substrate.container import (
    TARGETS,
    collect_build_args,
    image_ref,
    input_digest,
    resolve_target,
)
from corsi.substrate.container.builder import classify_build_failure
from corsi.substrate.telemetry.log_redaction import redact, redact_text
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Suite 1: Version single source & catalog classification
# ---------------------------------------------------------------------------


def test_suite1_single_version_source_and_catalog_tiers() -> None:
    pyproject = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dynamic"] == ["version"]
    assert pyproject["tool"]["hatch"]["version"]["path"] == "corsi/__init__.py"
    assert isinstance(corsi.__version__, str) and corsi.__version__.startswith("0.1.0")

    assert list_examples(distribution="builtin") == []
    fetched = {entry["name"] for entry in list_examples(distribution="fetch")}
    assert len(fetched) == 24
    assert {"hello_world", "searchqa", "aime", "workspace_quickstart"} <= fetched

    ws = get_example("workspace_quickstart")
    assert ws["maturity"] == "GA"
    assert ws["distribution"] == "fetch"
    assert ws["dependencies"] == "core"


# ---------------------------------------------------------------------------
# Suite 2: Functional contracts (6 GA presets, validation, QA benchmarks, CLI)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset", ["gepa", "ace", "ahe", "opro", "rrsi", "skillopt"])
def test_suite2_all_six_ga_presets_plan_with_provenance(tmp_path: Path, preset: str) -> None:
    recipe = tmp_path / f"{preset}.yaml"
    recipe.write_text(
        yaml.safe_dump(
            {
                "name": f"accept-{preset}",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": preset},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    payload = build_plan(recipe)
    assert payload["algorithm"] == {"preset": preset, "strategy": preset, "maturity": "GA"}
    assert payload["provenance"]["orchestrator.preset"] == "user"
    assert payload["provenance"]["evaluation.benchmark.profile"] == "user"


def test_suite2_invalid_skillopt_prompt_only_rejected_pre_run(tmp_path: Path) -> None:
    recipe = tmp_path / "invalid-skillopt.yaml"
    recipe.write_text(
        yaml.safe_dump(
            {
                "name": "bad-skillopt",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "skillopt"},
                "scope": {"editable": ["prompt"]},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises((ValueError, Exception)):
        build_plan(recipe)


def test_suite2_unified_qa_and_local_command_benchmarks_registered() -> None:
    for name in ("hello_world", "searchqa", "aime", "hotpotqa", "nq", "triviaqa", "musique", "local_command"):
        assert name in BENCHMARKS, f"Missing registered benchmark: {name}"


@pytest.mark.parametrize(
    "command",
    [
        "doctor",
        "init",
        "plan",
        "prepare",
        "evaluate",
        "run",
        "report",
        "example",
        "harness",
        "image",
        "checkpoint",
        "hotfix",
        "meta-agent",
    ],
)
def test_suite2_all_public_cli_commands_exit_zero_on_help(command: str) -> None:
    assert cli_entry([command, "--help"]) == 0


def test_suite2_harness_default_images_match_container_registry_and_broker() -> None:
    broker_cfg = yaml.safe_load((PROJECT / "corsi/substrate/sandbox/broker.yaml").read_text(encoding="utf-8"))
    broker_images = set(broker_cfg["images"])
    for backend in HARNESSES:
        _, runtime_defaults = harness_defaults(backend, raw_target={}, evaluation_only=False, minimal_mode=True)
        image = runtime_defaults.get("container_image")
        if image is None:
            continue
        assert image in TARGETS, f"Backend {backend} default image {image!r} missing from container.registry.TARGETS"
        assert image in broker_images, f"Backend {backend} default image {image!r} missing from broker.yaml"


# ---------------------------------------------------------------------------
# Suite 3: Self-bootstrapping containers, mirrors, staged recovery
# ---------------------------------------------------------------------------


def test_suite3_container_digest_mirror_and_staged_diagnostics() -> None:
    digest = input_digest(PROJECT)
    ref = image_ref("framework", digest=digest, platform="linux/amd64")
    assert ref == f"corsi-runtime/framework:{digest[:32]}-linux-amd64"
    assert resolve_target("framework") == "framework"

    build_args = collect_build_args(
        {
            "CORSI_APT_MIRROR": "mirrors.tuna.tsinghua.edu.cn",
            "UV_INDEX_URL": "https://pypi.tuna.tsinghua.edu.cn/simple",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
        }
    )
    assert build_args["APT_MIRROR"] == "mirrors.tuna.tsinghua.edu.cn"
    assert build_args["UV_INDEX_URL"] == "https://pypi.tuna.tsinghua.edu.cn/simple"
    assert build_args["HTTPS_PROXY"] == "http://127.0.0.1:7890"

    stage, recovery = classify_build_failure("uv sync failed to fetch from PyPI", target="framework", platform="linux/amd64")
    assert stage == "uv_sync"
    assert "corsi image build framework --platform linux/amd64" in recovery


def test_suite3_dockerfiles_and_compose_have_no_legacy_paths() -> None:
    forbidden_markers = (
        "COPY src ",
        "COPY library ",
        "COPY apps ",
        "COPY adapters ",
        "COPY config ",
        "COPY tools ",
        "COPY examples/__init__.py",
        "source: ./config",
        "./config/broker.yaml",
        "../../src:",
        "../../library:",
        "../../adapters:",
        "../../config:",
    )
    candidates = [
        PROJECT / "compose.yaml",
        *sorted((PROJECT / "examples").glob("*/docker/Dockerfile")),
        *sorted((PROJECT / "examples").glob("*/docker/compose.yaml")),
        *sorted((PROJECT / "plugins").glob("*/docker/*Dockerfile")),
        *sorted((PROJECT / "corsi/substrate/container").rglob("Dockerfile")),
    ]
    assert candidates
    for path in candidates:
        content = path.read_text(encoding="utf-8")
        for marker in forbidden_markers:
            assert marker not in content, f"{path.relative_to(PROJECT)} still references removed layout marker {marker!r}"


# ---------------------------------------------------------------------------
# Suite 4: E01 - E07 Golden Paths
# ---------------------------------------------------------------------------


def test_suite4_e01_hello_world_bootstrap_plan_and_doctor(tmp_path: Path) -> None:
    ws = tmp_path / "e01-init"
    init_meta = init_project(directory=ws)
    assert set(init_meta["files"]) == {".env.example", "README.md", "recipe.yaml"}
    assert (ws / ".env.example").is_file()

    hw_plan = build_plan(PROJECT / "examples/hello_world/recipe.yaml")
    assert hw_plan["target"]["backend"] == "liteagent"
    assert hw_plan["evaluation"]["benchmark"] == "hello_world"

    doctor_out = diagnose(config=str(ws / "recipe.yaml"))
    assert "checks" in doctor_out


def test_suite4_e02_searchqa_liteagent_gepa_offline_smoke(tmp_path: Path) -> None:
    ws = tmp_path / "e02-searchqa"
    init_meta = init_project(directory=ws)
    assert "recipe.yaml" in init_meta["files"]

    plan = build_plan(ws / "recipe.yaml")
    assert plan["algorithm"] == {"preset": "gepa", "strategy": "gepa", "maturity": "GA"}
    assert plan["target"]["backend"] == "liteagent"
    assert plan["evaluation"]["profile"] == "smoke"


def test_suite4_e03_searchqa_jiuwenswarm_plan_and_harness_listing(tmp_path: Path) -> None:
    ws = tmp_path / "e03-swarm"
    init_project(directory=ws, backend="jiuwenswarm")
    plan = build_plan(ws / "recipe.yaml")
    assert plan["target"]["backend"] == "jiuwenswarm"

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_entry(["harness", "list", "--format", "json"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    by_name = {item["name"]: item for item in payload["harnesses"]}
    assert by_name["jiuwenswarm"]["maturity"] == "GA"
    assert by_name["liteagent"]["maturity"] == "GA"


def test_suite4_e04_aime_evaluate_and_from_run_cli_contract(tmp_path: Path) -> None:
    plan = build_plan(PROJECT / "examples/aime/recipe.yaml")
    assert plan["evaluation"]["benchmark"] == "aime"
    assert plan["target"]["backend"] == "liteagent"

    ws = tmp_path / "e04-init"
    init_project(directory=ws)

    eval_module = __import__("corsi.cli.main", fromlist=["_parser"])
    parser = eval_module._parser()
    parsed = parser.parse_args(
        ["evaluate", "--config", str(ws / "recipe.yaml"), "--from-run", str(tmp_path / "prev"), "--output", str(tmp_path / "out")]
    )
    assert parsed.command == "evaluate"
    assert parsed.from_run == (tmp_path / "prev")


def _grade_workspace_quickstart(solution_source: str) -> float:
    prep = subprocess.run(
        [sys.executable, str(PROJECT / "examples/workspace_quickstart/src/benchmark.py"), "prepare"],
        check=True,
        capture_output=True,
        text=True,
    )
    tasks = json.loads(prep.stdout)["tasks"]
    scores: list[float] = []
    for task in tasks:
        cand = subprocess.run(
            [sys.executable, "-c", solution_source],
            input=json.dumps({"public_input": task["public_input"]}),
            check=True,
            capture_output=True,
            text=True,
        )
        graded = subprocess.run(
            [sys.executable, str(PROJECT / "examples/workspace_quickstart/src/benchmark.py"), "grade"],
            input=json.dumps(
                {
                    "reference": task["reference"],
                    "result": {"status": "completed", "output": cand.stdout},
                }
            ),
            check=True,
            capture_output=True,
            text=True,
        )
        scores.append(float(json.loads(graded.stdout)["scores"]["score"]))
    return sum(scores) / len(scores)


def test_suite4_e05_workspace_quickstart_archive_fetch_plan_and_score_gain(tmp_path: Path) -> None:
    archive_dir = tmp_path / "archives"
    subprocess.run(
        [
            sys.executable,
            str(PROJECT / "scripts/build_example_archives.py"),
            "--output-dir",
            str(archive_dir),
        ],
        cwd=PROJECT,
        check=True,
    )
    sums_text = (archive_dir / "SHA256SUMS.txt").read_text(encoding="utf-8")
    expected_archive = f"corsi-example-workspace_quickstart-{corsi.__version__}.tar.gz"
    assert expected_archive in sums_text

    ws_dest = tmp_path / "ws-demo"
    fetched = fetch_example("workspace_quickstart", dest=ws_dest, source=str(archive_dir))
    assert fetched["required_files_verified"] is True
    assert fetched["sha256"] == hashlib.sha256((archive_dir / expected_archive).read_bytes()).hexdigest()

    # Overwrite protection rejects non-empty directory unless --force is passed.
    with pytest.raises(FileExistsError):
        fetch_example("workspace_quickstart", dest=ws_dest, source=str(archive_dir))

    plan = build_plan(ws_dest / "recipe.yaml")
    assert plan["kind"] == "workspace"
    loaded = load_config(ws_dest / "recipe.yaml")
    assert loaded.config["scope"]["editable"] == ["solution.py"]

    seed_score = _grade_workspace_quickstart((ws_dest / "seed/solution.py").read_text(encoding="utf-8"))
    improved_code = """
import json, sys

def normalize_records(records):
    winners = {}
    tag_sets = {}
    for raw in records:
        if raw.get("active") is False:
            continue
        rid = str(raw.get("id", "")).strip().lower()
        name = " ".join(str(raw.get("name", "")).split())
        if not rid or not name:
            continue
        priority = int(raw.get("priority", 0))
        updated_at = str(raw.get("updated_at", "")).strip()
        tags = {str(t).strip().lower() for t in (raw.get("tags") or []) if str(t).strip()}
        tag_sets.setdefault(rid, set()).update(tags)
        rank = (priority, updated_at)
        entry = {"id": rid, "name": name, "priority": priority, "updated_at": updated_at}
        if rid not in winners or rank > winners[rid][0]:
            winners[rid] = (rank, entry)
    merged = [{**entry, "tags": sorted(tag_sets[rid])} for rid, (_, entry) in winners.items()]
    merged.sort(key=lambda item: (-item["priority"], item["id"]))
    return {"records": merged, "count": len(merged), "total_priority": sum(item["priority"] for item in merged)}

payload = json.load(sys.stdin)
public_input = payload.get("public_input") if isinstance(payload.get("public_input"), dict) else payload
sys.stdout.write(json.dumps(normalize_records(list(public_input.get("records") or []))))
"""
    improved_score = _grade_workspace_quickstart(improved_code)
    assert seed_score < 1.0
    assert improved_score == 1.0


def test_suite4_e06_resume_format_marker_pins_version_and_identity(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    run_state.publish(run_dir)
    marker = json.loads((run_dir / run_state.FORMAT_FILE).read_text(encoding="utf-8"))
    assert marker["schema_version"] == 1
    assert marker["record_format"] == run_state.RECORD_FORMAT
    assert marker["framework_version"] == corsi.__version__
    identity = {
        "run_id": "run-e06-test",
        "config": {"orchestrator": {"use": "population"}},
        "implementations": {"select": {"module": "x", "name": "Y"}},
    }
    run_state.validate(run_dir, identity)


def test_suite4_e07_corsi_lab_no_agent_empty_workspace(tmp_path: Path) -> None:
    empty_ws = tmp_path / "e07-empty-lab"
    empty_ws.mkdir()
    server = make_server(empty_ws, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/meta", timeout=10) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert meta["runtime"] == "standalone"
            assert meta["capabilities"]["assistant"] is False
        with urllib.request.urlopen(base + "/api/bootstrap", timeout=10) as resp:
            boot = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert boot["experiments"] == []
            assert boot["operators"]
    finally:
        server.shutdown()
        server.server_close()
        rsi_lab_api.load_ownership().release_all()


# ---------------------------------------------------------------------------
# Suite 5: Security - Zero Plaintext API Key Leak
# ---------------------------------------------------------------------------


def test_suite5_zero_plaintext_api_key_leak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-corsi-acceptance-secret-99887766"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("CORSI_MODEL_API_KEY", secret)

    ws = tmp_path / "sec-ws"
    init_project(directory=ws)
    plan_json = json.dumps(build_plan(ws / "recipe.yaml"))
    doctor_json = json.dumps(diagnose(config=str(ws / "recipe.yaml")))

    assert secret not in plan_json
    assert secret not in doctor_json

    leaked_payload = {"Authorization": f"Bearer {secret}", "nested": {"api_key": secret}}
    redacted_payload = json.dumps(redact(leaked_payload, (secret,)))
    assert secret not in redacted_payload
    assert secret not in redact_text(f"error calling endpoint with {secret}", (secret,))


def test_examples_package_marker_prevents_site_packages_shadowing() -> None:
    """Keep examples/ a regular package so site-packages/examples/__init__.py (pysbd) cannot shadow it."""
    assert (PROJECT / "examples" / "__init__.py").is_file()
