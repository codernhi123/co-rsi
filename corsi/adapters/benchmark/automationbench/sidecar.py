"""Private AutomationBench process. The agent can reach only the tool endpoint."""

import asyncio
import hmac
import json
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from pathlib import Path

import automationbench
from automationbench.domains import get_domain_dataset
from automationbench.rubric import create_rubric, partial_credit, task_completed_correctly
from automationbench.runner import AutomationBenchEnv
from automationbench.schema.world import WorldState
from datasets import Dataset
from verifiers.types import AssistantMessage, ToolCall


def verify_release(request):
    checkout = Path(automationbench.__file__).resolve().parents[1]
    if version("automation-bench") != request["version"]:
        raise ValueError("AutomationBench package version changed")
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("Git is required to verify the pinned AutomationBench checkout")
    git = str(Path(git).resolve())
    revision = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    if revision != request["revision"]:
        raise ValueError("AutomationBench checkout revision changed")
    subprocess.run(
        [git, "diff", "--quiet", "HEAD", "--", "automationbench", "pyproject.toml", "uv.lock"],
        cwd=checkout,
        check=True,
    )


def prepare(names):
    rows = {}
    for domain in sorted({name.split(".", 1)[0] for name in names}):
        for row in get_domain_dataset(domain):
            info = row["info"]
            if isinstance(info, str):
                info = json.loads(info)
            name = info["task_name"]
            if name in names:
                if name in rows:
                    raise ValueError(f"Duplicate AutomationBench task: {name}")
                rows[name] = dict(prompt=row["prompt"], info=info)
    return rows


async def initialize(row):
    # Upstream keeps heterogeneous task info as a JSON string in Arrow.
    info = json.dumps(row["info"], allow_nan=False)
    env = AutomationBenchEnv(dataset=Dataset.from_list([dict(row, info=info)]), rubric=create_rubric(), toolset="api")
    state = await env.setup_state(dict(prompt=row["prompt"], info=row["info"], trajectory=[], example_id=0))
    return env, state


async def call_tool(env, state, name, arguments):
    # Dispatch through the same argument injection, tool handlers and scenario clock as upstream.
    message = AssistantMessage(
        tool_calls=[ToolCall(id="corsi-environment-call", name=name, arguments=json.dumps(arguments))]
    )
    (response,) = await env.env_response([message], state)
    return response.content


def emit(payload):
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode() + b"\n")
    sys.stdout.buffer.flush()


def handler_for(env, state, execute_token, control_token):
    tools = {tool.name for tool in state["tool_defs"]}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *args):
            pass

        def send_json(self, status, body):
            content = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def handle_post(self):
            if self.path not in ("/call", "/finish"):
                self.send_json(404, {"error": "Unknown endpoint"})
                return
            token = execute_token if self.path == "/call" else control_token
            auth = self.headers.get("Authorization", "").encode()
            if not hmac.compare_digest(auth, f"Bearer {token}".encode()):
                self.send_json(403, {"error": "Invalid channel token"})
                return
            if self.path == "/finish":
                self.server.finished = True
                self.send_json(200, {})
                return
            self.handle_tool()

        do_POST = handle_post

        def handle_tool(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 256 * 1024:
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                name, arguments = payload["name"], payload["arguments"]
                if name not in tools or not isinstance(arguments, dict):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                self.send_json(400, {"error": "Invalid AutomationBench tool name or arguments"})
                return
            output = asyncio.run(call_tool(env, state, name, arguments))
            self.send_json(200, {"output": output})

    return Handler


def serve(request):
    row = request["row"]
    env, state = asyncio.run(initialize(dict(prompt=row["prompt"], info={})))
    state["world"] = WorldState.model_validate(row["world"])
    handler = handler_for(env, state, request["execute_token"], request["control_token"])
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        server.finished = False
        emit(
            dict(
                port=server.server_port,
                tools=[tool.model_dump() for tool in state["tool_defs"]],
            )
        )
        while not server.finished:
            server.handle_request()
    emit(dict(identity=request["identity"], world=state["world"].model_dump(mode="json")))


def grade(request):
    _, state = asyncio.run(initialize(request["row"]))
    state["world"] = WorldState.model_validate(request["world"])
    reward = partial_credit(state)
    return dict(partial_credit=reward, task_completed_correctly=task_completed_correctly(state))


async def prepared_rows(names):
    records = {}
    for name, row in prepare(names).items():
        _, state = await initialize(row)
        records[name] = dict(
            grading=row,
            execution=dict(name=name, prompt=row["prompt"], world=state["world"].model_dump(mode="json")),
        )
    return records


def main():
    request = json.load(sys.stdin)
    verify_release(request)
    if request["operation"] == "serve":
        serve(request)
    elif request["operation"] == "prepare":
        emit(asyncio.run(prepared_rows(request["names"])))
    elif request["operation"] == "grade":
        emit(grade(request))
    else:
        raise ValueError("Unknown AutomationBench operation")


if __name__ == "__main__":
    main()
