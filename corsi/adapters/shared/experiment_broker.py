# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Broker service for Harness Tasks and their model gateways."""

import base64
import json
import logging
import os
import secrets
import threading
import time
from contextvars import ContextVar
from copy import deepcopy
from http.server import ThreadingHTTPServer
from pathlib import Path

from corsi.adapters.shared.task_workspace import (
    WORKSPACE_CAPABILITY,
    validate_workspace_harness,
    workspace_request,
)
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.sandbox.broker import Broker, BrokerUncertain, validate_request
from corsi.substrate.sandbox.docker_api import DockerAPI, DockerError
from corsi.substrate.sandbox.options import (
    ROLE_UPSTREAM_CAPABILITY,
    deployment_options,
    effective_model_options,
    model_timeout_limit,
    role_options,
    role_upstreams,
    validate_call_budget,
)
from corsi.substrate.sandbox.payload import (
    ARTIFACT_LIMIT_CAPABILITY,
    SETTLEMENT_SECONDS,
    TASK_REQUEST_NAME,
    TRANSPORT,
    decode_files,
)
from corsi.substrate.sandbox.service import handler
from corsi.substrate.sandbox.service_network import service_routes

RESPONSES_ENTRYPOINT = "corsi.substrate.sandbox.gateways.responses"
CHAT_ENTRYPOINT = "corsi.substrate.sandbox.gateways.chat"
MESSAGES_ENTRYPOINT = "corsi.substrate.sandbox.gateways.messages"
# Existing containers retain the entrypoint recorded when they were created.
RESPONSES_STOP_ENTRYPOINTS = (
    ("-m", RESPONSES_ENTRYPOINT),
    ("-m", CHAT_ENTRYPOINT),
    ("-m", "corsi.substrate.sandbox.responses_gateway"),
    ("-m", "corsi.substrate.sandbox.chat_gateway"),
    ("-m", "corsi.substrate.sandbox.liteagent_gateway"),
    ("-m", "corsi.substrate.sandbox.miniagent_gateway"),
    ("-m", "corsi.adapters.broker.responses_gateway"),
)
CAPABILITIES = (
    "jiuwenswarm_source_artifact",
    "jiuwenswarm_worker",
    WORKSPACE_CAPABILITY,
    "jiuwenswarm_sse",
    "physical_max_calls",
    "responses_sse",
    "responses_tool_policy",
    "codex_source_artifact",
    "dsh_source_artifact",
    "messages_sse",
    "pi_source_artifact",
    "pi_chat_sse",
    "claude_messages",
    "independent_liteagent_call_budget",
    "native_worker_v1",
    "liteagent_workspace_worker",
    "liteagent_task_gateway",
    "native_session_v1",
    "task_resources_v1",
    "model_role_policy_v1",
    ROLE_UPSTREAM_CAPABILITY,
    "execution_artifacts_v1",
    ARTIFACT_LIMIT_CAPABILITY,
    "worker_history_v1",
    "external_tasks_v1",
    "candidate_worker_v1",
    "sandbox_hook_v1",
)
GATEWAY_BOOTSTRAP = """from importlib.util import find_spec
from runpy import run_module
import sys

for module in MODULES:
    try:
        spec = find_spec(module)
    except ModuleNotFoundError as error:
        if not error.name or not module.startswith(error.name + "."):
            raise
        spec = None
    if spec is not None:
        run_module(module, run_name="__main__", alter_sys=True)
        break
else:
    if len(sys.argv) != 3:
        raise ImportError("No compatible Harness model gateway in the image")
    exec(compile(sys.argv[2], "<chat gateway>", "exec"))
"""
GATEWAY_MARKER = "corsi-gateway:"
GATEWAY_PYTHON = ["/opt/corsi-env/bin/python", "-B", "-u", "-c"]


def gateway_entrypoint(wire_api):
    modules = {
        "responses": (
            RESPONSES_ENTRYPOINT,
            "corsi.substrate.sandbox.responses_gateway",
            "corsi.adapters.broker.responses_gateway",
        ),
        "messages": (MESSAGES_ENTRYPOINT, "corsi.substrate.sandbox.messages_gateway"),
    }.get(wire_api, (CHAT_ENTRYPOINT,))
    marker = GATEWAY_MARKER + (wire_api if wire_api in ("responses", "messages") else "chat")
    startup = f"MODULES = {modules!r}\n" + GATEWAY_BOOTSTRAP
    return [*GATEWAY_PYTHON, startup, marker]


