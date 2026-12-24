# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen predefined-team contract and runner command selection."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from corsi.harness.jiuwenswarm import (
    SWEBENCH_PREDEFINED_TEAM_PROFILE,
    SWEBENCH_RESOURCE_PROFILE,
    benchmark_files,
    materialize_benchmark,
)
from corsi.harness.jiuwenswarm.runner import validate_candidate
from corsi.harness.jiuwenswarm.runtime.run_team import (
    _observe_max_turns,
    _public_failure,
    _require_max_turns,
    _usage_from_events,
    _verified_exit_code,
)
from corsi.harness.jiuwenswarm.team_policy import bind_team_runtime, load_team, validate_team

TEAM_SEED = Path(__file__).resolve().parents[4] / "corsi/harness/jiuwenswarm/swebench/team.yaml"


class TeamPolicyTests(unittest.TestCase):
    def test_frozen_roster_is_accepted(self):
        team = validate_team(TEAM_SEED.read_bytes())
        self.assertEqual(team["team_mode"], "predefined")
        self.assertEqual(team["leader"]["member_name"], "planner")
        self.assertEqual([item["member_name"] for item in team["predefined_members"]], ["editor", "reviewer"])

    def test_hybrid_or_spawnable_roster_is_rejected(self):
        team = yaml.safe_load(TEAM_SEED.read_text(encoding="utf-8"))
        for key, value, message in (
            ("team_mode", "hybrid", "team_mode=predefined"),
            ("dispatch_mode", "autonomous", "dispatch_mode=scheduled"),
            ("bootstrap_mode", "leader", "bootstrap_mode=framework"),
        ):
            broken = dict(team, **{key: value})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                validate_team(yaml.safe_dump(broken).encode())
        broken = dict(team, enable_swarmflow=True)
        with self.assertRaisesRegex(ValueError, "enable_swarmflow"):
            validate_team(yaml.safe_dump(broken).encode())
        broken = dict(team, predefined_members=team["predefined_members"][:1])
        with self.assertRaisesRegex(ValueError, "editor and reviewer"):
            validate_team(yaml.safe_dump(broken).encode())
        broken = dict(team, agents={"leader": team["agents"]["leader"], "teammate": {}})
        with self.assertRaisesRegex(ValueError, "leader, editor and reviewer"):
            validate_team(yaml.safe_dump(broken).encode())

    def test_materialize_copies_frozen_team_and_keeps_b1_without_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            team_root = materialize_benchmark(root / "team", profile=SWEBENCH_PREDEFINED_TEAM_PROFILE)
            single_root = materialize_benchmark(root / "single", profile=SWEBENCH_RESOURCE_PROFILE)
            self.assertTrue((team_root / "team.yaml").is_file())
            self.assertFalse((single_root / "team.yaml").exists())
            self.assertIn("team.yaml", benchmark_files(SWEBENCH_PREDEFINED_TEAM_PROFILE))
            self.assertNotIn("team.yaml", benchmark_files(SWEBENCH_RESOURCE_PROFILE))
            load_team(team_root)

    def test_bind_replaces_upstream_team_templates_and_denies_shell(self):
        team = validate_team(TEAM_SEED.read_bytes())
        config = {
            "modes": {"team": {"jiuwen_team": {"team_mode": "hybrid"}}},
            "permissions": {"defaults": {"*": "allow"}, "tools": {"todo_create": "allow", "bash": "allow"}},
        }
        bind_team_runtime(config, team, "Shared repair prompt.")
        self.assertEqual(list(config["modes"]["team"]), ["corsi_repair"])
        bound = config["modes"]["team"]["corsi_repair"]
        self.assertEqual(bound["team_mode"], "predefined")
        self.assertTrue(bound["leader"]["prompt"].startswith("Shared repair prompt."))
        self.assertIs(bound["agents"]["leader"]["enable_read_image_multimodal"], False)
        self.assertIs(bound["agents"]["editor"]["enable_read_image_multimodal"], False)
        self.assertIs(bound["agents"]["reviewer"]["enable_read_image_multimodal"], False)
        self.assertEqual(config["permissions"]["defaults"]["*"], "deny")
        self.assertEqual(config["permissions"]["tools"]["read_file"], "allow")
        self.assertEqual(config["permissions"]["tools"]["write_file"], "allow")
        self.assertEqual(config["permissions"]["tools"]["create_task"], "allow")
        self.assertEqual(config["permissions"]["tools"]["bash"], "deny")
        self.assertEqual(config["permissions"]["tools"]["spawn_teammate"], "deny")
        self.assertEqual(config["permissions"]["tools"]["build_team"], "deny")
        self.assertNotIn("todo_create", config["permissions"]["tools"])


