# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the optional JiuwenSwarm planner SDK against an offline SSE endpoint."""

import json

import pytest

from apps.rsi_lab import swarm_planner
from tests.support.replay import chat_sse_frame, dynamic_replay_server

pytestmark = pytest.mark.live_env


def _swarm_streaming_responder(req):
    model_name = (req.body or {}).get("model")
    answer = {"role": "assistant", "content": json.dumps({"question": "运行几轮？"})}
    return {
        "status": 200,
        "sse_chunks": [
            chat_sse_frame(delta=answer, finish_reason=None, model=model_name, response_id="offline"),
            chat_sse_frame(delta={}, finish_reason="stop", model=model_name, response_id="offline"),
            "data: [DONE]\n\n",
        ],
    }


@pytest.mark.skipif(not swarm_planner.available(), reason="Optional JiuwenSwarm SDK not installed")
def test_swarm_one_shot_exposes_no_tools_to_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    workspace = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / ("b" * 32) / "workspace"
    workspace.mkdir(parents=True)
    events = []
    with dynamic_replay_server(_swarm_streaming_responder) as model:
        result = swarm_planner.plan(
            workspace=workspace,
            prompt="规划 SearchQA 演进，缺少轮数时请澄清。",
            model="offline-test",
            base_url=model.base_url,
            api_key="offline-key",
            progress=events.append,
        )
    assert json.loads(result) == {"question": "运行几轮？"}
    assert len(model.requests) == 1
    req = model.requests[0]
    assert req["path"] == "/v1/chat/completions" and req["body"]["model"] == "offline-test"
    assert not req["body"].get("tools")
    assert events and all("offline-key" not in message for message in events)
