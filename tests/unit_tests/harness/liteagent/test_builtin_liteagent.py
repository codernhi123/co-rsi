# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the shipped runtime and real child processes against local HTTP only."""

import asyncio
import json
import posixpath
import unittest
from functools import partial
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

from corsi.adapters.shared.backends import create_target
from corsi.harness.liteagent import LiteAgent, materialize
from tests.support.liteagent_http import provider


class BuiltinTests(unittest.TestCase):
    def test_final_answer_cannot_request_an_extra_turn(self):
        def emit_tool_marker_first(response):
            if len(requests) == 1:
                response["choices"][0]["message"]["content"] = "<｜｜DSML｜｜tool_calls>internal"

        for limit in (1, 2):
            with (
                self.subTest(max_turns=limit),
                provider(transform=emit_tool_marker_first) as (config, requests),
            ):
                result = asyncio.run(LiteAgent({"llm": config, "max_turns": limit}).run("Answer"))
                self.assertEqual(len(requests), limit)
                self.assertEqual(result.status, "error" if limit == 1 else "finished")
                if limit == 2:
                    self.assertEqual(result.output, "42")

    def test_malformed_or_nonfinite_native_result_never_becomes_success(self):
        with TemporaryDirectory() as temporary:
            source = materialize(Path(temporary) / "source")
            (source / "runtime/agent.py").write_text(
                """async def run(**request):
    return {"stop_reason":"completed", "answer":"42", "turns":1, "usage":[],
            "messages":[{"content":"42", "metadata":float("nan")}]}
""",
                encoding="utf-8",
            )
            response = asyncio.run(LiteAgent({"source_dir": str(source)}).run("Answer"))
            self.assertEqual(response.status, "error")
            self.assertIn("Non-finite JSON", response.error_message)

            original = {
                "stop_reason": "completed",
                "answer": {"text": "42"},
                "messages": [],
                "turns": 1,
                "usage": [],
            }
            (source / "runtime/agent.py").write_text(
                "import json\nasync def run(**request):\n    return json.loads(" + repr(json.dumps(original)) + ")\n",
                encoding="utf-8",
            )
            bad = asyncio.run(LiteAgent({"source_dir": str(source)}).run("Answer"))
            self.assertEqual(bad.status, "error")
            self.assertIn("Invalid LiteAgent result protocol", bad.error_message)
            self.assertIsInstance(bad.output, str)

    def test_chat_requires_valid_consistent_terminal_reason(self):
        def missing_reason(response):
            response["choices"][0]["finish_reason"] = None

        with provider(transform=missing_reason) as (config, requests), TemporaryDirectory() as temporary:
            _, _, usage, error = create_target(config).run_task(None, "Answer 42", Path(temporary))
        self.assertIsNotNone(error)
        self.assertTrue(usage.usage_unknown)
        self.assertEqual(usage.total_tokens, 6)
        self.assertEqual(len(requests), 1)

        def contradict(response):
            response["choices"][0]["finish_reason"] = "stop"

        with provider(editing=True, transform=contradict) as (config, requests):
            result = asyncio.run(LiteAgent({"llm": config}).run("Answer"))
        self.assertEqual(result.status, "error")
        self.assertIn("contradicts", result.error_message)

    def test_unsupported_protocol_and_extra_body_fields_rejected(self):
        with provider() as (config, requests):
            with self.assertRaisesRegex(ValueError, "LiteAgent requires chat_completions"):
                create_target({**config, "model_api": "responses"})
        self.assertEqual(requests, [])
        for field in ("model", "tools", "unknown_extension"):
            with self.subTest(field=field), patch("corsi.harness.liteagent.runtime.process.ProcessRun") as process:
                with self.assertRaisesRegex(ValueError, "supported provider extension"):
                    LiteAgent({"llm": {"extra_body": {field: "override"}}})
                process.assert_not_called()

    def test_web_tools_discover_links_and_return_bounded_text_without_model_calls(self):
        page = "证" * 16001
        for status in (200, 503):
            with self.subTest(status=status), TemporaryDirectory() as folder:
                source = materialize(Path(folder) / "candidate")
                agent = source / "agent.yaml"
                agent.write_text(agent.read_text().replace("tools: [shell]", "tools: [web_search, web_fetch]"))
                documents = []

                def document_response(body, *, document_status=status):
                    if "query" in body:
                        return 200, {
                            "overall_success": True,
                            "items": [
                                {"title": "Evidence", "url": "https://fixture.invalid/article"},
                            ],
                        }
                    return document_status, {"overall_success": True, "semanticDocument": page}

                def reply(response, *, request_numbers):
                    request_number = next(request_numbers)
                    if request_number == 1:
                        name, args = "web_search", {"query": "Find evidence"}
                    elif request_number == 2:
                        name, args = "web_fetch", {"url": "https://fixture.invalid/article"}
                    else:
                        return
                    response["choices"][0].update(
                        finish_reason="tool_calls",
                        message=dict(
                            role="assistant",
                            content=None,
                            tool_calls=[
                                dict(
                                    id=name,
                                    type="function",
                                    function=dict(
                                        name=name,
                                        arguments=json.dumps(args),
                                    ),
                                ),
                            ],
                        ),
                    )

                with provider(
                    transform=partial(reply, request_numbers=count(1)),
                    document_requests=documents,
                    document_response=document_response,
                ) as (llm, calls):
                    base = urlsplit(llm["base_url"])
                    endpoint = urlunsplit(
                        (base.scheme, base.netloc, posixpath.join(base.path, "document"), base.query, base.fragment)
                    )
                    result = asyncio.run(
                        LiteAgent(
                            dict(
                                source_dir=source,
                                max_turns=3,
                                max_calls=3,
                                llm=llm,
                                web=dict(search_url=endpoint, fetch_url=endpoint, api_key="fixture-document-key"),
                            )
                        ).run("Find and read a source")
                    )
                self.assertEqual(result.status, "finished", result.error_message)
                self.assertEqual(len(calls), 3)
                self.assertEqual([row["role"] for row in result.audit["records"]], ["primary"] * 3)
                definitions = {row["function"]["name"]: row["function"] for row in calls[0]["tools"]}
                self.assertEqual(set(definitions), {"web_search", "web_fetch", "read_skill"})
                self.assertEqual(set(definitions["web_fetch"]["parameters"]["properties"]), {"url"})
                self.assertEqual(documents[1][0]["url"], "https://fixture.invalid/article")
                self.assertEqual([row[1] for row in documents], ["Bearer fixture-document-key"] * 2)
                results = [row["content"] for row in calls[-1]["messages"] if row["role"] == "tool"]
                self.assertIn("https://fixture.invalid/article", results[0])
                if status == 200:
                    self.assertEqual(len(results[1]), 16000)
                    self.assertTrue(results[1].startswith("证") and results[1].endswith("[Page text truncated]"))
                else:
                    self.assertIn("Tool web_fetch error:", results[1])
                    self.assertIn("503", results[1])
                self.assertNotIn("fixture-document-key", json.dumps(result.trace_events))

    def test_gateway_declines_retries_after_provider_failure(self):
        with provider(failures=1, failure_status=502) as (llm, requests):
            result = asyncio.run(
                LiteAgent(
                    {
                        "llm": {**llm, "llm_max_retries": 2},
                        "max_turns": 3,
                    }
                ).run("Answer 42")
            )
        self.assertEqual(result.status, "error")
        self.assertEqual(result.output, "")
        self.assertIn("Model HTTP 502", result.error_message)
        (request,) = requests
        (record,) = result.audit["records"]
        self.assertTrue(request["_test_path"].endswith("/chat/completions"))
        self.assertFalse(request.get("stream", False))
        self.assertEqual((record["status_code"], record["response_mode"], record["usage"]), (502, "json", None))
        self.assertTrue(result.audit["violations"])

    def test_chat_transport_returns_success_events_for_explicit_and_auto(self):
        from corsi.substrate.metering.external_usage import collect_usage

        for protocol, model, endpoint in (
            ("chat_completions", "gpt-custom", "/chat/completions"),
        ):
            with self.subTest(protocol=protocol), provider() as (llm, requests):
                result = asyncio.run(
                    LiteAgent(
                        {
                            "llm": {
                                **llm,
                                "model_name": model,
                                "model_api": protocol,
                                "max_tokens": 37,
                                "extra_body": {
                                    "top_k": 9,
                                    "chat_template_kwargs": {"enable_thinking": False},
                                },
                            }
                        }
                    ).run("Answer 42")
                )
            self.assertEqual((result.status, result.output), ("finished", "42"), result.error_message)
            (request,) = requests
            self.assertTrue(request["_test_path"].endswith(endpoint))
            self.assertEqual(request["model"], model)
            self.assertEqual(request["model"], result.usage["model_calls"][0]["model"])
            self.assertEqual(request.get("max_output_tokens", request.get("max_tokens")), 37)
            self.assertEqual(request["top_k"], 9)
            if protocol == "chat_completions":
                (record,) = result.audit["records"]
                self.assertFalse(request.get("stream", False))
                self.assertEqual((record["status_code"], record["response_mode"]), (200, "json"))
                self.assertEqual(record["usage"]["total_tokens"], 6)
                self.assertFalse(result.audit["violations"])
            usage = collect_usage(result.usage["model_calls"])
            self.assertEqual(usage.total_tokens, 6)
            self.assertFalse(usage.usage_unknown)
            self.assertTrue(any(event["kind"] == "model_turn" for event in result.trace_events))
            self.assertTrue(result.usage["trace_complete"])
