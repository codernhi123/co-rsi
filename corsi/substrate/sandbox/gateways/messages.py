# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Broker-owned Messages egress with trusted call and usage accounting."""

import http.client
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic
from urllib.parse import urlsplit

from corsi.substrate.sandbox.gateways.chat import LIMIT, Gateway, QuotaExceeded, network_error_type


class MessagesBudgetExhausted(ValueError):
    """A valid request arrived after the settled physical-call limit."""


class MessagesGatewayStopped(ValueError):
    """A valid request arrived after upstream generation had already stopped."""


def _read_stream(response, connection, deadline):
    body, data, usage, finish = bytearray(), [], {}, None
    started = stopped = False
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Messages stream timed out")
        sock = connection.sock
        if sock is None:
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        line = response.readline(LIMIT + 1)
        if not line:
            break
        body.extend(line)
        if len(body) > LIMIT:
            raise ValueError("Messages response exceeds bound")
        if line.startswith(b"data:"):
            data.append(line[5:].lstrip())
        elif line.strip() == b"" and data:
            event = json.loads(b"".join(data))
            data.clear()
            kind = event["type"]
            if kind == "message_start":
                if started:
                    raise ValueError("Repeated Messages start")
                started = True
                usage.update(event["message"].get("usage") or {})
                # The start event may report provisional output tokens.
                usage.pop("output_tokens", None)
            elif kind == "message_delta":
                usage.update(event.get("usage") or {})
                finish = event["delta"].get("stop_reason") or finish
            elif kind == "message_stop":
                stopped = True
                break
            elif kind == "error":
                raise ValueError("Messages stream reported an upstream error")
    if not started or not stopped or finish is None:
        raise ValueError("Incomplete Messages stream")
    return bytes(body), usage, finish


def _normalized_usage(value):
    input_tokens, output_tokens = value.get("input_tokens"), value.get("output_tokens")
    cached = value.get("cache_read_input_tokens", 0)
    written = value.get("cache_creation_input_tokens", 0)
    if not all(type(x) is int and x >= 0 for x in (input_tokens, output_tokens, cached, written)):
        return None
    prompt_tokens = input_tokens + cached + written
    return dict(
        prompt_tokens=prompt_tokens,
        completion_tokens=output_tokens,
        total_tokens=prompt_tokens + output_tokens,
        prompt_tokens_details=dict(cached_tokens=cached),
    )


def _request_body(request, llm, *, claude=False, default_model=None):
    allowed = {"messages", "system", "temperature", "stop_sequences", "tools"}
    controlled = {"model", "stream", "max_tokens", "thinking", "output_config"}
    if claude:
        controlled.update(("metadata", "context_management"))
    error = "Invalid Messages request"
    if not isinstance(request, dict) or set(request) - allowed - controlled:
        raise ValueError(error)
    if request.get("stream") is not True or not isinstance(request.get("messages"), list):
        raise ValueError(error)
    if request.get("model") not in (llm["model_name"], default_model or llm["model_name"]):
        raise ValueError(error)
    tools = request.get("tools", [])
    tool_fields = {"name", "description", "input_schema", "defer_loading"}
    if claude:
        tool_fields.update(("type", "cache_control", "strict"))
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict)
        or set(tool) - tool_fields
        or (claude and tool.get("type", "custom") != "custom")
        or not isinstance(tool.get("input_schema"), dict)
        for tool in tools
    ):
        raise ValueError("Messages supports only candidate-defined tool schemas")
    effort = llm.get("reasoning_effort")
    body = {key: request[key] for key in allowed if key in request}
    body.update(model=llm["model_name"], max_tokens=llm["max_tokens"], stream=True)
    if "temperature" in llm:
        body["temperature"] = llm["temperature"]
    if claude:
        if effort not in (None, "none", "low", "medium", "high", "xhigh"):
            raise ValueError("Unsupported trusted Claude reasoning effort")
        adaptive = effort not in (None, "none")
        body["thinking"] = {"type": "adaptive" if adaptive else "disabled"}
        if adaptive:
            body["output_config"] = {"effort": effort}
    else:
        effort = effort or "high"
        if effort not in ("off", "low", "high", "max"):
            raise ValueError("Unsupported trusted DeepSeek reasoning effort")
        body["thinking"] = {"type": "disabled" if effort == "off" else "enabled"}
        if effort != "off":
            body["output_config"] = {"effort": effort}
    return body


