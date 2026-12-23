# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted Responses/SSE transport. Candidate code never owns credentials or billing.

Shares the existing gateway lifecycle and HTTP control surface. Events are passed
through; only routing, model, reasoning and external output limits are fixed.
"""

import asyncio
import hashlib
import json
import os
import signal
import threading
import time
from http.server import ThreadingHTTPServer

from openai import APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient

from corsi.substrate.sandbox.gateways.chat import LIMIT, Gateway, QuotaExceeded, handler


def normalized_usage(value):
    if not isinstance(value, dict):
        return None
    keys = ("input_tokens", "output_tokens", "total_tokens")
    if any(type(value.get(k)) is not int or value[k] < 0 for k in keys):
        return None
    if value["input_tokens"] + value["output_tokens"] != value["total_tokens"]:
        return None
    aliases = (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"))
    for alias, native in aliases:
        if alias in value and (type(value[alias]) is not int or value[alias] != value[native]):
            return None
    return dict(
        prompt_tokens=value["input_tokens"],
        completion_tokens=value["output_tokens"],
        total_tokens=value["total_tokens"],
        prompt_tokens_details=value.get("input_tokens_details", {}),
        completion_tokens_details=value.get("output_tokens_details", {}),
    )


async def read_stream(chunks, deadline, observe):
    """Read bounded SSE lines and require a native Responses terminal event."""
    line, data, size = bytearray(), [], 0
    async for chunk in chunks:
        if time.monotonic() >= deadline:
            raise TimeoutError("Responses stream deadline exceeded")
        size += len(chunk)
        if size > 8 * LIMIT:
            raise ValueError("Responses stream exceeds bound")
        start = 0
        while start < len(chunk):
            end = chunk.find(b"\n", start)
            if end == -1:
                break
            stop = end + 1
            line.extend(chunk[start:stop])
            start = stop
            if len(line) > LIMIT:
                raise ValueError("Responses stream line exceeds bound")
            content = line.rstrip(b"\r\n")
            line.clear()
            if content:
                if content.startswith(b"data:"):
                    data.append(content[5:].lstrip())
                continue
            if not data:
                continue
            event = json.loads(b"\n".join(data))
            data.clear()
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("Invalid Responses event")
            if event["type"] in ("response.completed", "response.failed", "response.incomplete"):
                return event
            if event["type"] == "error":
                raise ValueError("Upstream Responses stream error")
            if observe is not None:
                observe(event)
        line.extend(chunk[start:])
        if len(line) > LIMIT:
            raise ValueError("Responses stream line exceeds bound")
    raise ValueError("Responses stream ended before a terminal event")


async def close_error_body(response):
    # Let the SDK raise its typed HTTP error using the status alone. The gateway
    # never forwards provider error bodies, and they need not be read into memory.
    if response.status_code != 200:
        await response.aclose()


def http_failure(record, status):
    record.update(status_code=status, error=f"Model HTTP {status}", terminal_usage=False)
    return status, b'{"error":{"message":"Upstream model request failed"}}'


class ResponsesGateway(Gateway):
    request_path = "/v1/responses"

    def __init__(self, config, audit_path):
        super().__init__(config, audit_path)
        self._exchange = None
        self._cancel_exchange = False

    def invoke(self, request, *, start_stream=None, observe_chunk=None):
        try:
            return super().invoke(request, start_stream=start_stream, observe_chunk=observe_chunk)
        except QuotaExceeded:
            raise
        except ValueError:
            # A native client may reconnect once after an unknown SSE error code.
            # Refuse that reconnect before another paid request and retain the
            # protocol diagnosis, rather than reporting a generic policy error.
            with self.lock:
                failure = getattr(self, "_protocol_error", None)
            if failure is None:
                raise
            return 400, json.dumps(dict(error=failure)).encode()

    def _protocol_failure(self, record, response):
        message = (
            "Upstream Responses protocol error: response.completed requires "
            "response.status='completed'; received " + repr(record["response_status"])
        )
        failure = dict(code="upstream_protocol_error", message=message)
        details = response.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        # Outer recovery consumes the provider's reason; the protocol diagnosis
        # remains in error and in the gateway-generated failure event.
        record.update(
            error=message,
            finish_reason=(reason if isinstance(reason, str) and reason else "upstream_protocol_error"),
        )
        with self.lock:
            self._protocol_error = failure
            self.audit["stopped"] = True
        # HTTP 200 is already streaming. Send an explicit *gateway* failure,
        # not the contradictory completed event that the native core accepts.
        result = dict(id=response.get("id", "corsi_gateway_failure"), status="failed", error=failure)
        if record["terminal_usage"]:
            result["usage"] = response["usage"]
        return 200, json.dumps(dict(type="response.failed", response=result)).encode()

    @staticmethod
    def terminal_events(raw):
        return [json.loads(raw)]

    def settle(self, timeout):
        self.stop_dispatch()
        if not self.idle.wait(max(0, timeout)):
            with self.lock:
                self._cancel_exchange = True
                if self._exchange is not None:
                    loop, task = self._exchange
                    loop.call_soon_threadsafe(task.cancel)
            # Give the cancelled coroutine a bounded window to close the SDK
            # stream before taking the final audit snapshot.
            self.idle.wait(1)
        return super().settle(0)

    async def _request(self, body, record, *, started, start_stream, observe_chunk):
        with self.lock:
            if self._cancel_exchange:
                raise asyncio.CancelledError()
            self._exchange = asyncio.get_running_loop(), asyncio.current_task()
        try:
            extra = {"client_metadata": body["client_metadata"]} if "client_metadata" in body else {}
            extra.update(self.config["llm"].get("extra_body") or {})
            params = {key: value for key, value in body.items() if key != "client_metadata"}
            llm, timeout = self.config["llm"], self.config["timeout"]
            deadline = started + timeout
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                client = DefaultAsyncHttpxClient(
                    follow_redirects=False,
                    trust_env=False,
                    event_hooks={"response": [close_error_body]},
                )
                async with AsyncOpenAI(
                    base_url=llm["base_url"],
                    api_key=llm["api_key"],
                    max_retries=0,
                    timeout=timeout,
                    http_client=client,
                ) as sdk:
                    async with sdk.responses.with_streaming_response.create(
                        **params,
                        extra_body=extra,
                        extra_headers={
                            "Accept": "text/event-stream" if body["stream"] else "application/json",
                            "Accept-Encoding": "identity",
                        },
                    ) as response:
                        record["status_code"] = response.status_code
                        if response.status_code != 200:
                            return http_failure(record, response.status_code)
                        if not body["stream"]:
                            raw = bytearray()
                            async for chunk in response.iter_bytes():
                                raw.extend(chunk)
                                if len(raw) > LIMIT:
                                    raise ValueError("Responses result exceeds bound")
                            result = json.loads(raw)
                            status = result.get("status")
                            code, error = self._terminal_result(
                                {"type": f"response.{status}", "response": result}, record
                            )
                            return code, bytes(raw) if code == 200 else error
                        if "text/event-stream" not in response.headers.get("Content-Type", ""):
                            raise ValueError("Expected native Responses SSE")
                        if start_stream is not None:
                            start_stream()
                        terminal = await read_stream(response.iter_bytes(), deadline, observe_chunk)
            return self._terminal_result(terminal, record)
        except APIStatusError as exc:
            return http_failure(record, exc.status_code)
        finally:
            with self.lock:
                self._exchange = None

    def _terminal_result(self, terminal, record):
        result = terminal.get("response", {})
        record["terminal_type"] = terminal["type"]
        record["response_status"] = result.get("status") if isinstance(result, dict) else None
        if not isinstance(result, dict):
            result = {}
        record["usage"] = normalized_usage(result.get("usage"))
        record["terminal_usage"] = record["usage"] is not None
        record["response_error"] = result.get("error")
        record["incomplete_details"] = result.get("incomplete_details")
        if self.config.get("debug_llm_io"):
            record["debug_response"] = result
        if terminal["type"] == "response.completed":
            valid = record["response_status"] == "completed"
            if self.config.get("role"):
                items = result.get("output")
                valid = (
                    valid
                    and result.get("error") is None
                    and result.get("incomplete_details") is None
                    and isinstance(items, list)
                    and all(isinstance(item, dict) and item.get("status") in (None, "completed") for item in items)
                )
                if not valid:
                    record["terminal_usage"] = False
            if not valid:
                return self._protocol_failure(record, result)
        if terminal["type"] in ("response.failed", "response.incomplete"):
            record["finish_reason"] = (result.get("incomplete_details") or {}).get("reason", terminal["type"])
            record["error"] = "Upstream " + terminal["type"]
            # HTTP 200 means the SSE envelope was delivered, not model success.
            # Preserve the native diagnosis; the task gateway stops below.
            return 200, json.dumps(terminal).encode()
        good = terminal["type"] == "response.completed" and result.get("status") == "completed"
        record["finish_reason"] = (
            "stop" if good else (result.get("incomplete_details") or {}).get("reason", terminal["type"])
        )
        record["error"] = None if good and record["terminal_usage"] else "Incomplete response or missing provider usage"
        if record["error"]:
            return 502, b'{"error":{"message":"Incomplete Responses result"}}'
        return 200, json.dumps(terminal).encode()

    def _invoke(self, request, *, start_stream, observe_chunk):
        allowed = {
            "model",
            "input",
            "instructions",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "reasoning",
            "store",
            "stream",
            "include",
            "prompt_cache_key",
            "client_metadata",
            "text",
            "metadata",
            "service_tier",
            "max_output_tokens",
            "temperature",
            "top_p",
            "truncation",
            "stream_options",
            "safety_identifier",
            "previous_response_id",
        }
        if not isinstance(request, dict) or set(request) - allowed or not isinstance(request.get("input"), list):
            raise ValueError("Unsupported Responses request")
        if request.get("stream") is not True:
            raise ValueError("Responses gateway requires streaming")
        if request.get("previous_response_id"):
            raise ValueError("Cross-request server history is not permitted; send explicit input")
        allow_web_search = self.config.get("allow_web_search", False)
        if not isinstance(allow_web_search, bool):
            raise ValueError("allow_web_search must be boolean")
        for tool in request.get("tools", []):
            if not isinstance(tool, dict) or tool.get("type") not in (
                "function",
                "custom",
                "namespace",
                "web_search",
                "web_search_preview",
                "tool_search",
            ):
                raise ValueError("Unsupported Codex tool declaration")
            if tool["type"] in ("web_search", "web_search_preview") and not allow_web_search:
                raise ValueError("Web search is disabled by experiment policy")
        reasoning = request.get("reasoning", {})
        if not isinstance(reasoning, dict):
            raise ValueError("Invalid reasoning controls")
        max_tokens = self.config["llm"]["max_tokens"]
        body = dict(
            request,
            model=self.config["llm"]["model_name"],
            stream=True,
            max_output_tokens=max_tokens,
        )
        if "temperature" in self.config["llm"]:
            body["temperature"] = self.config["llm"]["temperature"]
        if max_tokens is None:
            del body["max_output_tokens"]
        body["reasoning"] = dict(reasoning)
        effort = self.config["llm"].get("reasoning_effort")
        if "reasoning_effort" in self.config["llm"]:
            body["reasoning"]["effort"] = effort
        if self.config.get("role"):
            body["store"] = False
            body["reasoning"] = {"effort": effort} if effort else {}
        record = dict(
            model=body["model"],
            usage=None,
            error="incomplete model request",
            request_audit=dict(
                wire_api="responses",
                stream=True,
                max_tokens=body.get("max_output_tokens"),
                request_sha256=hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
                tool_count=len(body.get("tools", [])),
            ),
        )
        with self.lock:
            self.check_quota()
            if self.config.get("role"):
                record["role"] = self.config["role"]
            if self.config.get("debug_llm_io"):
                record["debug_request"] = body
            self.annotate_role(record)
            self.audit["records"].append(record)
            self.idle.clear()
            self.save()
        started = time.monotonic()
        try:
            return asyncio.run(
                self._request(
                    body,
                    record,
                    started=started,
                    start_stream=start_stream,
                    observe_chunk=observe_chunk,
                )
            )
        except asyncio.CancelledError:
            # Settlement classifies the still pending receipt as unknown usage.
            return 502, b'{"error":{"message":"Responses gateway stopped"}}'
        except Exception as exc:
            record.update(
                error="Responses transport/protocol failure",
                error_type=type(exc).__name__,
                error_kind="timeout" if isinstance(exc, (TimeoutError, APITimeoutError)) else "transport",
            )
            return 502, b'{"error":{"message":"Responses gateway failed"}}'
        finally:
            with self.lock:
                # Broker rejects any audited failure; prevent further paid retries.
                if record.get("error"):
                    self.audit["stopped"] = True
                record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
                self.save()
                self.idle.set()


def main():
    config = json.loads(os.environ.pop("CORSI_GATEWAY_CONFIG"))
    config["downstream_sse"] = True
    gateway = ResponsesGateway(config, "/tmp/corsi-gateway-audit.json")
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    with ThreadingHTTPServer(("model-egress", 8080), handler(gateway)) as server:
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            stopped.wait()
        finally:
            gateway.settle(0)
            server.shutdown()
            serving.join()


if __name__ == "__main__":
    main()
