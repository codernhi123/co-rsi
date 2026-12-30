# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for the corsi-release Stage 2 (L6) real-smoke helper."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "real_smoke_helper.py"


def _load_helper():
    spec = importlib.util.spec_from_file_location("real_smoke_helper", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load helper module from {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


HELPER = _load_helper()


def _make_report(
    *,
    root_id: str = "snap-0",
    selected: str = "snap-1",
    baseline: float = 0.5,
    final: float = 1.0,
    version_count: int = 2,
    reason: str = "completed",
    primary_metric: str = "score",
    extra_metrics_root: dict | None = None,
    extra_metrics_final: dict | None = None,
    evaluations: list[dict] | None = None,
    usage: dict | None = None,
) -> dict:
    if evaluations is None:
        root_metrics = {primary_metric: baseline}
        if extra_metrics_root:
            root_metrics.update(extra_metrics_root)
        final_metrics = {primary_metric: final}
        if extra_metrics_final:
            final_metrics.update(extra_metrics_final)
        evaluations = [
            {"snapshot_id": root_id, "split": "train", "metrics": root_metrics},
            {"snapshot_id": selected, "split": "val", "metrics": final_metrics},
        ]
    return {
        "status": "complete",
        "reason": reason,
        "root_id": root_id,
        "selected_version": selected,
        "versions": [{"snapshot_id": f"snap-{idx}"} for idx in range(version_count)],
        "attempts": [{"attempt_id": f"att-{idx}"} for idx in range(max(0, version_count - 1))],
        "benchmark": {"primary_metric": primary_metric},
        "evaluations": evaluations,
        "usage": usage or {"total_tokens": 120},
    }


class TestRealSmokeHelper(unittest.TestCase):
    """Verify probe, scenario expansion, recipe patching, evaluation, scanning, and parallelism."""

    def test_probe_redacts_secrets_and_reports_categories(self) -> None:
        secret_key = "sk-super-secret-value-1234567890"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            examples = dist / "examples"
            examples.mkdir(parents=True)
            wheel = dist / "corsi-0.1.0-py3-none-any.whl"
            wheel.write_bytes(b"wheel")
            env_file = root / "model.env"
            env_file.write_text(
                f"OPENAI_API_KEY={secret_key}\n"
                "OPENAI_BASE_URL=https://llm.example.test/v1\n"
                "MODEL_NAME=demo-model\n",
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {}, clear=True):
                payload = HELPER.probe_environment(dist_dir=dist, env_file=env_file)

            raw_json = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(secret_key, raw_json)
            self.assertTrue(payload["credentials"]["has_api_key"])
            self.assertEqual(payload["credentials"]["model"], "demo-model")
            self.assertNotIn("recommended_core", payload)
            by_id = {item["scenario_id"]: item for item in payload["scenarios"]}
            self.assertTrue(by_id["agent-hello"]["available"])
            self.assertTrue(by_id["workspace-coev"]["available"])
            self.assertNotIn("tier", by_id["agent-aime"])
            self.assertEqual(by_id["agent-aime"]["category"], "agent")
            self.assertEqual(by_id["agent-jiuwenswarm"]["category"], "runtime")
            self.assertEqual(by_id["agent-liteagent-oci"]["category"], "runtime")
            self.assertTrue(payload["catalog_summary"]["available"])
            self.assertGreater(payload["catalog_summary"]["total_fetch"], 0)
            categories = {item["category"]: item for item in payload["categories"]}
            self.assertEqual(set(categories), set(HELPER.CATEGORY_NAMES))
            self.assertEqual(categories["agent"]["default_representative"], "agent-init-gepa")
            self.assertEqual(categories["agent"]["available_representative"], "agent-init-gepa")
            self.assertEqual(categories["game"]["default_representative"], "game-tank-baseline")
            self.assertEqual(categories["runtime"]["default_representative"], "agent-liteagent-oci")

    def test_discover_examples_dir_ignores_empty_dist_examples(self) -> None:
        repo_examples = str((Path(HELPER.__file__).resolve().parents[4] / "examples").resolve())
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            examples = dist / "examples"
            examples.mkdir(parents=True)
            with mock.patch.dict("os.environ", {}, clear=True):
                empty_probe = HELPER.probe_environment(dist_dir=dist)
                self.assertEqual(empty_probe["artifacts"]["examples_dir"], repo_examples)
                (examples / "hello_world").mkdir()
                populated_probe = HELPER.probe_environment(dist_dir=dist)
                self.assertEqual(populated_probe["artifacts"]["examples_dir"], str(examples.resolve()))

    def test_expand_scenarios_and_unknown_rejection(self) -> None:
        self.assertEqual(
            HELPER.expand_scenarios("agent-hello, workspace-coev, agent-hello"),
            ["agent-hello", "workspace-coev"],
        )
        self.assertEqual(len(HELPER.expand_scenarios("all")), len(HELPER.SCENARIO_SPECS))
        by_cat = HELPER.expand_scenarios("by-category")
        self.assertEqual(len(by_cat), len(HELPER.SCENARIO_CATEGORIES))
        self.assertEqual(
            by_cat,
            [
                "agent-init-gepa",
                "workspace-quickstart",
                "workspace-coev",
                "game-tank-baseline",
                "agent-liteagent-oci",
            ],
        )
        self.assertEqual(HELPER.expand_scenarios("category:game"), ["game-tank-baseline", "game-group-evolve"])
        self.assertEqual(HELPER.expand_scenarios("category:runtime"), ["agent-liteagent-oci", "agent-jiuwenswarm"])
        merged = HELPER.expand_scenarios("by-category,agent-skillopt,agent-init-gepa")
        self.assertEqual(len(merged), len(by_cat) + 1)
        self.assertIn("agent-skillopt", merged)
        for spec in HELPER.SCENARIO_SPECS:
            self.assertIn(spec.category, HELPER.CATEGORY_NAMES)
        removed_aliases = (
            "core",
            "extended",
            "platform",
            "category:platform",
            "category:unknown",
            "does-not-exist",
            "   ,  ",
        )
        for removed_alias in removed_aliases:
            with self.assertRaises(ValueError):
                HELPER.expand_scenarios(removed_alias)

    def test_resolve_scenarios_for_host_adapts_by_category_and_keeps_explicit(self) -> None:
        macos_docker_avail = {
            spec.scenario_id: HELPER.host_capability_availability(
                spec,
                node_ok=False,
                is_linux_x86_64=False,
                oci_cli="docker",
                has_landlock=False,
            )
            for spec in HELPER.SCENARIO_SPECS
        }
        selected, skip_reasons = HELPER.resolve_scenarios_for_host("by-category", macos_docker_avail)
        self.assertEqual(
            selected,
            ["agent-init-gepa", "workspace-quickstart", "workspace-coev", "agent-liteagent-oci"],
        )
        self.assertIn("host unavailable", skip_reasons["game-tank-baseline"])
        self.assertIn("host unavailable", skip_reasons["game-group-evolve"])

        linux_no_docker_avail = {
            spec.scenario_id: HELPER.host_capability_availability(
                spec,
                node_ok=True,
                is_linux_x86_64=True,
                oci_cli=None,
                has_landlock=False,
            )
            for spec in HELPER.SCENARIO_SPECS
        }
        selected_linux, skip_linux = HELPER.resolve_scenarios_for_host("by-category", linux_no_docker_avail)
        self.assertEqual(
            selected_linux,
            ["agent-init-gepa", "workspace-quickstart", "workspace-coev", "game-tank-baseline", "agent-jiuwenswarm"],
        )
        self.assertEqual(skip_linux, {})

        explicit_selected, explicit_skips = HELPER.resolve_scenarios_for_host(
            "by-category,agent-jiuwenswarm", macos_docker_avail
        )
        self.assertIn("agent-jiuwenswarm", explicit_selected)
        self.assertNotIn("agent-jiuwenswarm", explicit_skips)

    def test_patch_workspace_recipe_injects_model_without_key_leak(self) -> None:
        secret_key = "sk-workspace-secret-999999"
        creds = HELPER.ModelCredentials(
            api_key=secret_key,
            api_base="https://llm.example.test/v1",
            model="chat-model",
            worker_model="worker-model",
            source="test",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_recipe = root / "quickstart.yaml"
            ws_recipe.write_text(
                yaml.safe_dump(
                    {
                        "name": "ws",
                        "target": {"kind": "workspace"},
                        "worker": {
                            "client": {
                                "module": "corsi.substrate.metering.model_client",
                                "name": "AgentCoreClient",
                                "config": {"model": "configured-model", "api_base": "https://api.example.invalid/v1"},
                            }
                        },
                        "loop": {"max_attempts": 3},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_workspace_recipe(ws_recipe, creds, max_attempts=2, token_limit=50000, cost_limit=1.5)
            text = ws_recipe.read_text(encoding="utf-8")
            self.assertNotIn(secret_key, text)
            doc = yaml.safe_load(text)
            cfg = doc["worker"]["client"]["config"]
            self.assertEqual(cfg["model"], "worker-model")
            self.assertEqual(cfg["api_base"], "https://llm.example.test/v1")
            self.assertEqual(cfg["api_key_env"], "CORSI_MODEL_API_KEY")
            self.assertEqual(doc["worker"]["model_name"], "worker-model")
            self.assertEqual(doc["loop"]["max_attempts"], 2)
            self.assertEqual(doc["loop"]["budget"], {"token_limit": 50000, "cost_limit": 1.5})

            coev_recipe = root / "coev.yaml"
            coev_recipe.write_text(
                yaml.safe_dump(
                    {
                        "name": "coev",
                        "target": {"kind": "workspace"},
                        "orchestrator": {"use": "composite", "config": {"outer_rounds": 1}},
                        "loop": {"max_attempts": 2},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_workspace_recipe(coev_recipe, creds, outer_rounds=2)
            coev_doc = yaml.safe_load(coev_recipe.read_text(encoding="utf-8"))
            self.assertEqual(coev_doc["orchestrator"]["config"]["outer_rounds"], 2)
            self.assertEqual(coev_doc["loop"]["max_attempts"], 4)
            self.assertNotIn(secret_key, coev_recipe.read_text(encoding="utf-8"))

            custom_recipe = root / "custom.yaml"
            custom_recipe.write_text(
                yaml.safe_dump(
                    {
                        "name": "custom-sdk",
                        "target": {"kind": "workspace"},
                        "worker": {"client": {"config": {"model": "gpt-4o-mini"}}},
                        "loop": {"max_attempts": 5},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_workspace_recipe(custom_recipe, creds, max_attempts=2)
            custom_doc = yaml.safe_load(custom_recipe.read_text(encoding="utf-8"))
            self.assertEqual(custom_doc["worker"]["client"]["config"]["model"], "worker-model")
            self.assertEqual(custom_doc["loop"]["max_attempts"], 2)
            self.assertNotIn(secret_key, custom_recipe.read_text(encoding="utf-8"))

    def test_patch_agent_recipe_overrides_preset_and_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            searchqa = root / "searchqa.yaml"
            searchqa.write_text(
                yaml.safe_dump(
                    {
                        "name": "searchqa-gepa",
                        "target": {"kind": "agent", "backend": "liteagent"},
                        "orchestrator": {"preset": "gepa"},
                        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_agent_recipe(searchqa, preset="skillopt", max_attempts=2)
            doc = yaml.safe_load(searchqa.read_text(encoding="utf-8"))
            self.assertEqual(doc["orchestrator"], {"preset": "skillopt"})
            self.assertEqual(doc["loop"]["max_attempts"], 2)

            aime = root / "aime.yaml"
            aime.write_text(
                yaml.safe_dump(
                    {
                        "name": "aime-gepa",
                        "target": {"kind": "agent", "backend": "liteagent"},
                        "orchestrator": {"preset": "gepa"},
                        "evaluation": {"benchmark": {"use": "aime", "profile": "standard"}},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_agent_recipe(aime, preset="ahe", max_attempts=1, benchmark_profile="smoke")
            aime_doc = yaml.safe_load(aime.read_text(encoding="utf-8"))
            self.assertEqual(aime_doc["orchestrator"], {"preset": "ahe"})
            self.assertEqual(aime_doc["evaluation"]["benchmark"]["profile"], "smoke")
            self.assertEqual(aime_doc["loop"]["max_attempts"], 1)

            with self.assertRaises(ValueError):
                HELPER.patch_agent_recipe(searchqa, preset="unknown_preset")

    def test_patch_tank_baseline_resolves_installed_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed_corsi = root / "site-packages" / "corsi"
            context_dir = installed_corsi / "adapters" / "benchmark" / "games" / "tank" / "context"
            context_dir.mkdir(parents=True)
            baseline = root / "baseline.yaml"
            baseline.write_text(
                yaml.safe_dump(
                    {
                        "name": "tank-local-baseline",
                        "target": {"kind": "workspace", "context": "../../corsi/adapters/benchmark/games/tank/context"},
                    }
                ),
                encoding="utf-8",
            )
            HELPER.patch_tank_baseline_recipe(baseline, installed_corsi)
            doc = yaml.safe_load(baseline.read_text(encoding="utf-8"))
            self.assertEqual(Path(doc["target"]["context"]), context_dir.resolve())

    def test_clean_subprocess_env_strips_pythonpath(self) -> None:
        creds = HELPER.ModelCredentials(
            api_key="sk-test-123456",
            api_base="https://llm.example.test/v1",
            model="demo",
            worker_model="demo-worker",
            source="test",
        )
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp) / "xdg"
            env = HELPER.build_clean_env(
                creds,
                base_env={"PYTHONPATH": "/repo/should/be/removed", "PATH": "/usr/bin"},
                xdg_root=xdg,
            )
            self.assertNotIn("PYTHONPATH", env)
            self.assertEqual(env["PYTHONNOUSERSITE"], "1")
            self.assertEqual(env["OPENAI_API_KEY"], "sk-test-123456")
            self.assertEqual(env["CORSI_MODEL_API_KEY"], "sk-test-123456")
            self.assertEqual(env["WORKER_MODEL_NAME"], "demo-worker")
            self.assertEqual(env["XDG_CONFIG_HOME"], str(xdg / "config"))

    def test_evaluate_scenario_outcomes(self) -> None:
        ok, _ = HELPER.evaluate_scenario_outcome("agent-hello", _make_report(baseline=1.0, final=1.0, version_count=1))
        self.assertTrue(ok)
        ok, _ = HELPER.evaluate_scenario_outcome("agent-hello", _make_report(baseline=0.0, final=0.0, version_count=1))
        self.assertFalse(ok)

        ok, msg = HELPER.evaluate_scenario_outcome(
            "agent-init-gepa",
            _make_report(baseline=1.0, final=1.0, version_count=1, reason="perfect_minibatch"),
        )
        self.assertTrue(ok)
        self.assertIn("perfect_minibatch", msg)
        ok, _ = HELPER.evaluate_scenario_outcome(
            "agent-init-gepa",
            _make_report(evaluations=[], usage={"total_tokens": 0}),
        )
        self.assertFalse(ok)

        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-quickstart",
            _make_report(baseline=0.5, final=0.75, version_count=2),
        )
        self.assertTrue(ok)
        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-quickstart",
            _make_report(baseline=0.5, final=0.5, version_count=1),
        )
        self.assertFalse(ok)
        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-quickstart",
            _make_report(baseline=0.75, final=0.25, version_count=2),
        )
        self.assertFalse(ok)

        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-custom-sdk",
            _make_report(baseline=0.5, final=1.0, version_count=2),
        )
        self.assertTrue(ok)
        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-custom-sdk",
            _make_report(baseline=0.5, final=0.5, version_count=1),
        )
        self.assertFalse(ok)

        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-coev",
            _make_report(
                baseline=0.4,
                final=0.6,
                version_count=3,
                extra_metrics_root={"correctness": 1.0},
                extra_metrics_final={"correctness": 1.0},
            ),
        )
        self.assertTrue(ok)
        ok, _ = HELPER.evaluate_scenario_outcome(
            "workspace-coev",
            _make_report(
                baseline=0.4,
                final=0.6,
                version_count=3,
                extra_metrics_root={"correctness": 1.0},
                extra_metrics_final={"correctness": 0.5},
            ),
        )
        self.assertFalse(ok)

    def test_secret_leak_scanner_detects_plaintext_and_ignores_binary(self) -> None:
        secret = "sk-leak-check-abcdef1234"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_txt = root / "clean.log"
            clean_txt.write_text("all clear, nothing sensitive here\n", encoding="utf-8")
            binary = root / "blob.bin"
            binary.write_bytes(b"\xff\xfe\x00\x01" + secret.encode("utf-8"))
            self.assertEqual(HELPER.scan_plaintext_secrets([root], [secret]), [])

            leaked = root / "nested" / "out.json"
            leaked.parent.mkdir(parents=True)
            leaked.write_text(json.dumps({"err": f"header={secret}"}), encoding="utf-8")
            self.assertEqual(HELPER.scan_plaintext_secrets([root], [secret]), [str(leaked)])

    def test_parallel_run_and_receipt_marks_unselected_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "out"
            creds = HELPER.ModelCredentials(
                api_key="sk-parallel-secret-123456",
                api_base="https://llm.example.test/v1",
                model="demo",
                worker_model="demo",
                source="test",
            )
            opts = HELPER.RunOptions(
                venv_python=Path(sys.executable),
                venv_corsi=Path("/nonexistent/corsi"),
                examples_dir=None,
                scratch_root=root / "ws",
                output_dir=output_dir,
                credentials=creds,
                preset=None,
                max_attempts=None,
                timeout_s=30,
                token_limit=None,
                cost_limit=None,
                dataset_cache=None,
                sentinel_secret=None,
            )
            lock = threading.Lock()
            active = 0
            max_active = 0

            def fake_exec(spec, _opts):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.08)
                with lock:
                    active -= 1
                if spec.scenario_id == "agent-skillopt":
                    return HELPER.ScenarioResult(
                        scenario_id=spec.scenario_id,
                        category=spec.category,
                        status="FAIL",
                        reason="simulated failure",
                        duration_s=0.08,
                    )
                return HELPER.ScenarioResult(
                    scenario_id=spec.scenario_id,
                    category=spec.category,
                    status="PASS",
                    reason="simulated pass",
                    duration_s=0.08,
                    baseline_score=0.5,
                    final_score=1.0,
                    version_count=2,
                )

            with (
                mock.patch.object(HELPER, "_execute_builtin_scenario", side_effect=fake_exec),
                mock.patch.object(
                    HELPER,
                    "_check_lab_nonempty",
                    return_value={"status": "PASS", "count": 2, "reason": "discovered 2 run(s)"},
                ),
            ):
                summary = HELPER.execute_smoke_batch(
                    opts,
                    ["agent-hello", "agent-skillopt", "workspace-coev"],
                    custom_recipes=[],
                    workers=3,
                    skip_reasons={"game-tank-baseline": "host unavailable (missing: node >= 22.13)"},
                )

            self.assertGreaterEqual(max_active, 2)
            self.assertEqual(summary["overall"], "FAIL")
            by_id = {item["scenario_id"]: item for item in summary["results"]}
            self.assertEqual(by_id["agent-hello"]["status"], "PASS")
            self.assertEqual(by_id["agent-skillopt"]["status"], "FAIL")
            self.assertEqual(by_id["workspace-coev"]["status"], "PASS")
            self.assertEqual(by_id["agent-init-gepa"]["status"], "SKIPPED")
            self.assertEqual(by_id["agent-aime"]["status"], "SKIPPED")
            self.assertEqual(by_id["game-tank-baseline"]["reason"], "host unavailable (missing: node >= 22.13)")
            self.assertTrue((output_dir / "summary.json").is_file())
            receipt_text = (output_dir / "receipt.md").read_text(encoding="utf-8")
            self.assertIn("| Category |", receipt_text)
            self.assertNotIn("| Tier |", receipt_text)
            self.assertIn("host unavailable (missing: node >= 22.13)", receipt_text)
            self.assertIn("SKIPPED", receipt_text)
            self.assertIn("agent-skillopt", receipt_text)
            self.assertNotIn("sk-parallel-secret-123456", receipt_text)

    def test_write_qa_local_fixture_places_splits_at_config_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace_dir = Path(tmp)
            recipe_path = HELPER.write_qa_local_fixture(workspace_dir, preset="gepa", max_attempts=1)
            doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
            cfg = doc["evaluation"]["benchmark"]["config"]
            self.assertEqual(cfg["source"], "local")
            self.assertEqual(cfg["seed"], 0)
            self.assertNotIn("options", cfg)
            self.assertEqual(
                cfg["splits"],
                {
                    "train": "data/train.jsonl",
                    "val": "data/val.jsonl",
                    "test": "data/test.jsonl",
                },
            )
            self.assertTrue((workspace_dir / "data/train.jsonl").is_file())
            self.assertTrue((workspace_dir / "data/val.jsonl").is_file())
            self.assertTrue((workspace_dir / "data/test.jsonl").is_file())

    def test_liteagent_oci_fails_cleanly_when_image_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            examples_dir = root / "examples"
            examples_dir.mkdir()
            output_dir = root / "out"
            creds = HELPER.ModelCredentials(
                api_key="sk-oci-test-123456",
                api_base="https://llm.example.test/v1",
                model="demo",
                worker_model="demo",
                source="test",
            )
            opts = HELPER.RunOptions(
                venv_python=Path(sys.executable),
                venv_corsi=Path("/nonexistent/corsi"),
                examples_dir=examples_dir,
                scratch_root=root / "ws",
                output_dir=output_dir,
                credentials=creds,
                preset=None,
                max_attempts=None,
                timeout_s=30,
                token_limit=None,
                cost_limit=None,
                dataset_cache=None,
                sentinel_secret=None,
            )

            def fake_run(cmd, **_kwargs):
                if cmd[:3] == ["docker", "image", "inspect"]:
                    return mock.Mock(returncode=1, stdout="", stderr="No such image")
                if len(cmd) >= 3 and cmd[1:3] == ["example", "fetch"]:
                    dest = Path(cmd[cmd.index("--dest") + 1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "recipe.yaml").write_text(
                        yaml.safe_dump({"name": "hello", "target": {"kind": "agent", "backend": "liteagent"}}),
                        encoding="utf-8",
                    )
                    return mock.Mock(returncode=0, stdout="", stderr="")
                raise AssertionError(f"unexpected command: {cmd}")

            with (
                mock.patch.object(
                    HELPER.shutil,
                    "which",
                    side_effect=lambda name: "/usr/bin/docker" if name == "docker" else None,
                ),
                mock.patch.object(HELPER.subprocess, "run", side_effect=fake_run),
            ):
                summary = HELPER.execute_smoke_batch(
                    opts,
                    ["agent-liteagent-oci"],
                    custom_recipes=[],
                    workers=1,
                    skip_lab_check=True,
                )

            by_id = {item["scenario_id"]: item for item in summary["results"]}
            oci = by_id["agent-liteagent-oci"]
            self.assertEqual(oci["status"], "FAIL")
            self.assertIn("docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .", oci["reason"])

    def test_resolve_candidate_python_preserves_venv_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            venv_bin = root / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            py_link = venv_bin / "python"
            py_link.symlink_to(sys.executable)
            corsi_bin = venv_bin / "corsi"
            corsi_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            captured: dict[str, Path] = {}

            def fake_batch(opts, *_args, **_kwargs):
                captured["python"] = opts.venv_python
                captured["corsi"] = opts.venv_corsi
                return {"overall": "PASS", "results": []}

            creds = HELPER.ModelCredentials(
                api_key="sk-test-123456",
                api_base="https://llm.example.test/v1",
                model="demo",
                worker_model="demo",
                source="test",
            )
            with (
                mock.patch.object(HELPER, "load_credentials", return_value=creds),
                mock.patch.object(HELPER, "execute_smoke_batch", side_effect=fake_batch),
            ):
                rc = HELPER.main(
                    [
                        "run",
                        "--python",
                        str(py_link),
                        "--scenarios",
                        "agent-hello",
                        "--output-dir",
                        str(root / "out"),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["python"], py_link)
            self.assertEqual(captured["corsi"], corsi_bin)

    def test_agent_jiuwenswarm_runs_baseline_evaluate(self) -> None:
        spec = HELPER.SPEC_BY_ID["agent-jiuwenswarm"]
        self.assertEqual(spec.default_rounds, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            examples_dir = root / "examples"
            examples_dir.mkdir()
            opts = HELPER.RunOptions(
                venv_python=Path(sys.executable),
                venv_corsi=Path("/fake/corsi"),
                examples_dir=examples_dir,
                scratch_root=root / "ws",
                output_dir=root / "out",
                credentials=HELPER.ModelCredentials(
                    api_key="sk-test-123456",
                    api_base="https://llm.example.test/v1",
                    model="demo",
                    worker_model="demo",
                    source="test",
                ),
                preset=None,
                max_attempts=None,
                timeout_s=30,
                token_limit=None,
                cost_limit=None,
                dataset_cache=None,
                sentinel_secret=None,
            )
            commands: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                commands.append(list(cmd))
                if len(cmd) >= 3 and cmd[1:3] == ["example", "fetch"]:
                    dest = Path(cmd[cmd.index("--dest") + 1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "recipe.yaml").write_text(
                        yaml.safe_dump(
                            {
                                "name": "hello",
                                "target": {"kind": "agent", "backend": "liteagent"},
                                "orchestrator": {"use": "evaluation"},
                            }
                        ),
                        encoding="utf-8",
                    )
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.object(HELPER.subprocess, "run", side_effect=fake_run),
                mock.patch.object(
                    HELPER,
                    "_read_report_and_checkpoint",
                    return_value=({"metrics": {"correctness": 1.0}, "versions": [{"id": "v0"}]}, True),
                ),
            ):
                HELPER.execute_smoke_batch(
                    opts,
                    ["agent-jiuwenswarm"],
                    custom_recipes=[],
                    workers=1,
                    skip_lab_check=True,
                )

            cli_verbs = [cmd[1] for cmd in commands if cmd[0] == "/fake/corsi"]
            self.assertIn("evaluate", cli_verbs)
            self.assertNotIn("run", cli_verbs)


if __name__ == "__main__":
    unittest.main()
