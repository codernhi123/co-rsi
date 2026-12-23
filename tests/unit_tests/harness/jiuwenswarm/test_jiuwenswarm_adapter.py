# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline error/protocol checks; these do not execute or simulate JiuwenSwarm."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from corsi.harness.jiuwenswarm.runner import (
    JiuwenSwarmAdapter,
    final_answer,
    load_agent_resources,
    parse_response,
    partial_response,
)


class ResourceTests(unittest.TestCase):
    def test_agentos_replaces_only_system_message_on_each_call(self):
        from corsi.harness.jiuwenswarm.runtime.run_agent import _replace_workspace_system

        history = [dict(role="user", content="task"), dict(role="tool", content="test result")]
        messages = [dict(role="system", content="native"), *history]
        for prompt in ("first", "second\n\n## Selected skill: example\n\nguidance\n"):
            _replace_workspace_system(messages, prompt)
            self.assertEqual(messages, [dict(role="system", content=prompt), *history])
        for invalid in ([], history, [messages[0], *messages]):
            with self.assertRaises(ValueError):
                _replace_workspace_system(invalid, "candidate")

    def test_workspace_cannot_fall_back_to_host_cli(self):
        from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm

        for options in (
            dict(workspace_mode="code"),
            dict(workspace_mode="normal", workspace_transport="agentos"),
            dict(workspace_transport="agentos"),
            dict(native_harness=True),
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                JiuwenSwarmAdapter(llm(), **options)

    def test_native_task_requires_source_agentos_and_workspace(self):
        from corsi.adapters.target.harness import jiuwenswarm as task
        from tests.unit_tests.harness.jiuwenswarm.broker_payload import task_payload

        payload = dict(
            task_payload(),
            backend="jiuwenswarm-source",
            source_artifact={},
            native_harness=True,
            workspace_mode="code",
            workspace_transport="cli",
            enable_file_tools=False,
            timeout=30,
            deadline=1,
        )
        with self.assertRaisesRegex(ValueError, "AgentOS source"):
            task.preflight(payload, source_build=True)
        payload["workspace_transport"] = "agentos"
        with self.assertRaisesRegex(ValueError, "repository Task"):
            task.execute(payload, "task", None, None, None, None, source_build=True)
        with self.assertRaisesRegex(ValueError, "AgentOS source"):
            task.execute(payload, "task", None, None, None, None, source_build=False)

    def test_arm64_example_uses_broker_without_host_source(self):
        from corsi.application.experiment import plan_experiment
        from tests.support.paths import PROJECT

        example = PROJECT / "examples/swebench/jiuwenswarm-verified-skill-arm64.yaml"
        with tempfile.TemporaryDirectory() as tmp:
            recipe = plan_experiment(example, Path(tmp) / "prepare")["recipe"]
        config = recipe["target"]["adapter"]["config"]
        self.assertEqual(config["container_image"], "corsi-jiuwenswarm:arm64")
        self.assertIsNone(config.get("source_dir"))

    def test_workspace_transport_requires_native_container(self):
        from corsi.harness.jiuwenswarm import normalize_options

        container = dict(container_image="jiuwen:test", model_only_network=True, trusted_model_gateway=True)
        for options in (
            dict(workspace_transport="agentos"),
            dict(container, workspace_mode="normal"),
            dict(container, workspace_transport="unknown"),
            dict(container, workspace_transport="agentos", allowed_tools=["read_file"]),
            dict(container, workspace_transport="agentos", workspace_mode="work"),
            dict(container, workspace_transport="agentos", prompt_profile="qa_text_v1"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "workspace"):
                normalize_options(options)

    def test_unsupported_model_options_are_rejected_instead_of_ignored(self):
        from corsi.adapters.worker.jiuwenswarm import JiuwenSwarmWorker

        for cls in (JiuwenSwarmAdapter, JiuwenSwarmWorker):
            for option, value in (
                ("model_api", "responses"),
                ("reasoning_effort", "low"),
                ("typo", "unsupported"),
            ):
                with (
                    self.subTest(cls=cls.__name__, option=option),
                    self.assertRaisesRegex(ValueError, "Unsupported JiuwenSwarm"),
                ):
                    cls({option: value}, source_dir="unused")

    def test_loaded_upstream_modules_must_come_from_selected_sources(self):
        from corsi.harness.jiuwenswarm.runtime.run_agent import verify_origins

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(
                os.environ,
                {
                    "CORSI_JIUWEN_SOURCE": str(root / "swarm"),
                    "CORSI_CORE_SOURCE": str(root / "core"),
                },
            ):
                for actual, rejected in (
                    (root / "swarm/jiuwenswarm/__init__.py", False),
                    (root / "other/jiuwenswarm/__init__.py", True),
                ):
                    modules = {
                        "jiuwenswarm": SimpleNamespace(__file__=str(actual)),
                        "openjiuwen.core": SimpleNamespace(__file__=str(root / "core/openjiuwen/core/__init__.py")),
                    }
                    with patch(
                        "corsi.harness.jiuwenswarm.runtime.run_agent.sys",
                        SimpleNamespace(modules=modules),
                    ):
                        if rejected:
                            with self.assertRaisesRegex(RuntimeError, "Unexpected upstream module origin"):
                                verify_origins()
                        else:
                            verify_origins()

    def validate(self, tools, skills, body=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "prompts").mkdir()
            (root / "prompts/system.md").write_text("Follow the public task.", encoding="utf-8")
            (root / "agent.yaml").write_text(
                yaml.safe_dump({"mode": "agent.work.normal", "tools": tools, "skills": skills}),
                encoding="utf-8",
            )
            if body is not None:
                (root / "skills/calibration").mkdir(parents=True)
                (root / "skills/calibration/SKILL.md").write_text(body, encoding="utf-8")
            return load_agent_resources(root, {"read_file"})

    def test_resource_policy_and_skill_validation(self):
        with self.assertRaisesRegex(ValueError, "distinct simple names"):
            self.validate(["read_file"], ["../hidden"])
        for tool in ("write_file", "bash"):
            with self.assertRaisesRegex(ValueError, "adapter policy"):
                self.validate([tool], [])
        with self.assertRaisesRegex(ValueError, "Missing selected"):
            self.validate(["read_file"], ["calibration"])
        with self.assertRaisesRegex(ValueError, "front matter"):
            self.validate(["read_file"], ["calibration"], "---\nname: other\ndescription: Example\n---\nBody")
        with self.assertRaisesRegex(ValueError, "require read_file"):
            self.validate([], ["calibration"], "---\nname: calibration\ndescription: Example\n---\nBody")


class ProtocolTests(unittest.TestCase):
    def test_partial_response_preserves_prefix_usage_without_double_counting(self):
        usage_event = self.record(
            type="event",
            sequence=0,
            event_type="chat.usage_metadata",
            payload={"metadata": {"usage_metadata": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}},
        )
        bad_terminal = self.record(sequence=1, elapsed=float("nan"))
        text = "\n".join(map(json.dumps, (usage_event, bad_terminal)))
        with self.assertRaises(ValueError):
            parse_response(text, 0, "request")
        records, usage = partial_response(text, "request")
        self.assertEqual(len(records), 1)
        self.assertEqual(usage.total_tokens, 7)
        self.assertTrue(usage.usage_unknown)

        summary = {
            "type": "event",
            "sequence": 1,
            "request_id": "request",
            "schema_version": "0.1",
            "session_id": "session",
            "event_type": "chat.usage_summary",
            "payload": {"usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}},
        }
        _, dedup_usage = partial_response("\n".join((json.dumps(usage_event), json.dumps(summary))), "request")
        self.assertEqual(dedup_usage.total_tokens, 7)
        self.assertTrue(dedup_usage.usage_unknown)

        rows = [
            {"event_type": "chat.llm_call_start", "payload": {}},
            {
                "event_type": "chat.usage_metadata",
                "payload": {"metadata": {"usage_metadata": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}},
            },
            {"event_type": "chat.llm_call_start", "payload": {}},
        ]
        for index, row in enumerate(rows):
            row.update(
                type="event",
                sequence=index,
                request_id="request",
                schema_version="0.1",
                session_id="session",
            )
        interrupted_records, interrupted_usage = partial_response(
            "\n".join(json.dumps(row) for row in rows) + '\n{"truncated":', "request"
        )
        self.assertEqual(len(interrupted_records), 3)
        self.assertEqual(interrupted_usage.total_tokens, 7)
        self.assertEqual(interrupted_usage.llm_calls, 2)
        self.assertEqual(interrupted_usage.missing_usage_calls, 1)
        self.assertTrue(interrupted_usage.usage_unknown)

    def test_malformed_usage_preserves_answer_and_received_usage_events(self):
        for billed in (None, {"input_tokens": 5, "output_tokens": "bad"}):
            event = self.record(
                type="event",
                sequence=0,
                event_type="chat.usage_metadata",
                payload={"metadata": {"usage_metadata": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}}},
            )
            answer = self.record(type="event", sequence=1, event_type="chat.final", payload={"content": "42"})
            terminal = self.record(sequence=2, usage=billed)
            with self.subTest(usage=billed):
                _, records, usage = parse_response("\n".join(map(json.dumps, (event, answer, terminal))), 0, "request")
                self.assertEqual(final_answer(records), "42")
                self.assertTrue(usage.usage_unknown)
                self.assertEqual((usage.prompt_tokens, usage.completion_tokens, usage.total_tokens), (5, 2, 7))

    def test_final_answer_excludes_tool_preamble_and_keeps_final_tail(self):
        records = [
            {"event_type": "chat.delta", "payload": {"content": "I will read the Skill."}},
            {"event_type": "chat.tool_call", "payload": {}},
            {"event_type": "chat.delta", "payload": {"content": "ANSWER_"}},
            {"event_type": "chat.final", "payload": {"content": "TAIL"}},
        ]
        self.assertEqual(final_answer(records), "ANSWER_TAIL")
        self.assertEqual(records[0]["payload"]["content"], "I will read the Skill.")

    def record(self, **fields):
        row = {
            "type": "result",
            "schema_version": "0.1",
            "sequence": 0,
            "request_id": "request",
            "session_id": "session",
            "exit_code": 0,
            "status": "completed",
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "model_calls": 1},
        }
        row.update(fields)
        return row

    def test_incomplete_or_unverified_usage_is_unknown(self):
        event = self.record(type="event", event_type="context.usage", usage={"total_tokens": 999})
        terminal = self.record(sequence=1)
        _, _, context_usage = parse_response(json.dumps(event) + "\n" + json.dumps(terminal), 0, "request")
        self.assertEqual(context_usage.total_tokens, 12)
        self.assertFalse(context_usage.usage_unknown)
        _, _, usage = parse_response(json.dumps(self.record(usage={})), 0, "request")
        self.assertTrue(usage.usage_unknown)
        _, _, failed_usage = parse_response(
            json.dumps(
                self.record(
                    status="failed",
                    exit_code=1,
                    usage={
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "model_calls": 0,
                    },
                )
            ),
            1,
            "request",
        )
        self.assertTrue(failed_usage.usage_unknown)
        start = self.record(type="event", event_type="chat.llm_call_start")
        terminal = self.record(
            sequence=1,
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_calls": 0},
        )
        _, _, missing_usage = parse_response(json.dumps(start) + "\n" + json.dumps(terminal), 0, "request")
        self.assertTrue(missing_usage.usage_unknown)

    def test_invalid_protocol_or_duplicate_terminal_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_response("{broken", 7, "request")
        with self.assertRaises(ValueError):
            parse_response(json.dumps(self.record(status="mystery")), 0, "request")
        with self.assertRaises(ValueError):
            parse_response(json.dumps(self.record(error={"code": "MODEL_ERROR"})), 0, "request")
        row = self.record()
        with self.assertRaises(ValueError):
            parse_response(json.dumps(row) + "\n" + json.dumps(row), 0, "request")
        with self.assertRaises(ValueError):
            parse_response(json.dumps(row), 0, "other")


class AdapterRecoveryTests(unittest.TestCase):
    def test_call_configuration_and_redaction_stay_fixed_during_preflight(self):
        import corsi.harness.jiuwenswarm.runner as module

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
                captured.append((command, request, options, config))
                identity = {
                    "schema_version": "0.1",
                    "request_id": request["request_id"],
                    "session_id": "local-test",
                }
                rows = [
                    {
                        **identity,
                        "type": "event",
                        "sequence": 0,
                        "event_type": "chat.final",
                        "payload": {"content": options["env"]["CORSI_JIUWEN_KEY"]},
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
                "modes": {"agent": {"memory": {}}},
                "auto_recap": {},
            }
            (source / "jiuwenswarm/resources/config.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
            candidate = root / "candidate"
            (candidate / "config").mkdir(parents=True)
            (candidate / "prompts").mkdir()
            (candidate / "agent.yaml").write_text("mode: agent.work.normal\ntools: []\nskills: []\n", encoding="utf-8")
            (candidate / "config/config.yaml").write_text("{}", encoding="utf-8")
            (candidate / "prompts/system.md").write_text("Answer", encoding="utf-8")
            working = root / "work"
            working.mkdir()
            original = {
                "api_key": "fake-old-key",
                "base_url": "http://127.0.0.1",
                "model_name": "fake-model",
                "max_tokens": 37,
            }
            adapter = module.JiuwenSwarmAdapter(
                original,
                source_dir=source,
                python_executable="original-python",
                max_turns=3,
                timeout=300,
                run_timeout=150,
                runs_root=root / "audit",
                agent_id="original-agent",
            )
            original["max_tokens"] = 0
            self.assertEqual(adapter.llm_config["max_tokens"], 37)

            async def change_defaults(*args, **kwargs):
                adapter.llm_config.update(api_key="fake-new-key", max_tokens=0)
                adapter.max_turns = 0
                adapter.timeout = 0.001
                adapter.run_timeout = 0
                adapter.preflight_timeout = 0.001
                adapter.source_dir = root / "missing-source"
                adapter.python_executable = "wrong-python"
                adapter.agent_id = "wrong-agent"
                adapter.runs_root = root / "wrong-audit"
                adapter.allowed_tools = frozenset({"shell"})

            with (
                patch.object(module, "verify_source", side_effect=change_defaults),
                patch.object(module, "ProcessRun", FakeRun),
            ):
                output, steps, usage, error = adapter.run_task(candidate, "test", working)
                self.assertIsNone(error)
                command, request, options, config = captured[0]
                self.assertEqual(
                    (
                        command[0],
                        request["max_turns"],
                        request["agent"]["name"],
                        request["timeout_seconds"],
                    ),
                    ("original-python", 3, "original-agent", 150),
                )
                self.assertGreater(options["timeout"], 0)
                self.assertLessEqual(options["timeout"], 300)
                client_config = config["models"]["defaults"][0]["model_client_config"]
                self.assertEqual(client_config["timeout"], 150)
                self.assertEqual(client_config["stream_first_chunk_timeout"], 135)
                self.assertEqual(client_config["stream_idle_timeout"], 120)
                self.assertEqual(options["env"]["CORSI_JIUWEN_KEY"], "fake-old-key")
                self.assertEqual(config["models"]["defaults"][0]["model_config_obj"]["max_tokens"], 37)
                self.assertIs(config["react"]["enable_read_image_multimodal"], False)
                self.assertEqual(output, "[REDACTED]")
                self.assertTrue(all(step["agent_id"] == "original-agent" for step in steps))
                audit = next((root / "audit").glob("*/adapter_result.json")).read_text(encoding="utf-8")
                self.assertNotIn("fake-old-key", audit)
                self.assertFalse((root / "wrong-audit").exists())
                # Later calls validate the changed defaults and must fail before launch.
                _, _, _, next_error = adapter.run_task(candidate, "test", working)
                self.assertIsNotNone(next_error)
                self.assertEqual(len(captured), 1)
                self.assertEqual(request["mode"], "agent.work.normal")

                from corsi.adapters.target.harness.jiuwenswarm import _select_workspace_tools

                _select_workspace_tools(candidate)
                tools = module.WORKSPACE_TOOLS
                config = dict(adapter.llm_config, api_key="fake-old-key", max_tokens=37)
                with self.assertRaisesRegex(ValueError, "Only native file tools"):
                    module.JiuwenSwarmAdapter(config, source_dir=source, allowed_tools=tools)
                workspace = module.JiuwenSwarmAdapter(
                    config, source_dir=source, allowed_tools=tools, workspace_task=True, timeout=300
                )
                _, _, _, error = workspace.run_task(candidate, "test", working)
                self.assertIsNone(error)
                request = captured[-1][1]
                self.assertEqual(request["mode"], "agent.code.normal")
                self.assertEqual(request["agent"]["tools"], list(tools))
                self.assertEqual(request["permissions"]["tools"], dict.fromkeys(tools, "allow"))
                self.assertEqual(captured[-1][0][-2:], ["--run-json", "-"])
                for mode, runtime_mode in (("normal", "normal"), ("code", "agent.code.normal")):
                    with self.subTest(mode=mode):
                        native = module.JiuwenSwarmAdapter(
                            config,
                            source_dir=source,
                            allowed_tools=tools,
                            workspace_task=True,
                            workspace_transport="agentos",
                            workspace_mode=mode,
                            timeout=300,
                        )
                        _, _, _, error = native.run_task(candidate, "test", working)
                        self.assertIsNone(error)
                        command, body, options, _ = captured[-1]
                        self.assertEqual(command[-1], "--workspace-agentos")
                        self.assertEqual(body["mode"], runtime_mode)
                        self.assertNotIn("permissions", body)
                        self.assertNotIn("agent", body)
                        self.assertEqual(body["workspace"]["trusted_dirs"], [str(working.resolve())])
                        self.assertEqual(request["agent"]["instructions"], body["system_prompt"])
                        self.assertEqual(body["input"], "test")
                        self.assertEqual(options["env"]["JIUWENSWARM_EVAL_SKIP_PROCESS_HISTORY"], "1")
                        native.native_harness = True
                        native.max_turns = 2**31 - 1
                        native.artifact_tree = {"jiuwenswarm/__init__.py": {}}
                        _, _, _, error = native.run_task(candidate, "test", working)
                        self.assertIsNone(error)
                        _, body, options, _ = captured[-1]
                        self.assertIs(body["native_harness"], True)
                        self.assertNotIn("max_turns", body)
                        self.assertGreater(body["timeout_seconds"], 0)
                        self.assertNotIn("system_prompt", body)
                        self.assertEqual(body["skills"], [])
                        self.assertEqual(body["input"], "test")
                        self.assertEqual(options["env"]["CORSI_JIUWEN_SOURCE_ARTIFACT"], "verified")


if __name__ == "__main__":
    unittest.main()