class CandidateAndWorkspaceTests(unittest.TestCase):
    def test_validate_candidate_rejects_hybrid_team_yaml(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = materialize_benchmark(Path(temporary) / "candidate", profile=SWEBENCH_PREDEFINED_TEAM_PROFILE)
            files = {
                path.relative_to(root).as_posix(): SimpleNamespace(content=path.read_bytes())
                for path in root.rglob("*")
                if path.is_file()
            }
            validate_candidate(files, {"allowed_tools": ("read_file", "write_file", "list_files")})
            team = yaml.safe_load(files["team.yaml"].content)
            team["team_mode"] = "hybrid"
            files["team.yaml"] = SimpleNamespace(content=yaml.safe_dump(team).encode())
            with self.assertRaisesRegex(ValueError, "team_mode=predefined"):
                validate_candidate(files, {"allowed_tools": ("read_file", "write_file", "list_files")})

    def test_workspace_keeps_predefined_team_tools_unflattened(self):
        from corsi.adapters.target.harness import jiuwenswarm

        with tempfile.TemporaryDirectory() as temporary:
            root = materialize_benchmark(Path(temporary) / "candidate", profile=SWEBENCH_PREDEFINED_TEAM_PROFILE)
            before = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8"))
            self.assertEqual(before["tools"], ["read_file"])
            jiuwenswarm.validate_workspace_resources(root)
            jiuwenswarm._prepare_workspace_declaration(root)
            after = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8"))
            self.assertEqual(after["tools"], ["read_file"])
            single = materialize_benchmark(Path(temporary) / "single", profile=SWEBENCH_RESOURCE_PROFILE)
            jiuwenswarm._prepare_workspace_declaration(single)
            flattened = yaml.safe_load((single / "agent.yaml").read_text(encoding="utf-8"))
            self.assertEqual(flattened["tools"], list(jiuwenswarm.WORKSPACE_TOOLS))

    def test_team_workspace_writes_missing_agent_yaml_before_skill_bind(self):
        from corsi.adapters.target.harness import jiuwenswarm
        from corsi.harness.jiuwenswarm.runner import load_agent_resources

        with tempfile.TemporaryDirectory() as temporary:
            root = materialize_benchmark(Path(temporary) / "candidate", profile=SWEBENCH_PREDEFINED_TEAM_PROFILE)
            (root / "agent.yaml").unlink()
            self.assertFalse((root / "agent.yaml").exists())
            jiuwenswarm._prepare_workspace_declaration(root)
            self.assertTrue((root / "agent.yaml").is_file())
            _, skills = load_agent_resources(root, jiuwenswarm.WORKSPACE_TOOLS)
            bound = jiuwenswarm._bind_skill_instructions(root, skills)
            self.assertEqual(skills, ["repository_repair"])
            self.assertIsNotNone(bound)
            self.assertIn("repository_repair", (root / "prompts/system.md").read_text(encoding="utf-8"))


class AdapterCommandTests(unittest.TestCase):
    def test_predefined_team_starts_run_team_instead_of_run_json(self):
        import corsi.harness.jiuwenswarm.runner as module
        from corsi.harness.jiuwenswarm.runtime import ENTRY, TEAM_ENTRY

        captured = []

        class FakeRun:
            cleanup_error = None

            def __init__(self):
                self.process = SimpleNamespace(returncode=0)
                self.stdout, self.stderr = b"", b""

            @property
            def state(self):
                return {
                    "scope_assigned": True,
                    "scope_closed": True,
                    "process_exited": True,
                    "cleanup_error": None,
                }

            async def execute(self, command, payload, **options):
                request = json.loads(payload)
                config = yaml.safe_load(
                    (Path(options["env"]["JIUWENSWARM_CONFIG_DIR"]) / "config.yaml").read_text(encoding="utf-8")
                )
                captured.append((command, request, config))
                identity = {
                    "schema_version": "0.1",
                    "request_id": request["request_id"],
                    "session_id": "local-team",
                }
                rows = [
                    {
                        **identity,
                        "type": "event",
                        "sequence": 0,
                        "event_type": "chat.final",
                        "payload": {"content": "patched"},
                    },
                    {
                        **identity,
                        "type": "result",
                        "sequence": 1,
                        "status": "completed",
                        "exit_code": 0,
                        "usage": {
                            "input_tokens": 5,
                            "output_tokens": 2,
                            "total_tokens": 7,
                            "model_calls": 1,
                        },
                    },
                ]
                self.stdout = "\n".join(map(json.dumps, rows)).encode()
                return self.stdout, b""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "engine"
            (source / "jiuwenswarm/resources").mkdir(parents=True)
            template = {
                "rsi": {},
                "symphony": {"evolution": {"flow": {}}},
                "react": {"evolution": {}, "ttse": {}},
                "memory": {},
                "task_memory": {},
                "modes": {"agent": {"memory": {}}, "team": {"jiuwen_team": {"team_mode": "hybrid"}}},
                "auto_recap": {},
            }
            (source / "jiuwenswarm/resources/config.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
            candidate = materialize_benchmark(root / "candidate", profile=SWEBENCH_PREDEFINED_TEAM_PROFILE)
            working = root / "work"
            working.mkdir()
            adapter = module.JiuwenSwarmAdapter(
                {
                    "api_key": "fake-key",
                    "base_url": "http://127.0.0.1",
                    "model_name": "fake-model",
                    "max_tokens": 37,
                },
                source_dir=source,
                python_executable="team-python",
                max_turns=72,
                timeout=900,
                run_timeout=900,
                runs_root=root / "audit",
                allowed_tools={"read_file", "write_file", "list_files"},
            )
            with (
                patch.object(module, "verify_source", return_value=None),
                patch.object(module, "ProcessRun", FakeRun),
            ):
                output, _, _, error = adapter.run_task(candidate, "repair this", working)
            self.assertIsNone(error)
            self.assertEqual(output, "patched")
            command, request, config = captured[0]
            self.assertEqual(command, ["team-python", "-B", str(TEAM_ENTRY)])
            self.assertNotIn("--run-json", command)
            self.assertNotEqual(Path(command[2]).name, ENTRY.name)
            self.assertEqual(request["cwd"], str(working.resolve()))
            self.assertEqual(request["max_turns"], 72)
            self.assertEqual(config["modes"]["team"]["corsi_repair"]["team_mode"], "predefined")
            self.assertEqual(config["permissions"]["defaults"]["*"], "deny")
            self.assertEqual(config["permissions"]["tools"]["bash"], "deny")
            self.assertEqual(config["permissions"]["tools"]["spawn_teammate"], "deny")
            self.assertEqual(config["permissions"]["tools"]["read_file"], "allow")


class TeamOriginTests(unittest.TestCase):
    def test_post_run_origin_check_keeps_success_and_fails_closed(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            env = {
                "CORSI_JIUWEN_SOURCE": str(root / "swarm"),
                "CORSI_CORE_SOURCE": str(root / "core"),
            }
            accepted = {
                "jiuwenswarm": SimpleNamespace(__file__=str(root / "swarm/jiuwenswarm/__init__.py")),
                "openjiuwen.core": SimpleNamespace(__file__=str(root / "core/openjiuwen/core/__init__.py")),
            }
            rejected = {
                "jiuwenswarm": SimpleNamespace(__file__=str(root / "other/jiuwenswarm/__init__.py")),
                "openjiuwen.core": SimpleNamespace(__file__=str(root / "core/openjiuwen/core/__init__.py")),
            }
            with patch.dict(os.environ, env):
                with patch("corsi.harness.jiuwenswarm.runtime.run_agent.sys", SimpleNamespace(modules=accepted)):
                    self.assertEqual(_verified_exit_code(0), 0)
                    self.assertEqual(_verified_exit_code(124), 124)
                with patch("corsi.harness.jiuwenswarm.runtime.run_agent.sys", SimpleNamespace(modules=rejected)):
                    self.assertEqual(_verified_exit_code(0), 1)


class TeamBudgetAndFailureTests(unittest.TestCase):
    def test_max_turns_counts_usage_events_and_stops_after_the_budget(self):
        self.assertEqual(_require_max_turns({"max_turns": 2}), 2)
        with self.assertRaisesRegex(ValueError, "positive max_turns"):
            _require_max_turns({})
        calls = 0
        start = SimpleNamespace(event_type="chat.llm_call_start")
        billed = SimpleNamespace(event_type="chat.usage_metadata")
        calls = _observe_max_turns(start, calls, 2)
        calls = _observe_max_turns(billed, calls, 2)
        calls = _observe_max_turns(billed, calls, 2)
        self.assertEqual(calls, 2)
        with self.assertRaisesRegex(RuntimeError, "Run exceeded max_turns"):
            _observe_max_turns(billed, calls, 2)

    def test_public_failure_keeps_trusted_messages_and_hides_unknown_text(self):
        self.assertEqual(
            _public_failure(RuntimeError("Run exceeded max_turns.")),
            ("TURN_LIMIT_EXCEEDED", "Run exceeded max_turns."),
        )
        self.assertEqual(
            _public_failure(RuntimeError("This command cannot answer interactions; no approval was granted.")),
            (
                "INTERACTION_REJECTED",
                "This command cannot answer interactions; no approval was granted.",
            ),
        )
        leaked = RuntimeError("upstream failed: OPENAI_API_KEY=secret")
        self.assertEqual(_public_failure(leaked), ("RUNTIME_FAILED", "Runtime operation failed."))
        coded = RuntimeError("hidden")
        coded.code = "UPSTREAM_FAILED"
        self.assertEqual(_public_failure(coded), ("UPSTREAM_FAILED", "Runtime operation failed."))


class TeamUsageTests(unittest.TestCase):
    def test_per_call_usage_is_summed_when_summary_is_missing(self):
        events = [
            SimpleNamespace(event_type="chat.llm_call_start", payload={}),
            SimpleNamespace(
                event_type="chat.usage_metadata",
                payload={"metadata": {"usage_metadata": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}},
            ),
            SimpleNamespace(event_type="chat.llm_call_start", payload={}),
            SimpleNamespace(
                event_type="chat.usage_metadata",
                payload={"metadata": {"usage_metadata": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5}}},
            ),
        ]
        self.assertEqual(
            _usage_from_events(events),
            {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12, "model_calls": 2},
        )

    def test_cumulative_summary_replaces_per_call_sums(self):
        events = [
            SimpleNamespace(event_type="chat.llm_call_start", payload={}),
            SimpleNamespace(
                event_type="chat.usage_metadata",
                payload={"metadata": {"usage_metadata": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}},
            ),
            SimpleNamespace(event_type="chat.llm_call_start", payload={}),
            SimpleNamespace(
                event_type="chat.usage_metadata",
                payload={"metadata": {"usage_metadata": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5}}},
            ),
            SimpleNamespace(
                event_type="chat.usage_summary",
                payload={"usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12, "model_calls": 2}},
            ),
        ]
        self.assertEqual(
            _usage_from_events(events),
            {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12, "model_calls": 2},
        )


if __name__ == "__main__":
    unittest.main()