def broker_gateway_entrypoint(wire_api, chat_code):
    """Use the Broker's role-aware gateway even with existing Task images."""
    if wire_api not in ("responses", "messages"):
        return [*GATEWAY_PYTHON, "import sys; exec(sys.argv[2])", GATEWAY_MARKER + "chat", chat_code]
    chat_module = "corsi.substrate.sandbox.gateways.chat"
    upstream = Path(__file__).parent / "gateways" / f"{wire_api}.py"
    script = (
        "import sys, types\n"
        f"module = types.ModuleType({chat_module!r})\n"
        "sys.modules[module.__name__] = module\n"
        "exec(sys.argv[2], module.__dict__)\n"
        "exec(sys.argv[3])"
    )
    return [*GATEWAY_PYTHON, script, GATEWAY_MARKER + wire_api, chat_code, upstream.read_text()]


_policy = ContextVar("corsi_gateway_policy", default=None)
_services = ContextVar("corsi_task_service_config", default=None)


class GatewayEngine(DockerAPI):
    def __init__(self, engine=None):
        self.delegate = engine if engine is not None else DockerAPI()

    def stream(self, path, **kwargs):
        return self.delegate.stream(path, **kwargs)

    def request(self, method, path, body=None, **kwargs):
        creating_container = method == "POST" and path.startswith("/containers/create?")
        if creating_container and body.get("Labels", {}).get("corsi.role") == "gateway":
            body = deepcopy(body)
            policy = _policy.get() or {}
            wire_api = policy.get("wire_api")
            if policy.get("model_roles"):
                command = broker_gateway_entrypoint(wire_api, body["Entrypoint"][-1])
            else:
                command = gateway_entrypoint(wire_api)
            if not policy.get("model_roles") and wire_api not in ("responses", "messages"):
                # The base Broker supplies the standalone Chat implementation.
                command.append(body["Entrypoint"][-1])
            body["Entrypoint"] = command
            if _policy.get() is not None:
                body["Env"] = [v for v in body["Env"] if not v.startswith("CORSI_GATEWAY_CONFIG=")]
                body["Env"].append("CORSI_GATEWAY_CONFIG=" + json.dumps(policy))
        services = _services.get()
        roles = (_policy.get() or {}).get("model_roles")
        has_task_settings = bool(services) or bool(roles)
        if has_task_settings and creating_container and body.get("Labels", {}).get("corsi.role") == "task":
            body = deepcopy(body)
            if services:
                body["Env"].append("CORSI_TASK_SERVICES=" + json.dumps(services))
            if roles:
                body["Env"].append("CORSI_TASK_MODEL_ROLES=" + json.dumps(sorted(roles)))
        return self.delegate.request(method, path, body, **kwargs)


def encoded_audit(audit):
    return {"corsi-gateway-audit.json": base64.b64encode(json.dumps(audit).encode()).decode()}


def pending(audit):
    return [r for r in audit["records"] if r.get("error") == "incomplete model request"]


