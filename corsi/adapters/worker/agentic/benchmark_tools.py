"""Host-side stage authorization and native tool transport."""

import json
import os
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

from corsi.substrate.process.pythonpath import filtered_pythonpath_value

MAX_REQUEST = 4 * 1024 * 1024


@contextmanager
def serve(session, *, uid=None, process_group=os.getpgrp, require_listing=False):
    """Expose only session-local descriptors and results across the process boundary."""

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            try:
                if not _owned_peer(_peer_pid(self.request), process_group()):
                    raise ValueError("Tool caller is outside the owning stage")
                raw = self.rfile.readline(MAX_REQUEST + 1)
                if not raw.endswith(b"\n") or len(raw) > MAX_REQUEST:
                    raise ValueError("Invalid tool request size")
                result = session.dispatch(json.loads(raw))
            except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
                result = dict(isError=True, content=[dict(type="text", text="Invalid tool request")])
            try:
                self.wfile.write(json.dumps(result, allow_nan=False).encode() + b"\n")
            except OSError:
                return

    with tempfile.TemporaryDirectory(prefix="corsi-tool-", dir="/tmp") as temporary:
        path = Path(temporary) / "s"
        with socketserver.UnixStreamServer(str(path), Handler) as server:
            path.chmod(0o600)
            if uid is not None:
                os.chown(path, uid, -1)
                Path(temporary).chmod(0o711)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                yield path
                if require_listing and not session.listed:
                    from corsi.contracts.validation import InvalidOperatorOutput

                    raise InvalidOperatorOutput("Harness did not discover the authorized Benchmark tools")
            finally:
                server.shutdown()
                thread.join()


def _peer_pid(channel):
    if sys.platform == "darwin":
        # SOL_LOCAL/LOCAL_PEERPID from sys/un.h.
        return struct.unpack("i", channel.getsockopt(0, 2, 4))[0]
    return struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]


