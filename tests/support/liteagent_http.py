# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local HTTP model fixture for native Agent process behavior tests."""

import json
from contextlib import contextmanager

from tests.support.replay import chat_json_response, chat_sse_chunks, dynamic_replay_server


@contextmanager
def provider(
    *,
    editing=False,
    shell_command=None,
    failures=0,
    failure_at=None,
    failure_status=500,
    failure_code=None,
    transform=None,
    observe_request=None,
    observe_headers=None,
    host="127.0.0.1",
    document_requests=None,
    document_response=None,
):
    requests = []

    def respond(req):
        body = req.body
        if req.path == "/v1/document" and document_requests is not None:
            document_requests.append((body, req.raw_headers.get("Authorization")))
            status, result = (
                document_response(body)
                if document_response
                else (
                    200,
                    {
                        "overall_success": True,
                        "semanticDocument": "Retrieved page evidence",
                    },
                )
            )
            return {"status": status, "headers": {"content-type": "application/json"}, "body_json": result}
        requests.append({**body, "_test_path": req.path})
        if observe_request is not None:
            observe_request(body)
        if observe_headers is not None:
            observe_headers(req.raw_headers)
        if len(requests) <= failures or len(requests) == failure_at:
            return {
                "status": failure_status,
                "headers": {"content-type": "application/json"},
                "body_json": {
                    "error": {
                        "message": "injected transport uncertainty",
                        "type": "server_error",
                        "code": failure_code,
                    }
                },
            }
        tool_done = any(message["role"] == "tool" for message in body.get("messages", []))
        message = {"role": "assistant", "content": "42"}
        finish = "stop"
        if editing and not tool_done:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "edit-1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "editable.txt", "content": "updated"}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        if shell_command is not None and not tool_done:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "shell-1",
                        "type": "function",
                        "function": {
                            "name": "shell",
                            "arguments": json.dumps({"command": shell_command}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        response = chat_json_response(
            message=message,
            finish_reason=finish,
            usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            model="local-test",
            response_id="local-test",
        )
        if transform is not None:
            transform(response)
        if body.get("stream") and "choices" in response:
            return {
                "status": 200,
                "headers": {"content-type": "text/event-stream"},
                "sse_chunks": chat_sse_chunks(response),
            }
        return {
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body_json": response,
        }

    with dynamic_replay_server(respond, host=host, protocol="chat", model="local-test") as srv:
        yield (
            {
                "api_key": "local-test-key",
                "base_url": srv.base_url,
                "model_name": "local-test",
                "max_tokens": 128,
            },
            requests,
        )