class ExperimentBroker(Broker):
    settlement_seconds = SETTLEMENT_SECONDS

    def __init__(self, *args, engine=None, **kwargs):
        super().__init__(*args, engine=GatewayEngine(engine), **kwargs)

    def task_mounts(self, request):
        payload = decode_files(request["files"]).get(TASK_REQUEST_NAME)
        if payload is not None:
            task = json.loads(payload)
            from corsi.harness.registry import harness, resolve

            selected = harness(task.get("backend", "liteagent"))
            mounts = []
            if selected.artifact_mounts and (
                task.get("source_artifact") is not None or task.get("worker_source_artifact") is None
            ):
                mounts.extend(resolve(selected.artifact_mounts)(task.get("source_artifact")))
            if task.get("worker_source_artifact") is not None:
                from corsi.substrate.sandbox.artifacts import candidate_worker_mounts

                mounts.extend(candidate_worker_mounts(task["worker_source_artifact"]))
            workspace, _ = workspace_request(task)
            if workspace is not None:
                from corsi.substrate.sandbox.git_workspace import workspace_mounts

                validate_workspace_harness(
                    selected,
                    worker="worker_operation" in task or task.get("worker") is True,
                )
                mounts.extend(workspace_mounts(workspace))
            if mounts:
                return mounts
        return super().task_mounts(request)

    @staticmethod
    def capabilities():
        if os.environ.get("CORSI_BROKER_JEV_HOST"):
            return [*CAPABILITIES, "liteagent_jev_service"]
        return list(CAPABILITIES)

    def health(self):
        self.engine.json("GET", "/version")
        return dict(
            transport=TRANSPORT,
            capabilities=self.capabilities(),
            task_images=sorted(self.images),
            resource_limits=self.resource_limits,
            max_artifact_bytes=self.max_artifact_bytes,
            gateway_model_policy={
                name: dict(
                    model_name=policy["llm"]["model_name"],
                    max_tokens=policy["llm"]["max_tokens"],
                    timeout=policy["timeout"],
                    model_request_timeout_limit=policy.get(
                        "model_request_timeout_limit", model_timeout_limit(policy["timeout"])
                    ),
                    model_roles=policy.get("model_roles", {}),
                    **(
                        {
                            "role_upstreams": {
                                alias: dict(model_name=upstream["model_name"], max_tokens=upstream["max_tokens"])
                                for alias, upstream in policy["role_upstreams"].items()
                            }
                        }
                        if policy.get("role_upstreams")
                        else {}
                    ),
                )
                for name, policy in self.gateways.items()
            },
            gateway_max_calls={name: policy["max_calls"] for name, policy in self.gateways.items()},
            gateway_worker_max_calls={
                name: policy.get("worker_max_calls", policy["max_calls"]) for name, policy in self.gateways.items()
            },
        )

    def create(self, request):
        validate_request(request)
        if request.get("sandbox_hook") is True:
            return dict(
                super().create(request),
                corsi_transport=TRANSPORT,
                corsi_capabilities=self.capabilities(),
            )
        if request["gateway_ref"] not in self.gateways:
            raise ValueError("Sandbox image or gateway is not allowed")
        gateway = deepcopy(self.gateways[request["gateway_ref"]])
        gateway.setdefault("model_request_timeout_limit", model_timeout_limit(gateway["timeout"]))
        worker_cap = gateway.pop("worker_max_calls", gateway["max_calls"])
        worker_timeout = gateway.pop("worker_timeout", gateway["timeout"])
        web = gateway.pop("web", {})
        services = {}
        files = decode_files(request["files"])
        if TASK_REQUEST_NAME in files:
            if "max_calls" in request:
                raise ValueError("Registered Harness tasks set their budget in the Harness payload")
            task = json.loads(files[TASK_REQUEST_NAME])
            if task.get("worker_history") is not request.get("worker_history"):
                raise ValueError("Worker history capability is not bound to the Task")
            options = task["config"]
            from corsi.harness.registry import harness

            backend = task.get("backend", "liteagent")
            selected = harness(backend)
            native_worker = task.get("worker") is True or (
                backend == "liteagent" and task.get("worker_operation") is not None
            )
            worker = native_worker or task.get("worker_operation") is not None
            has_candidate_worker = task.get("worker_source_artifact") is not None
            if worker and selected.worker is None and not (has_candidate_worker and selected.source_worker_entry):
                raise ValueError("Unsupported container Worker backend")
            if has_candidate_worker:
                if not worker or not (selected.source_worker_entry or selected.container_worker_entry):
                    raise ValueError("Unsupported candidate source Worker backend")
            if worker:
                gateway["timeout"] = worker_timeout
            if selected.wire_api == "chat_completions" and selected.uses_max_turns:
                max_turns = task.get("max_turns")
                if type(max_turns) is not int or max_turns <= 0:
                    raise ValueError("Task max_turns must be a positive integer")
            logical_steps = task.get("max_turns") if backend == "liteagent" and not worker else None
            physical_default = gateway["max_calls"] if logical_steps is not None else task.get("max_turns")
            max_calls = task.get("max_calls", physical_default)
            validate_call_budget(logical_steps, max_calls, worker_cap if worker else gateway["max_calls"])
            max_tokens = options["max_tokens"]
            if type(max_tokens) is not int or not 0 < max_tokens <= gateway["llm"]["max_tokens"]:
                raise ValueError("Task exceeds configured Broker max_tokens")
            if options["model_name"] != gateway["llm"]["model_name"]:
                raise ValueError("Task and Broker model identities differ")
            native_session = worker and backend == "jiuwenswarm" and task.get("native_session") is True
            if not native_session and options.get("reasoning_effort") != gateway["llm"].get("reasoning_effort"):
                raise ValueError("Task and Broker reasoning policies differ")
            stream = task.get("upstream_stream", False)
            if not isinstance(stream, bool) or (selected.wire_api == "messages" and not stream):
                raise ValueError("Invalid Task transport policy")
            if not selected.container_entry:
                raise ValueError("Unsupported Task backend")
            gateway["wire_api"] = selected.wire_api
            if backend == "claude":
                gateway["claude_messages"] = True
            if gateway["wire_api"] == "responses":
                allow_web_search = task.get("allow_web_search", False)
                if not isinstance(allow_web_search, bool):
                    raise ValueError("allow_web_search must be boolean")
                gateway["allow_web_search"] = allow_web_search
            gateway.update(max_calls=max_calls, upstream_stream=stream)
            if backend == "liteagent":
                if options.get("model_api", "auto") not in ("auto", "chat_completions"):
                    raise ValueError("LiteAgent requires chat_completions")
                if options.get("protocol", "chat_completions") != "chat_completions":
                    raise ValueError("LiteAgent Task and Broker model protocols differ")
                gateway["llm"]["model_name"] = options["model_name"].removeprefix("openai/")
                gateway["role"] = "primary"
                gateway["retry_upstream_timeout"] = True
                if not worker:
                    urls = {key: web[key] for key in ("fetch_url", "search_url") if key in web}
                    routes = service_routes(urls)
                    if routes:
                        services = dict(urls, ports={key: route[0] for key, route in routes.items()})
                        if web.get("api_key"):
                            services["api_key"] = web["api_key"]
                    jev = task.get("jev_service")
                    if jev is not None:
                        host = os.environ.get("CORSI_BROKER_JEV_HOST")
                        if (
                            not host
                            or not isinstance(jev, dict)
                            or jev.keys()
                            != {
                                "port",
                                "token",
                                "model_id",
                            }
                        ):
                            raise ValueError("Broker JEV service requires a configured host")
                        if type(jev["port"]) is not int or not 1024 <= jev["port"] < 65536:
                            raise ValueError("Invalid JEV service port")
                        if not all(
                            isinstance(jev[key], str) and 0 < len(jev[key]) <= 256 for key in ("token", "model_id")
                        ):
                            raise ValueError("Invalid JEV service identity")
                        port = 18080 + len(routes)
                        routes["jev"] = (port, host, jev["port"])
                        services["jev"] = dict(
                            endpoint=f"http://model-egress:{port}/predict",
                            model_id=jev["model_id"],
                            token=jev["token"],
                        )
                    if routes:
                        gateway["service_routes"] = list(routes.values())
            if backend in {"jiuwenswarm", "jiuwenswarm-source"} and not worker:
                gateway["allow_rate_limit_retry"] = True
                gateway["rate_limit_backoff"] = (2, 4, 8, 16, 30, 30, 30)
            if selected.chat_sse_capability:
                gateway["downstream_sse"] = True
            gateway["llm"]["max_tokens"] = options["max_tokens"]
        elif "max_calls" in request:
            validate_call_budget(None, request["max_calls"], gateway["max_calls"])
            gateway["max_calls"] = request["max_calls"]
        timeout, roles = effective_model_options(
            request, gateway, max_calls=gateway["max_calls"], max_tokens=gateway["llm"]["max_tokens"]
        )
        gateway.pop("model_request_timeout_limit", None)
        gateway.pop("model_roles", None)
        selected_upstreams = role_upstreams(roles, gateway.pop("role_upstreams", {}))
        if selected_upstreams:
            gateway["role_upstreams"] = selected_upstreams
        if timeout is not None:
            gateway["timeout"] = timeout
        if roles:
            gateway["model_roles"] = roles
            gateway["binding"] = request["gateway_ref"]
        token = _policy.set(gateway)
        services_token = _services.set(services)
        try:
            return dict(
                super().create(request),
                corsi_transport=TRANSPORT,
                corsi_capabilities=self.capabilities(),
            )
        finally:
            _services.reset(services_token)
            _policy.reset(token)

    def _capture_interrupted_task(self, record):
        if "result" in record or "interrupted_task_logs" in record:
            return False
        try:
            self._owned(record, "task")
            name = record["resources"]["task"]
            raw = self.engine.request("GET", f"/containers/{name}/logs?stdout=1&stderr=0")
            if len(raw) <= 8 * 1024 * 1024:
                record["interrupted_task_logs"] = base64.b64encode(raw).decode()
                return True
        except (DockerError, BrokerUncertain, ValueError):
            pass
        return False

    def logs(self, run_id, execution_id):
        with self._lock(run_id, execution_id):
            _, record = self._load(run_id, execution_id)
            result = super().logs(run_id, execution_id)
            result["interrupted_task_logs"] = record.get("interrupted_task_logs")
            return result

    def _stop_responses_gateway(self, record):
        gateway = self._owned(record, "gateway")
        entrypoint = gateway.get("Config", {}).get("Entrypoint") or []
        bootstrapped = (
            len(entrypoint) >= 6
            and entrypoint[:4] == GATEWAY_PYTHON
            and entrypoint[5] in {GATEWAY_MARKER + "chat", GATEWAY_MARKER + "responses"}
        )
        if not bootstrapped and tuple(entrypoint[-2:]) not in RESPONSES_STOP_ENTRYPOINTS:
            return False
        if gateway["State"].get("Running"):
            name = record["resources"]["gateway"]
            try:
                # SIGTERM lets the SDK exchange close and the gateway publish
                # its final audit. Docker bounds the grace before force stop.
                self.engine.request("POST", f"/containers/{name}/stop?t=3")
            except DockerError as error:
                if error.status != 304:
                    raise
        return True

    def _interrupted_gateway_audit(self, record):
        self._stop_responses_gateway(record)
        return super()._interrupted_gateway_audit(record)

    def _capture_interrupted_gateway_audit(self, record):
        if "result" not in record:
            task_saved = self._capture_interrupted_task(record)
            return super()._capture_interrupted_gateway_audit(record) or task_saved
        if "settlement_deadline" not in record or record.get("settlement_complete"):
            return False
        try:
            if not self._stop_responses_gateway(record):
                return False
            record["result"]["audit"] = super()._interrupted_gateway_audit(record)
            record["settlement_complete"] = True
        except (DockerError, BrokerUncertain, ValueError):
            record["audit_missing"] = True
        return True

    def wait(self, run_id, execution_id):
        with self._lock(run_id, execution_id):
            observation = super().wait(run_id, execution_id)
            if "result" not in observation:
                return observation
            key, record = self._load(run_id, execution_id)
            if (
                record.get("settlement_complete")
                or record.get("cleanup_confirmed")
                or "gateway" not in record["resources"]
            ):
                return observation
            audit = json.loads(decode_files(record["result"]["audit"])["corsi-gateway-audit.json"])
            if pending(audit):
                record.setdefault("settlement_deadline", time.time() + self.settlement_seconds)
                audit = json.loads(decode_files(self._gateway_audit(record))["corsi-gateway-audit.json"])
            if pending(audit) and time.time() < record["settlement_deadline"]:
                record["result"]["audit"] = encoded_audit(audit)
                self._save(key, record)
                return dict(
                    self._view(record),
                    settling=True,
                    settlement_deadline=record["settlement_deadline"],
                )
            if pending(audit) and self._stop_responses_gateway(record):
                saved = super()._interrupted_gateway_audit(record)
                audit = json.loads(decode_files(saved)["corsi-gateway-audit.json"])
            for row in pending(audit):
                row.update(
                    error="Model request unsettled after Target exit",
                    error_kind="unsettled",
                    error_stage="target_exit",
                )
            # Only billing evidence changes. Task output/exit/deadline remain fixed.
            record["result"]["audit"] = encoded_audit(audit)
            record["settlement_complete"] = True
            self._save(key, record)
            return dict(self._view(record), result=record["result"])


