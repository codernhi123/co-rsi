"""Bridge WorkSwarm's native per-run host tools to the owning stage socket."""

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .tool_relay import exchange, write_json_line
else:
    from tool_relay import exchange, write_json_line


def _validate_api_base(api_base):
    try:
        parsed = urlsplit(api_base)
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and not re.search(r"\s", api_base)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "--api-base must be an HTTP(S) base URL without credentials, query, fragment, or whitespace"
        )
    return api_base


def _model_connection_env(args, base_env=None):
    has_connection = any(value is not None for value in (args.api_base, args.api_key_env, args.model_provider))
    if not has_connection:
        return None
    if not args.model or not args.model.strip():
        raise ValueError("Model connection flags require a non-empty --model")
    if args.model_provider is not None and args.api_base is None:
        raise ValueError("--model-provider requires --api-base")
    source_env = os.environ if base_env is None else base_env
    child_env = dict(source_env)
    if args.api_base is not None:
        _validate_api_base(args.api_base)
        if args.api_key_env is None:
            raise ValueError("--api-base requires --api-key-env")
        child_env["API_BASE"] = args.api_base
        child_env["MODEL_PROVIDER"] = args.model_provider or child_env.get("MODEL_PROVIDER") or "OpenAI"
    if args.api_key_env is not None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.api_key_env):
            raise ValueError("--api-key-env must be an environment variable name, not a secret value")
        api_key = source_env.get(args.api_key_env)
        if api_key is None or not api_key.strip():
            raise ValueError(f"--api-key-env environment variable is unset or empty: {args.api_key_env}")
        if "\r" in api_key or "\n" in api_key:
            raise ValueError("--api-key-env value cannot contain newlines")
        child_env["API_KEY"] = api_key.strip()
    child_env["MODEL_NAME"] = args.model.strip()
    return child_env


def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("endpoint")
    parser.add_argument("stage_timeout", type=float)
    parser.add_argument("--_prompt-file", required=True, dest="prompt_file")
    parser.add_argument("--session")
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--trusted-dir", action="append", default=[])
    parser.add_argument("--mode", default="code")
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--api-base")
    parser.add_argument("--api-key-env")
    parser.add_argument("--model-provider", choices=("OpenAI", "Anthropic"))
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        child_env = _model_connection_env(args)
    except ValueError as exc:
        parser.error(str(exc))
    tools = discover(args.endpoint)
    request_id = args.session or uuid.uuid4().hex
    envelope = dict(schema_version="0.1", request_id=request_id)
    frame = dict(
        envelope,
        type="run",
        input=Path(args.prompt_file).read_text(encoding="utf-8"),
        host_tools=tools,
        # Native machine mode interprets a supplied session_id as RESUME ONLY.
        # A new platform call creates a fresh native session and records its ID
        # from the correlated result stream instead of inventing an existing ID.
        session_id=None,
        mode="agent.code.normal" if args.mode == "code" else args.mode,
        model=args.model,
        timeout_seconds=min(args.timeout or args.stage_timeout, args.stage_timeout),
        workspace=dict(cwd=args.cwd, project_dir=args.project_dir, trusted_dirs=args.trusted_dir),
    )
    command = [sys.executable, "-m", "jiuwenswarm.channels.process_cli.main", "--run-jsonl"]
    return relay(command, frame, args.endpoint, env=child_env)


def discover(endpoint):
    listing = exchange(endpoint, {"method": "tools/list"})
    return [
        dict(name=row["name"], description=row["description"], input_schema=row["inputSchema"])
        for row in listing["tools"]
    ]


def relay(command, frame, endpoint, *, keep_tool_events=False, event_stream=None, env=None):
    if event_stream is None:
        event_stream = sys.stdout
    envelope = {key: frame[key] for key in ("schema_version", "request_id")}
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", env=env
    ) as child:
        try:
            write_json_line(child.stdin, frame)
            for line in child.stdout:
                event = json.loads(line)
                tool_requested = event.get("event_type") == "host_tool.requested"
                if keep_tool_events or not tool_requested:
                    event_stream.write(line)
                    event_stream.flush()
                if not tool_requested:
                    continue
                call = event["payload"]
                result = exchange(
                    endpoint,
                    dict(
                        method="tools/call",
                        params={
                            "name": call["name"],
                            "arguments": call["arguments"],
                        },
                    ),
                )
                content = json.loads(result["content"][0]["text"]) if not result["isError"] else None
                response = dict(envelope, type="tool_result", session_id=event["session_id"], call_id=call["call_id"])
                if result["isError"]:
                    response["error"] = result["content"][0]["text"]
                else:
                    response["result"] = content
                write_json_line(child.stdin, response)
        finally:
            child.stdin.close()
    return child.returncode


if __name__ == "__main__":
    sys.exit(main())
