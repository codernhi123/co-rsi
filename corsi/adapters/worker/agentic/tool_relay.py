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
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        try:
            if method == "initialize":
                result = dict(
                    protocolVersion=request["params"]["protocolVersion"],
                    capabilities={"tools": {}},
                    serverInfo={"name": "corsi", "version": "1"},
                )
            elif method in ("tools/list", "tools/call"):
                result = exchange(endpoint, request)
            elif method == "ping":
                result = {}
            else:
                raise ValueError("Unknown MCP method")
            reply = {"result": result}
        except (OSError, ValueError, KeyError) as exc:
            reply = {"error": {"code": -32602, "message": str(exc)}}
        write_json_line(sys.stdout, dict(reply, jsonrpc="2.0", id=request["id"]))


if __name__ == "__main__":
    main(sys.argv[1])