def expire(broker, stopped):
    """Use the original lifecycle; retain only stopped tasks' billing grace."""
    while not stopped.wait(0.2):
        for path in broker.directory.glob("*.json"):
            record = {}
            try:
                record = json.loads(path.read_text())
                if record["cleanup_confirmed"]:
                    broker.expire_artifacts(record)
                    continue
                if time.time() < record["deadline"]:
                    continue
                scope = record["run_id"], record["execution_id"]
                if record["status"] in ("running", "starting", "finished"):
                    result = broker.wait(*scope)
                    if "result" not in result:
                        continue
                broker.delete(*scope)
            except Exception:
                try:
                    if record.get("deadline", float("inf")) <= time.time():
                        broker.delete(record["run_id"], record["execution_id"])
                except Exception as error:
                    logging.getLogger(__name__).debug(
                        "Broker cleanup retry failed (%s)",
                        type(error).__name__,
                    )


def configuration(path):
    import yaml

    value = fields(
        yaml.safe_load(Path(path).read_text(encoding="utf-8")),
        {"model": None, "model_bindings": None, "sandbox": {}},
        ("images",),
    )
    if not isinstance(value["images"], (list, dict)) or not value["images"]:
        raise ValueError("Broker images must be a nonempty list or image mapping")
    for image in value["images"]:
        text(image, "images")
    if isinstance(value["images"], dict):
        for image in value["images"].values():
            text(image, "images")
    legacy, bindings = value["model"], value["model_bindings"]
    if legacy is not None and bindings is None:
        gateway = configured_gateway(legacy)
        gateways = {gateway["llm"]["model_name"]: gateway}
    else:
        if legacy is not None or not isinstance(bindings, dict) or not bindings:
            raise ValueError("Configure model or a nonempty model_bindings mapping")
        from corsi.substrate.sandbox.options import binding_name

        gateways = {binding_name(name): configured_gateway(model) for name, model in bindings.items()}
    upstreams = {name: policy["llm"] for name, policy in gateways.items()}
    for policy in gateways.values():
        selected = role_upstreams(policy.get("model_roles", {}), upstreams)
        if selected:
            policy["role_upstreams"] = selected
    return value["images"], gateways, deployment_options(value["sandbox"])


