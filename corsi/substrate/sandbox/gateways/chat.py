# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone per-task model gateway, executed outside the candidate container.

No CONNECT tunnel, arbitrary upstream path, credentials or audit write access is
exposed to the candidate. The controller retrieves the audit through Docker.
"""

import hashlib
import hmac
import http.client
import json
import os
import posixpath
import re
import signal
import socket
import ssl
import sys
import threading
import time
from contextvars import ContextVar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

LIMIT = 8 * 1024 * 1024


def network_error_type(error):
    # Fixed labels keep exception messages, URLs and partial response bytes out
    # of the audit, even for errors with arbitrary provider-supplied text.
    for exception, label in (
        (socket.gaierror, "dns"),
        (ssl.SSLCertVerificationError, "tls_certificate"),
        (ssl.SSLError, "tls"),
        (http.client.RemoteDisconnected, "remote_disconnect"),
        (http.client.IncompleteRead, "incomplete_read"),
        (ConnectionRefusedError, "connection_refused"),
        (ConnectionResetError, "connection_reset"),
        (BrokenPipeError, "broken_pipe"),
        (TimeoutError, "timeout"),
        (OSError, "os_error"),
    ):
        if isinstance(error, exception):
            return label
    return None


class QuotaExceeded(ValueError):
    """The trusted gateway declined a request before upstream dispatch."""

    def __init__(self, *, role=None):
        super().__init__("Model role call budget exhausted" if role else "Model call budget exhausted")
        self.role = role
        self.reason = "model_role_call_budget" if role else "model_call_budget"

    def response(self):
        error = dict(message=str(self), type=self.reason)
        if self.role is not None:
            error["model_role"] = self.role
        return 429, json.dumps(dict(error=error)).encode()


def request_message_audit(messages, tools=None):
    """Standalone equivalent of the C prompt guard's role/content summary.

    The Gateway is uploaded and executed as one stdlib-only file. Keep this
    canonical format in parity tests with the guard, without importing Corsi.
    """
    normalized = []
    for message in messages:
        if isinstance(message, dict):
            normalized.append(dict(role=message.get("role"), content=message.get("content")))
        else:
            normalized.append(dict(role=getattr(message, "role", None), content=getattr(message, "content", None)))

    def digest(value):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(value.encode("ascii")).hexdigest()

    systems = [row["content"] for row in normalized if row["role"] == "system"]
    single_text_system = len(systems) == 1 and isinstance(systems[0], str)
    return dict(
        schema_version=1,
        canonicalization="role-content-json-ascii-v1",
        messages_sha256=digest(normalized),
        system_sha256=hashlib.sha256(systems[0].encode("utf-8")).hexdigest() if single_text_system else digest(systems),
        system_digest_kind="single-system-text-utf8-v1" if single_text_system else "system-list-json-ascii-v1",
        system_characters=sum(len(value) for value in systems if isinstance(value, str)),
        system_count=len(systems),
        message_count=len(normalized),
        message_roles=[
            row["role"]
            if row["role"] in ("system", "user", "assistant", "tool", "developer", "function")
            else "invalid"
            for row in normalized
        ],
        message_characters=[len(row["content"]) if isinstance(row["content"], str) else None for row in normalized],
        tool_count=len(tools) if isinstance(tools, list) else 0,
    )


def valid_usage(usage):
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    return (
        isinstance(usage, dict)
        and all(type(usage.get(k)) is int and usage[k] >= 0 for k in keys)
        and usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    )


def system_behavior_digest(messages):
    """Remove per-task Jiuwen workspace identities from the system message."""
    systems = [
        message.get("content") for message in messages if isinstance(message, dict) and message.get("role") == "system"
    ]
    if len(systems) != 1 or not isinstance(systems[0], str):
        return None
    content = re.sub(r"/tmp/corsi-[\w-]+-[a-z0-9_]{8}(?=/)", "/tmp/corsi-task", systems[0])
    content = re.sub(r"(/(?:runs|workspace)/)jw_[0-9a-f]{8}(?=/)", r"\1jw_task", content)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def read_chat_stream(response, timeout, observe_usage=None, observe_chunk=None):
    """Collect one completion; a truncated stream is never a successful reply."""
    message, tools, finish, usage = dict(role="assistant", content=""), {}, None, None
    metadata, event, total, collected = {}, [], 0, 0
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Model stream deadline exceeded")
        response_socket = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if response_socket is not None:
            response_socket.settimeout(remaining)
        line = response.readline(LIMIT + 1)
        total += len(line)
        if len(line) > LIMIT or total > 8 * LIMIT:
            raise ValueError("Model stream exceeds delivery limit")
        if not line:
            raise ValueError("Model stream ended without a terminal marker")
        line = line.rstrip(b"\r\n")
        if line:
            if line.startswith(b"data:"):
                event.append(line[5:].lstrip())
            continue
        if not event:
            continue
        data, event = b"\n".join(event), []
        if data == b"[DONE]":
            if finish is None:
                raise ValueError("Model stream lacks a finish reason")
            if tools:
                if sorted(tools) != list(range(len(tools))):
                    raise ValueError("Invalid tool call indices")
                message["tool_calls"] = [tools[i] for i in sorted(tools)]
            return dict(
                metadata,
                object="chat.completion",
                choices=[dict(index=0, message=message, finish_reason=finish)],
                usage=usage,
            )
        chunk = json.loads(data)
        if not isinstance(chunk, dict) or chunk.get("error"):
            raise ValueError("Model stream reported an error")
        for key in ("id", "model", "created"):
            if key in chunk:
                metadata[key] = chunk[key]
        choices = chunk.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("Only one streamed completion is allowed")
        forwarded = []
        for choice in choices:
            if not isinstance(choice, dict) or choice.get("index") != 0:
                raise ValueError("Only one streamed completion is allowed")
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict) or set(delta) - {
                "role",
                "content",
                "reasoning_content",
                "refusal",
                "tool_calls",
            }:
                raise ValueError("Unsupported streamed message fields")
            if delta.get("role") not in (None, "assistant"):
                raise ValueError("Invalid streamed message role")
            safe_delta = {}
            for key in ("content", "reasoning_content", "refusal"):
                if delta.get(key) is not None:
                    if not isinstance(delta[key], str):
                        raise ValueError("Invalid streamed message field")
                    message[key] = message.get(key, "") + delta[key]
                    collected += len(delta[key].encode())
                    safe_delta[key] = delta[key]
            fragments = delta.get("tool_calls") or []
            if not isinstance(fragments, list):
                raise ValueError("Invalid streamed tool calls")
            safe_tools = []
            for tool in fragments:
                if not isinstance(tool, dict) or set(tool) - {"index", "id", "type", "function"}:
                    raise ValueError("Invalid streamed tool call")
                index = tool.get("index")
                if type(index) is not int or index < 0:
                    raise ValueError("Invalid streamed tool call")
                function = tool.get("function") or {}
                fields_error = "Invalid streamed tool call fields"
                if not isinstance(function, dict) or set(function) - {"name", "arguments"}:
                    raise ValueError(fields_error)
                tool_id = tool.get("id")
                if tool.get("type") not in (None, "function") or (tool_id is not None and not isinstance(tool_id, str)):
                    raise ValueError(fields_error)
                for value in function.values():
                    if value is not None and not isinstance(value, str):
                        raise ValueError(fields_error)
                row = tools.setdefault(index, dict(id="", type="function", function=dict(name="", arguments="")))
                if tool.get("id"):
                    row["id"] += tool["id"]
                    collected += len(tool["id"].encode())
                for key in ("name", "arguments"):
                    if function.get(key):
                        row["function"][key] += function[key]
                        collected += len(function[key].encode())
                safe_tools.append(
                    dict(
                        index=index,
                        **{key: tool[key] for key in ("id", "type") if tool.get(key) is not None},
                        function={key: value for key, value in function.items() if value is not None},
                    )
                )
            if safe_tools:
                safe_delta["tool_calls"] = safe_tools
            if choice.get("finish_reason") is not None:
                if finish is not None and finish != choice["finish_reason"]:
                    raise ValueError("Conflicting model finish reasons")
                finish = choice["finish_reason"]
            if collected > LIMIT:
                raise ValueError("Model completion exceeds delivery limit")
            if safe_delta:
                forwarded.append(dict(index=0, delta=safe_delta, finish_reason=None))
        if forwarded and observe_chunk is not None:
            # Finish/usage are withheld until the complete upstream terminal is
            # verified. Role-only and heartbeat events do not invent a token.
            observe_chunk(dict(metadata, object="chat.completion.chunk", choices=forwarded))
        # A cumulative counter before finish is not a final billing receipt.
        if finish is not None and chunk.get("usage") is not None:
            usage = chunk["usage"]
            if observe_usage is not None:
                observe_usage(usage)


class Gateway:
    def __init__(self, config, audit_path, *, audit_output=None):
        self.audit_output = audit_output
        self._base_config = config
        self._role_config = ContextVar("gateway_model_role", default=None)
        self.audit_path = Path(audit_path) if audit_path is not None else None
        self.lock = threading.RLock()
        self.request_lock = threading.Lock()
        self.idle = threading.Event()
        self.idle.set()
        self.connections = set()
        self.response_sockets = set()
        self._stop_event = threading.Event()
        self.finalized = False
        self.audit = dict(records=[], violations=[], stopped=False, max_calls=config["max_calls"])
        self._session_prefixes = {}
        self.save()

    @property
    def closing(self):
        return self._stop_event.is_set()

    @property
    def config(self):
        return self._role_config.get() or self._base_config

    @staticmethod
    def model_route(path, header):
        if not path.startswith("/roles/"):
            return path, header
        role, separator, subpath = path.removeprefix("/roles/").partition("/")
        if not separator or not role or header not in (None, role):
            raise ValueError("Invalid model role route")
        return "/" + subpath, role

    def invoke_role(self, role, request, **options):
        if role is None:
            return self.invoke(request, **options)
        selected = self._base_config.get("model_roles", {}).get(role)
        if selected is None:
            raise ValueError("Model role is not allowed")
        llm = dict(self._base_config["llm"])
        if "upstream" in selected:
            upstream = self._base_config["role_upstreams"][selected["upstream"]]
            limit = llm["max_tokens"]
            llm.update(upstream)
            llm["max_tokens"] = min(limit, upstream["max_tokens"]) if limit is not None else upstream["max_tokens"]
        llm.update({key: selected[key] for key in ("reasoning_effort", "max_tokens", "temperature") if key in selected})
        effective = dict(
            self._base_config,
            llm=llm,
            model_role=role,
            timeout=selected.get("model_request_timeout", self._base_config["timeout"]),
        )
        token = self._role_config.set(effective)
        try:
            return self.invoke(request, **options)
        finally:
            self._role_config.reset(token)

    def check_quota(self):
        # Callers hold the gateway lock until the request is reserved in the audit.
        exhausted = len(self.audit["records"]) >= self._base_config["max_calls"]
        if exhausted:
            self.audit["budget_exhausted"] = True
            if self._base_config.get("model_roles"):
                role = self.config.get("model_role", "default")
                rejections = self.audit.setdefault("task_budget_rejections", {})
                rejections[role] = rejections.get(role, 0) + 1
                self.save()
                raise QuotaExceeded()
            self.save()
        if exhausted or self.closing or self.audit["stopped"]:
            raise ValueError("Trusted model request budget exhausted or gateway stopped")

        role = self.config.get("model_role")
        limit = self.config.get("model_roles", {}).get(role, {}).get("max_calls")
        if limit is not None and sum(row.get("model_role") == role for row in self.audit["records"]) >= limit:
            rejection = QuotaExceeded(role=role)
            by_role = self.audit.setdefault("role_budget_rejections", {})
            entry = by_role.setdefault(role, dict(reason=rejection.reason, count=0))
            entry["count"] += 1
            self.save()
            raise rejection

    def annotate_role(self, record):
        role = self.config.get("model_role")
        if role is not None or self._base_config.get("model_roles"):
            record["model_role"] = role or "default"
            if self._base_config.get("binding"):
                record["gateway_binding"] = self._base_config["binding"]
            record["request_policy"] = dict(
                model_request_timeout=self.config["timeout"],
                max_tokens=self.config["llm"]["max_tokens"],
                reasoning_effort=self.config["llm"].get("reasoning_effort"),
            )
            if "temperature" in self.config["llm"]:
                record["request_policy"]["temperature"] = self.config["llm"]["temperature"]
            upstream = self._base_config.get("model_roles", {}).get(role, {}).get("upstream")
            if upstream is not None:
                record["request_policy"]["upstream"] = upstream

    def save(self):
        with self.lock:
            if self.finalized:
                return
            if self.audit_path is None:
                return
            temporary = self.audit_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.audit), encoding="utf-8")
            temporary.replace(self.audit_path)
            if os.environ.get("CORSI_GATEWAY_AUDIT_STDOUT") == "1":
                output = sys.stdout if self.audit_output is None else self.audit_output
                output.write(json.dumps({"corsi_gateway_audit": self.audit}) + "\n")
                output.flush()

    def reject(self, reason):
        with self.lock:
            if self.closing:
                return
            if len(self.audit["violations"]) < 20:
                self.audit["violations"].append(reason)
            self.audit["stopped"] = True
            self.save()

    def stop_dispatch(self):
        with self.lock:
            self._stop_event.set()

    def settle(self, timeout):
        """Stop new dispatch and freeze audit after bounded in-flight billing."""
        self.stop_dispatch()
        complete = self.idle.wait(max(0, timeout))
        with self.lock:
            # Detach final records from request threads before their sockets are
            # closed. Late callbacks cannot mutate the caller's frozen audit.
            self.audit["records"] = [dict(record) for record in self.audit["records"]]
            pending = [row for row in self.audit["records"] if row.get("error") == "incomplete model request"]
            for row in pending:
                row.update(
                    error="Model request unsettled after Worker exit",
                    error_kind="unsettled",
                    error_stage="worker_exit",
                )
            self.audit.update(settlement_complete=complete and not pending, settlement_pending=len(pending))
            if pending:
                self.audit["stopped"] = True
            self.save()
            self.finalized = True
            connections = tuple(self.connections)
            response_sockets = tuple(self.response_sockets)
        for response_socket in response_sockets:
            try:
                response_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for connection in connections:
            try:
                if connection.sock is not None:
                    connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        return self.audit

    def _record_rl_turn(self, session_id: str | None, model_name: str, value: dict) -> dict:
        """Extract lossless token_ids/logprobs, verify cross-turn tok_prefix, and sanitize response."""
        sanitized = json.loads(json.dumps(value))
        prompt_ids = sanitized.pop("prompt_token_ids", None)
        choices = sanitized.get("choices")
        comp_ids = None
        comp_logprobs = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            first = choices[0]
            if prompt_ids is None:
                prompt_ids = first.pop("prompt_token_ids", None)
            else:
                first.pop("prompt_token_ids", None)
            comp_ids = first.pop("token_ids", None)
            raw_lp = first.get("logprobs")
            if isinstance(raw_lp, dict) and isinstance(raw_lp.get("content"), list):
                extracted_lp = [
                    item.get("logprob")
                    for item in raw_lp["content"]
                    if isinstance(item, dict) and isinstance(item.get("logprob"), (int, float))
                ]
                if extracted_lp:
                    comp_logprobs = extracted_lp
            elif isinstance(raw_lp, list):
                comp_logprobs = [x for x in raw_lp if isinstance(x, (int, float))]

        valid_prompt = isinstance(prompt_ids, list) and all(type(t) is int for t in prompt_ids)
        valid_comp = isinstance(comp_ids, list) and all(type(t) is int for t in comp_ids)
        sid = session_id or "default"
        prev_full = self._session_prefixes.get(sid)
        prefix_ok = True
        if valid_prompt and prev_full is not None:
            prefix_ok = len(prompt_ids) >= len(prev_full) and prompt_ids[: len(prev_full)] == prev_full
        if valid_prompt and valid_comp:
            self._session_prefixes[sid] = list(prompt_ids) + list(comp_ids)

        trajectories = self.audit.setdefault("rl_trajectories", [])
        turn_index = sum(1 for row in trajectories if row.get("session_id") == sid)
        trajectories.append(
            dict(
                session_id=sid,
                turn_index=turn_index,
                model=model_name,
                prompt_token_ids=prompt_ids if valid_prompt else None,
                completion_token_ids=comp_ids if valid_comp else None,
                completion_logprobs=comp_logprobs,
                prefix_continuity_valid=prefix_ok,
                complete_tokens=bool(valid_prompt and valid_comp),
            )
        )
        return sanitized

    def _generation_limit_retry(self, request):
        """Recognize a streaming retry after the provider settled the final request."""
        records = self.audit["records"]
        if not self.audit["stopped"] or self.closing or self.audit["violations"]:
            return False
        if not self.config.get("downstream_sse") or self.config.get("role") or self._base_config.get("model_roles"):
            return False
        if not 0 < len(records) < self._base_config["max_calls"]:
            return False
        if not isinstance(request, dict) or request.get("stream") is not True:
            return False
        last = records[-1]
        finish = last.get("finish_reason")
        return (
            finish in ("length", "max_output_tokens")
            and last.get("status_code") == 200
            and valid_usage(last.get("usage"))
            and last.get("error") == f"Model generation did not complete: {finish}"
        )

    def invoke(self, request, *, start_stream=None, observe_chunk=None, session_id=None):
        with self.request_lock:
            with self.lock:
                # Keep the gateway closed without turning an SDK retry into a policy violation.
                if self._generation_limit_retry(request):
                    return 400, b'{"error":{"message":"Model output limit reached","type":"generation_limit"}}'
                self.check_quota()
            options = dict(start_stream=start_stream, observe_chunk=observe_chunk)
            if session_id is not None:
                options["session_id"] = session_id
            return self._invoke(request, **options)

    def _invoke(self, request, *, start_stream, observe_chunk, session_id=None):
        # All physical attempts of one chat completion share the role's timeout.
        deadline = time.monotonic() + self.config["timeout"]
        options = dict(start_stream=start_stream, observe_chunk=observe_chunk, session_id=session_id)
        result = self._attempt(request, deadline, **options)
        for delay in self.config.get("rate_limit_backoff", ()):
            if result[0] != 429:
                break
            with self.lock:
                records = self.audit["records"]
                if self.closing or not records or not records[-1].get("retryable_rate_limit"):
                    break
                if self.audit["stopped"] or len(records) >= self._base_config["max_calls"]:
                    break
            # Preserve the original rejection if no retry can fit. Settlement
            # must be able to wake this wait without acquiring request_lock.
            if delay >= deadline - time.monotonic() or self._stop_event.wait(delay):
                break
            with self.lock:
                if self.closing or time.monotonic() >= deadline:
                    break
                self.check_quota()
            result = self._attempt(request, deadline, **options)
        return result

    def _attempt(self, request, deadline, *, start_stream, observe_chunk, session_id):
        with self.lock:
            if self.closing:
                raise ValueError("Trusted model request budget exhausted or gateway stopped")
            # Candidate controls task messages and tool interfaces, never routing,
            # model identity, output budget, reasoning mode or multiplicity.
            allowed = {
                "messages",
                "tools",
                "tool_choice",
                "parallel_tool_calls",
                "temperature",
                "top_p",
                "stop",
                "response_format",
                "seed",
                "presence_penalty",
                "frequency_penalty",
            }
            if not isinstance(request, dict) or not isinstance(request.get("messages"), list):
                raise ValueError("Invalid chat request")
            native_controls = {"thinking", "enable_thinking", "reasoning"}
            if (
                set(request)
                - allowed
                - native_controls
                - {
                    "model",
                    "max_tokens",
                    "max_completion_tokens",
                    "reasoning_effort",
                    "stream",
                    "stream_options",
                    "n",
                }
            ):
                raise ValueError("Unsupported model request fields")
            for key in native_controls & request.keys():
                value = request[key]
                valid = (
                    value is False
                    if key == "enable_thinking"
                    else isinstance(value, dict) and value == {"type": "disabled"}
                    if key == "thinking"
                    else isinstance(value, dict) and set(value) == {"enabled"} and value["enabled"] is False
                )
                if not self.config.get("downstream_sse") or not valid:
                    raise ValueError("Unsupported native probe control")
                # Pinned initialization probes send these vendor spellings.
                # Recognize only their exact disabled forms and discard them;
                # the trusted reasoning policy still controls the real request.
            downstream = request.get("stream", False)
            if not isinstance(downstream, bool) or request.get("n", 1) != 1 or isinstance(request.get("n"), bool):
                raise ValueError("Invalid stream or multiple completion request")
            if downstream and not self.config.get("downstream_sse", False):
                raise ValueError("Downstream streaming is disabled")
            if "stream_options" in request:
                options = request["stream_options"]
                stream_error = "Only stream_options.include_usage=true is permitted"
                if not downstream or not isinstance(options, dict):
                    raise ValueError(stream_error)
                if options.keys() != {"include_usage"} or options["include_usage"] is not True:
                    raise ValueError(stream_error)
            body = {key: value for key, value in request.items() if key in allowed}
            body.update(
                model=self.config["llm"]["model_name"],
                max_tokens=self.config["llm"]["max_tokens"],
                stream=False,
            )
            options = self.config["llm"].get("extra_body") or {}
            body.update(options)
            if "temperature" in self.config["llm"]:
                body["temperature"] = self.config["llm"]["temperature"]
            if body["max_tokens"] is None:
                del body["max_tokens"]
            if self.config.get("upstream_stream"):
                body.update(stream=True, stream_options=dict(include_usage=True))
            if "reasoning_effort" in self.config["llm"]:
                body["reasoning_effort"] = self.config["llm"]["reasoning_effort"]
            capture_rl = self.config.get("capture_rl_trajectories", False)
            if capture_rl:
                if downstream or body["stream"]:
                    raise ValueError("RL trajectory capture requires JSON completions")
                body.update(return_token_ids=True, logprobs=True)
            observed = request_message_audit(body["messages"], body.get("tools"))
            if not self.audit["records"]:
                observed["system_behavior_sha256"] = system_behavior_digest(body["messages"])
            observed.update(max_tokens=body.get("max_tokens"), stream=body["stream"])
            if "reasoning_effort" in body:
                observed["reasoning_effort"] = body["reasoning_effort"]
            record = dict(
                model=body["model"],
                usage=None,
                error="incomplete model request",
                request_audit=observed,
            )
            if self.config.get("role"):
                record["role"] = self.config["role"]
            if self.config.get("debug_llm_io"):
                record["debug_request"] = body
            self.annotate_role(record)
            self.audit["records"].append(record)
            self.idle.clear()
            self.save()
        # Serial requests preserve reservation/count ordering, while settlement
        # can observe active requests without waiting on the network lock.
        started, phase, connection, response_socket = time.monotonic(), "request", None, None
        try:
            parsed = urlsplit(self.config["llm"]["base_url"])
            hostname = parsed.hostname
            if not hostname or parsed.scheme not in ("http", "https"):
                raise ValueError("Expected an HTTP model endpoint with a hostname")
            cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Model request deadline exceeded before connection")
            connection = cls(hostname, parsed.port, timeout=remaining)
            path = posixpath.join(parsed.path.rstrip("/") or "/", "chat/completions")
            # Bind the audit to the selected route without retaining credentials,
            # query strings or the raw provider URL in the task archive.
            host = f"[{hostname}]" if ":" in hostname else hostname
            authority = host if parsed.port is None else f"{host}:{parsed.port}"
            endpoint = f"{parsed.scheme}://{authority}{path}"
            # Connect explicitly below, then never let request()/send() reopen a
            # socket closed by settlement after the last dispatch guard. The
            # standard HTTPConnection default otherwise silently reconnects.
            connection.auto_open = False
            with self.lock:
                if self.closing:
                    raise TimeoutError("Worker stopped before model dispatch")
                observed["upstream_endpoint_sha256"] = hashlib.sha256(endpoint.encode()).hexdigest()
                self.connections.add(connection)
            try:
                if hasattr(connection, "connect"):
                    connection.connect()
                with self.lock:
                    if self.closing or time.monotonic() >= deadline:
                        raise TimeoutError("Worker stopped before model dispatch")
                if getattr(connection, "sock", None) is not None:
                    connection.sock.settimeout(max(0.001, deadline - time.monotonic()))
                connection.request(
                    "POST",
                    path,
                    json.dumps(body).encode(),
                    {
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + self.config["llm"]["api_key"],
                    },
                )
                phase = "response_headers"
                if getattr(connection, "sock", None) is not None:
                    connection.sock.settimeout(max(0.001, deadline - time.monotonic()))
                response = connection.getresponse()
                response_socket = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
                if response_socket is not None:
                    with self.lock:
                        self.response_sockets.add(response_socket)
                status = response.status
                record["status_code"] = status
                self.save()
                phase = "response_body"
                if (
                    status == 200
                    and self.config.get("upstream_stream")
                    and "text/event-stream" in response.getheader("Content-Type", "")
                ):
                    phase = "response_stream"
                    record["response_mode"] = "sse"
                    self.save()

                    def observe_usage(usage):
                        record["usage"] = usage if valid_usage(usage) else None
                        self.save()

                    if downstream and start_stream is not None:
                        start_stream()
                    value = read_chat_stream(
                        response,
                        max(0, deadline - time.monotonic()),
                        observe_usage,
                        observe_chunk if downstream else None,
                    )
                    raw = json.dumps(value).encode()
                else:
                    if response_socket is not None:
                        response_socket.settimeout(max(0.001, deadline - time.monotonic()))
                    raw = response.read(LIMIT + 1)
                    record["response_mode"] = "json"
                record["response_bytes"] = len(raw)
            finally:
                connection.close()
            if len(raw) > LIMIT:
                raise ValueError("Model response exceeds bound")
            phase = "response_json"
            if status != 200:
                try:
                    failure = json.loads(raw)
                except ValueError:
                    failure = {}
                if not isinstance(failure, dict):
                    failure = {}
                observed = failure.get("usage")
                record["usage"] = observed if valid_usage(observed) else None
                details = failure.get("error")
                if isinstance(details, dict) and details.get("code") in (
                    "content_filter",
                    "content_policy_violation",
                ):
                    record["error_code"] = details["code"]
                record.update(
                    error="Model HTTP " + str(status),
                    elapsed_ms=round((time.monotonic() - started) * 1000, 3),
                )
                # Retry only before streaming. Each attempt reserves quota.
                usage_valid = observed is None or record["usage"] is not None
                retry_enabled = self.config.get("allow_rate_limit_retry") and not record.get("error_code")
                if status == 429 and retry_enabled and usage_valid:
                    record["retryable_rate_limit"] = True
                else:
                    self.audit["stopped"] = True
                self.save()
                return (
                    status,
                    b'{"error":{"message":"Upstream model request failed","type":"gateway_error"}}',
                )
            if record["response_mode"] == "json":
                value = json.loads(raw)
            phase = "response_validation"
            usage = value.get("usage", {})
            valid = valid_usage(usage)
            record["usage"] = usage if valid else None
            warn_unknown = self.config.get("warn_unknown_usage", False)
            if not valid and warn_unknown:
                record["warning"] = "usage_unknown"
            choices = value.get("choices", [])
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                raise ValueError("Only one model completion is allowed")
            finish = choices[0].get("finish_reason")
            record["finish_reason"] = finish
            message = choices[0].get("message")
            consistent = (
                isinstance(message, dict)
                and message.get("function_call") is None
                and bool(message.get("tool_calls")) == (finish == "tool_calls")
            )
            if self.config.get("debug_llm_io"):
                record["debug_response"] = value
            record["error"] = (
                "Missing provider usage"
                if not valid and not warn_unknown
                else "Model generation did not complete: " + str(finish)
                if finish not in ("stop", "tool_calls")
                else None
            )
            if self.config.get("role"):
                record["terminal_usage"] = valid and (
                    (finish in ("stop", "tool_calls") and consistent) or finish in ("length", "content_filter")
                )
                if finish in ("stop", "tool_calls") and not consistent:
                    record["error"] = "Model finish reason contradicts completion"
            if capture_rl and not record["error"]:
                with self.lock:
                    if not self.finalized:
                        value = self._record_rl_turn(session_id, body["model"], value)
                        raw = json.dumps(value).encode()
            if record["error"]:
                self.audit["stopped"] = True
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            self.save()
            if (downstream or self.config.get("role")) and record["error"]:
                return (
                    502,
                    b'{"error":{"message":"Incomplete model response","type":"gateway_error"}}',
                )
            if downstream and record["response_mode"] == "json":
                # Reuse the same checked delta collector for JSON fallback;
                # unknown message fields never become unchecked SSE output.
                delta = choices[0].get("message")
                if not isinstance(delta, dict):
                    raise ValueError("Invalid completion message")
                delta = dict(delta)
                if delta.get("provider_specific_fields") in ({}, {"refusal": None}):
                    del delta["provider_specific_fields"]
                if delta.get("tool_calls"):
                    delta["tool_calls"] = [dict(tool, index=index) for index, tool in enumerate(delta["tool_calls"])]
                chunk = dict(
                    {key: value[key] for key in ("id", "model", "created") if key in value},
                    choices=[dict(index=0, delta=delta, finish_reason=finish)],
                    usage=usage,
                )
                from io import BytesIO

                fallback = BytesIO(b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n")
                observed = []
                read_chat_stream(fallback, max(0.001, deadline - time.monotonic()), observe_chunk=observed.append)
                if start_stream is not None:
                    start_stream()
                if observe_chunk is not None:
                    for chunk in observed:
                        observe_chunk(chunk)
            return status, raw
        except Exception as exc:
            record["error"] = "Model transport/protocol failure"
            record["error_stage"] = phase
            record["error_kind"] = (
                "timeout"
                if isinstance(exc, TimeoutError)
                else "invalid_json"
                if isinstance(exc, json.JSONDecodeError)
                else "http_protocol"
                if isinstance(exc, http.client.HTTPException)
                else "transport"
                if isinstance(exc, OSError)
                else "invalid_response"
                if isinstance(exc, (ValueError, TypeError, AttributeError))
                else "unexpected"
            )
            detail = network_error_type(exc)
            if detail is not None:
                record["network_error_type"] = detail
            if isinstance(exc, OSError) and type(exc.errno) is int:
                record["network_errno"] = exc.errno
            record["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
            # LiteAgent retries inside the same native turn. Keep the physical
            # reservation and any observed usage even when the turn continues.
            retryable = (
                self.config.get("retry_upstream_timeout", False) and isinstance(exc, TimeoutError) and not downstream
            )
            if retryable:
                record["retryable_timeout"] = True
            else:
                self.audit["stopped"] = True
            self.save()
            return 502, b'{"error":{"message":"Model gateway failed","type":"gateway_error"}}'
        finally:
            with self.lock:
                if connection is not None:
                    self.connections.discard(connection)
                if response_socket is not None:
                    self.response_sockets.discard(response_socket)
                self.idle.set()


def handler(gateway, token=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _handle_post(self):
            if token is not None and not hmac.compare_digest(
                self.headers.get("Authorization", "").encode(),
                ("Bearer " + token).encode(),
            ):
                self.send_error(403)
                return
            streaming, disconnected = False, False
            write_deadline = time.monotonic() + gateway.config["timeout"]
            self.connection.settimeout(gateway.config["timeout"])

            def write(data):
                nonlocal disconnected
                if disconnected:
                    return
                try:
                    remaining = write_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Downstream stream deadline exceeded")
                    self.connection.settimeout(min(remaining, 1))
                    self.wfile.write(data)
                    self.wfile.flush()
                except OSError:
                    # Keep reading the one already dispatched upstream request
                    # for its billing receipt; never retry a downstream write.
                    disconnected = True

            def start_stream():
                nonlocal streaming, disconnected
                if streaming:
                    return
                streaming = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    disconnected = True
                self.close_connection = True

            def observe_chunk(chunk):
                write(b"data: " + json.dumps(chunk).encode() + b"\n\n")

            try:
                session_id = None
                path, role = Gateway.model_route(self.path, self.headers.get("X-Corsi-Model-Role"))
                if gateway.config.get("capture_rl_trajectories") and path.startswith("/sessions/"):
                    _, _, session_id, suffix = path.split("/", 3)
                    if (
                        not session_id
                        or len(session_id) > 128
                        or not all(char.isascii() and (char.isalnum() or char in "_.-") for char in session_id)
                    ):
                        raise ValueError("Invalid trajectory session")
                    path = "/" + suffix
                if path != gateway.config.get(
                    "request_path", getattr(gateway, "request_path", "/v1/chat/completions")
                ) or self.headers.get("Transfer-Encoding"):
                    raise ValueError("Only chat completions are permitted")
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= LIMIT:
                    raise ValueError("Invalid model request size")
                data = json.loads(self.rfile.read(size))
                if role is not None and not gateway.config.get("model_roles"):
                    raise ValueError("Model role is not allowed")
                invoke = (
                    gateway.invoke if role is None else (lambda request, **kw: gateway.invoke_role(role, request, **kw))
                )
                if isinstance(data, dict) and data.get("stream") and gateway.config.get("downstream_sse"):
                    status, raw = invoke(data, start_stream=start_stream, observe_chunk=observe_chunk)
                else:
                    status, raw = invoke(data, session_id=session_id) if session_id is not None else invoke(data)
            except QuotaExceeded as exc:
                status, raw = exc.response()
            except (ValueError, TypeError):
                gateway.reject("Invalid request or trusted model budget exhausted")
                status, raw = (
                    403,
                    b'{"error":{"message":"Trusted model policy rejected request","type":"gateway_policy"}}',
                )
            except OSError:
                return
            if streaming:
                if status == 200 and hasattr(gateway, "terminal_events") and self.path.endswith("/responses"):
                    for event in gateway.terminal_events(raw):
                        observe_chunk(event)
                elif status == 200:
                    value = json.loads(raw)
                    terminal = dict(
                        {key: value[key] for key in ("id", "model", "created") if key in value},
                        object="chat.completion.chunk",
                        choices=[
                            dict(
                                index=0,
                                delta={},
                                finish_reason=value["choices"][0]["finish_reason"],
                            )
                        ],
                        usage=value["usage"],
                    )
                    observe_chunk(terminal)
                    write(b"data: [DONE]\n\n")
                else:
                    write(b"event: error\ndata: " + raw + b"\n\n")
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

        def _handle_connect(self):
            gateway.reject("CONNECT is forbidden")
            self.send_error(403)

        def _handle_get(self):
            self.send_error(403)

        do_POST = _handle_post
        do_CONNECT = _handle_connect
        do_GET = _handle_get

    return Handler


def serve(gateway, *, interface="model-egress", token="task-local-placeholder", server_type=ThreadingHTTPServer):
    from contextlib import nullcontext

    config = gateway.config
    routes = config.get("service_routes", [])
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    network = nullcontext()
    if routes:
        from corsi.substrate.sandbox.service_network import forward_services

        network = forward_services(interface, routes, min(config["timeout"], 60))
    signal.signal(signal.SIGTERM, stop)
    with (
        network,
        server_type(
            (interface, 8080),
            handler(gateway, token),
        ) as server,
    ):
        server.timeout = 0.2
        try:
            while not stopping:
                server.handle_request()
        finally:
            gateway.settle(1)


def main():
    config = json.loads(os.environ.pop("CORSI_GATEWAY_CONFIG"))
    serve(Gateway(config, "/tmp/corsi-gateway-audit.json"))


if __name__ == "__main__":
    main()
