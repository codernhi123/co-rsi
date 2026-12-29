"""Stdio MCP endpoint for one authorized stage. The platform owns execution."""

import json
import socket
import sys


def exchange(endpoint, request):
    with socket.socket(socket.AF_UNIX) as channel:
        channel.connect(endpoint)
        channel.sendall(json.dumps(request).encode() + b"\n")
        with channel.makefile("rb") as stream:
            return json.loads(stream.readline())


def write_json_line(stream, record):
    """Send a complete JSON protocol frame before the peer waits for a reply."""
    stream.write(json.dumps(record, allow_nan=False) + "\n")
    stream.flush()


def main(endpoint):
    import asyncio

    from corsi.adapters.shared.mcp_services import StageToolsMCP, _serve_jsonrpc_stdio

    asyncio.run(_serve_jsonrpc_stdio(StageToolsMCP(endpoint).handle_jsonrpc))


if __name__ == "__main__":
    main(sys.argv[1])