def configured_gateway(model):
    model = fields(
        model,
        {
            "web_api_key_env": None,
            "web_fetch_url_env": None,
            "web_search_url_env": None,
            "model_roles": {},
        },
        (
            "api_key_env",
            "base_url_env",
            "model_env",
            "max_tokens",
            "max_calls",
            "reasoning_effort",
            "timeout",
        ),
    )
    for key in ("api_key_env", "base_url_env", "model_env", "reasoning_effort"):
        text(model[key], key)
    for key in ("max_tokens", "max_calls"):
        integer(model[key], key, 1)
    number(model["timeout"], "timeout")
    environment_fields = (
        ("api_key", "api_key_env"),
        ("base_url", "base_url_env"),
        ("model_name", "model_env"),
    )
    llm = {key: os.environ[model[env]] for key, env in environment_fields}
    from corsi.substrate.sandbox.service_network import web_options

    web = web_options(model)
    llm.update(max_tokens=model["max_tokens"], reasoning_effort=model["reasoning_effort"])
    gateway = dict(
        llm=llm,
        max_calls=model["max_calls"],
        timeout=min(model["timeout"], model_timeout_limit(model["timeout"])),
        web=web,
    )
    if "CORSI_BROKER_MAX_MODEL_REQUEST_TIMEOUT" in os.environ:
        gateway["model_request_timeout_limit"] = model_timeout_limit(model["timeout"])
    roles = role_options(model["model_roles"])
    if roles:
        gateway["model_roles"] = roles
    return gateway