def _owned_peer(pid, group):
    # A native Harness may start its MCP subprocess in a new process group.
    # Only admit peers belonging to or descended from this managed launch.
    for _ in range(32):
        if pid <= 1:
            return False
        try:
            if os.getpgid(pid) == group:
                return True
        except (ProcessLookupError, PermissionError):
            return False
        parent = subprocess.run(
            ["/bin/ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1,
            check=False,
        )
        if parent.returncode != 0 or not parent.stdout.strip():
            return False
        try:
            pid = int(parent.stdout.strip())
        except ValueError:
            return False
    return False


def stage_tools_mcp_spec(endpoint: Path, *, name: str = "corsi_stage"):
    """Build a standard stdio ``McpServerSpec`` serving authorized stage tools and checkpoints."""
    from corsi.contracts.acp import McpServerSpec

    env = {}
    if os.environ.get("PATH"):
        env["PATH"] = os.environ["PATH"]
    filtered_pp = filtered_pythonpath_value()
    if filtered_pp:
        env["PYTHONPATH"] = filtered_pp
    return McpServerSpec(
        name=name,
        transport="stdio",
        command=(
            sys.executable,
            "-m",
            "corsi.adapters.shared.mcp_services",
            "stage-tools",
            str(endpoint),
        ),
        env=env,
    )


def native_arguments(agent, state, endpoint, *, timeout=1200):
    backend = agent["backend"]
    if backend == "codex":
        import tomllib

        config = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
        configured = tomllib.loads(config.read_text()).get("mcp_servers", {}) if config.is_file() else {}
        if "corsi_stage" in configured or any("corsi_stage" in arg for arg in agent["args"]):
            raise ValueError("Reserved MCP server name corsi_stage")
        unsafe = (
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
            "sandbox_mode",
            "sandbox_workspace_write",
            "--add-dir",
            "--sandbox",
        )
        if any(any(flag in arg for flag in unsafe) for arg in agent["args"]):
            raise ValueError("Benchmark tool stages require the managed Codex sandbox")
        relay = str(Path(__file__).with_name("tool_relay.py"))
        return [
            "--config",
            f"mcp_servers.corsi_stage.command={json.dumps(sys.executable)}",
            "--config",
            f"mcp_servers.corsi_stage.args={json.dumps([relay, str(endpoint)])}",
            "--config",
            "mcp_servers.corsi_stage.required=true",
            "--config",
            f"mcp_servers.corsi_stage.tool_timeout_sec={timeout}",
            "--config",
            'mcp_servers.corsi_stage.default_tools_approval_mode="approve"',
            "--config",
            "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "--config",
            "sandbox_workspace_write.exclude_slash_tmp=true",
        ]
    if backend == "workswarm":
        return ["--corsi-stage-tools", str(endpoint), str(timeout)]
    if backend == "jiuwenswarm_isolated":
        return ["--corsi-stage-tools", str(endpoint)]
    if backend == "pi":
        extension = state / "corsi-benchmark-tools.mjs"
        extension.write_text(_PI_EXTENSION.replace("__SOCKET__", json.dumps(str(endpoint))))
        return ["--extension", str(extension)]
    raise ValueError(f"Benchmark tool registration is unsupported by {backend}")


_PI_EXTENSION = """import net from "node:net";
const endpoint = __SOCKET__;
function request(method, params = {}) {
  return new Promise((resolve, reject) => {
    const conn = net.createConnection(endpoint, () => {
      conn.write(JSON.stringify({method, params}) + "\\n");
    });
    let body = "";
    conn.on("data", part => { body += part; });
    conn.on("error", reject);
    conn.on("end", () => {
      try { resolve(JSON.parse(body)); } catch (err) { reject(err); }
    });
  });
}
export default async function (pi) {
  const {tools} = await request("tools/list");
  const registered = new Map();
  for (const tool of tools) {
    const description = tool.description + " (CO-RSI managed stage tool)";
    registered.set(tool.name, description);
    pi.registerTool({
      name: tool.name, label: tool.name, description,
      parameters: tool.inputSchema,
      async execute(_id, args) { return request("tools/call", {name: tool.name, arguments: args}); }
    });
  }
  pi.on("session_start", () => {
    const actual = new Map(pi.getAllTools().map(tool => [tool.name, tool.description]));
    for (const [name, description] of registered) {
      if (actual.get(name) !== description) {
        console.error("Duplicate or unavailable tool " + name);
        process.exit(78);
      }
    }
  });
}
"""


class ToolSession:
    def __init__(self, available, selected, context):
        self.context = context
        if set(selected) - available.keys():
            raise ValueError("Stage requests unavailable Benchmark tools")
        if any(available[name].spec.name != name for name in selected):
            raise ValueError("Benchmark tool name differs from its registration")
        self.tools = {f"benchmark_{name}": available[name] for name in selected}
        self.sequence = 0
        self.listed = False

    def dispatch(self, request):
        import time

        if request["method"] == "tools/list":
            self.listed = True
            result = dict(
                tools=[
                    dict(
                        name=name,
                        description=tool.spec.description,
                        inputSchema=(
                            dict(
                                tool.spec.input_schema,
                                properties=dict(
                                    tool.spec.input_schema.get("properties", {}),
                                    purpose=dict(
                                        type="string", description="Optional hypothesis; not a delivery requirement"
                                    ),
                                ),
                            )
                            if self.context.state.get("attempt_journal") is not None
                            and "purpose" not in tool.spec.input_schema.get("properties", {})
                            else tool.spec.input_schema
                        ),
                    )
                    for name, tool in self.tools.items()
                ]
            )
            if self.context.state.get("attempt_journal") is not None:
                result["tools"].append(
                    dict(
                        name="platform_checkpoint",
                        description="Save a source attempt without running a probe or submitting a version",
                        inputSchema=dict(
                            type="object", properties=dict(purpose=dict(type="string")), additionalProperties=False
                        ),
                    )
                )
            return result
        if request["method"] != "tools/call":
            raise ValueError("Unsupported tool method")
        params = request["params"]
        name = params["name"]
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict) or time.monotonic() >= self.context.deadline:
            raise ValueError("Invalid arguments or expired tool session")
        journal = self.context.state.get("attempt_journal")
        if name == "platform_checkpoint" and journal is not None:
            from corsi.adapters.worker.agentic.workspace import scan_live

            entry = journal.begin(
                scan_live(self.context.workspace, self.context.max_bytes), "checkpoint", arguments.get("purpose", "")
            )
            journal.finish(entry, {})
            return dict(
                isError=False,
                content=[dict(type="text", text=json.dumps(dict(source_id=entry["source_id"], submitted=False)))],
            )
        if name not in self.tools:
            raise ValueError("Tool is not authorized for this stage")
        if not isinstance(arguments, dict) or time.monotonic() >= self.context.deadline:
            raise ValueError("Invalid arguments or expired tool session")
        self.sequence += 1
        tool = self.tools[name]
        entry = None
        if journal is not None:
            from corsi.adapters.worker.agentic.workspace import scan_live

            arguments = dict(arguments)
            purpose = arguments.get("purpose", "")
            if "purpose" not in tool.spec.input_schema.get("properties", {}):
                arguments.pop("purpose", None)
            entry = journal.begin(scan_live(self.context.workspace, self.context.max_bytes), name, purpose)
        identity = dict(name=name, version=tool.spec.version, arguments=arguments, sequence=self.sequence)
        self.context.record(f"benchmark-tool-{self.sequence}-started", identity)
        try:
            result = tool.invoke(arguments, context=self.context)
        except BaseException:
            if entry is not None:
                journal.finish(entry, dict(reason="tool_interrupted"))
            raise
        if entry is not None:
            journal.finish(entry, result.public)
        self.context.record(
            f"benchmark-tool-{self.sequence}-result", dict(identity, status=result.status, public=result.public)
        )
        return dict(
            isError=result.status == "error",
            content=[dict(type="text", text=json.dumps(result.public, allow_nan=False))],
        )
