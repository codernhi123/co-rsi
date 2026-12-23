# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The Agent client releases HTTP resources on successful and failed decoding."""

import io
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from corsi.lab.agent_client import AgentClient


@pytest.mark.parametrize("http_error, payload, failure", [
    (False, b'{"success": true}', None),
    (True, b'{"success": false, "error": "rejected"}', RuntimeError),
    (False, b'not json', ValueError),
    (True, b'not json', ValueError),
])
def test_request_closes_response_after_decoding(tmp_path, http_error, payload, failure):
    client = AgentClient(tmp_path)
    client.token_file.parent.mkdir(parents=True)
    client.token_file.write_text("test-only-token", encoding="ascii")
    response = io.BytesIO(payload)

    def open_response(*_args, **_kwargs):
        if http_error:
            raise HTTPError("http://localhost/task", 400, "test failure", {}, response)
        return response

    client.opener = SimpleNamespace(open=open_response)
    if failure:
        with pytest.raises(failure):
            client.request("/task")
    else:
        assert client.request("/task") == {"success": True}
    assert response.closed