class MessagesGateway(Gateway):
    def invoke(self, request):
        llm, timeout = self.config["llm"], self.config["timeout"]
        body = _request_body(
            request,
            llm,
            claude=self.config.get("claude_messages", False),
            default_model=self._base_config["llm"]["model_name"],
        )
        with self.lock:
            if self.audit["stopped"]:
                raise MessagesGatewayStopped("Trusted Messages gateway stopped")
            if not self.config.get("model_roles") and len(self.audit["records"]) >= self.config["max_calls"]:
                self.audit["budget_exhausted"] = True
                self.save()
                raise MessagesBudgetExhausted("Trusted Messages call limit reached")
            self.check_quota()
            record = dict(model=body["model"], usage=None, error="incomplete model request")
            self.annotate_role(record)
            self.audit["records"].append(record)
            self.save()
        status = None
        stage = "request"
        deadline = monotonic() + timeout
        try:
            parsed = urlsplit(llm["base_url"])
            endpoint = parsed.path.rstrip("/")
            if not endpoint.endswith("/v1"):
                endpoint = f"{endpoint}/v1"
            cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            connection = cls(parsed.hostname, parsed.port, timeout=timeout)
            try:
                connection.connect()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Messages request deadline reached")
                connection.sock.settimeout(remaining)
                connection.request(
                    "POST",
                    f"{endpoint}/messages",
                    json.dumps(body).encode(),
                    {
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                        "x-api-key": llm["api_key"],
                        "anthropic-version": "2023-06-01",
                    },
                )
                stage = "response_headers"
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Messages request deadline reached")
                connection.sock.settimeout(remaining)
                response = connection.getresponse()
                status = response.status
                if status != 200 or not response.getheader("Content-Type", "").startswith("text/event-stream"):
                    raise ValueError("Messages upstream rejected request")
                stage = "response_stream"
                raw, usage, finish = _read_stream(response, connection, deadline)
            finally:
                connection.close()
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
            with self.lock:
                kind = (
                    "timeout"
                    if isinstance(exc, TimeoutError)
                    else "http_protocol"
                    if isinstance(exc, http.client.HTTPException)
                    else "transport"
                    if isinstance(exc, OSError)
                    else "invalid_response"
                )
                record.update(
                    status_code=status,
                    error="Messages upstream transport or protocol failure",
                    error_stage=stage,
                    error_kind=kind,
                )
                detail = network_error_type(exc)
                if detail is not None:
                    record["network_error_type"] = detail
                self.audit["stopped"] = True
                self.save()
            return 502, b'{"error":{"message":"Trusted Messages gateway failed"}}'
        with self.lock:
            record.update(
                status_code=status,
                usage=_normalized_usage(usage),
                finish_reason=finish,
                error=None
                if finish in ("end_turn", "stop_sequence", "tool_use")
                else f"Messages generation stopped: {finish}",
            )
            if record["error"]:
                self.audit["stopped"] = True
            self.save()
        return 200, raw


def handler(gateway):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _handle_post(self):
            try:
                paths = (
                    ("/v1/messages", "/v1/messages?beta=true")
                    if gateway.config.get("claude_messages", False)
                    else ("/v1/messages",)
                )
                path, role = gateway.model_route(self.path, self.headers.get("X-Corsi-Model-Role"))
                if path not in paths or self.headers.get("Transfer-Encoding"):
                    raise ValueError("Only /v1/messages is permitted")
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= LIMIT:
                    raise ValueError("Invalid Messages request size")
                request = json.loads(self.rfile.read(size))
                status, raw = gateway.invoke_role(role, request)
            except QuotaExceeded as exc:
                status, raw = exc.response()
            except MessagesBudgetExhausted as error:
                gateway.reject(str(error))
                status, raw = 403, b'{"error":{"message":"Trusted Messages call limit reached"}}'
            except MessagesGatewayStopped:
                status, raw = 502, b'{"error":{"message":"Trusted Messages gateway stopped"}}'
            except (ValueError, TypeError):
                gateway.reject("Messages request violated gateway policy")
                status, raw = (403, b'{"error":{"message":"Trusted Messages policy rejected request"}}')
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

        do_POST = _handle_post

    return Handler


def main():
    config = json.loads(os.environ.pop("CORSI_GATEWAY_CONFIG"))
    gateway = MessagesGateway(config, "/tmp/corsi-gateway-audit.json")
    with ThreadingHTTPServer(("model-egress", 8080), handler(gateway)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