def main():
    local_policy = os.environ.get("CORSI_BROKER_LOCAL_POLICY")
    if local_policy:
        policy = json.loads(Path(local_policy).read_text())
        images, gateways = policy["images"], policy["gateways"]
        options = {
            key: policy[key]
            for key in ("resource_limits", "max_artifact_bytes", "artifact_retention_seconds")
            if key in policy
        }
    else:
        images, gateways, options = configuration(
            os.environ.get("CORSI_BROKER_CONFIG", "/opt/corsi-build/corsi/substrate/sandbox/broker.yaml")
        )
    secret_file = Path(os.environ["CORSI_BROKER_SECRET_FILE"])
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    if not secret_file.exists():
        descriptor = os.open(secret_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(secrets.token_urlsafe(48))
            stream.flush()
            os.fsync(stream.fileno())
    expected_engine = os.environ.get("CORSI_BROKER_ENGINE_ID")
    if expected_engine and DockerAPI().json("GET", "/info").get("ID") != expected_engine:
        raise RuntimeError("Broker socket points to a different Docker Engine")
    broker = ExperimentBroker(
        os.environ.get("CORSI_BROKER_STATE", "/state"),
        secret_file.read_text().strip(),
        gateways,
        images,
        **options,
    )
    stopped = threading.Event()
    watcher = threading.Thread(target=expire, args=(broker, stopped), daemon=True)
    watcher.start()
    try:
        with ThreadingHTTPServer((os.environ.get("CORSI_BROKER_BIND", "127.0.0.1"), 8081), handler(broker)) as server:
            server.serve_forever()
    finally:
        stopped.set()
        watcher.join(timeout=10)


if __name__ == "__main__":
    main()
