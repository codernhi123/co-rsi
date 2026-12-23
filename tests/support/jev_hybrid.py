"""Local model and Broker setup shared by JEV integration tests."""

from contextlib import contextmanager
from urllib.parse import urlsplit

from tests.support.replay import chat_json_response, dynamic_replay_server


@contextmanager
def hybrid_liteagent_llm_server(*, answer_map: dict[str, str], host: str = "127.0.0.1"):
    """Mock OpenAI Chat Completions server reflecting system prompt & jev_gate `continue` turns."""
    requests_log: list[dict] = []

    def respond(req):
        body = req.body
        requests_log.append(body)
        messages = body.get("messages") or []
        system_text = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
        user_text = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
        has_verify_rule = "VERIFY_ENTITIES" in system_text
        has_jev_continue = any(
            m.get("role") == "user" and "System-1 verification gate" in str(m.get("content", ""))
            for m in messages
        )

        gold = "unknown"
        is_multihop = False
        for q_key, ans in answer_map.items():
            if q_key in user_text:
                gold = ans
                is_multihop = "multihop" in q_key.lower()
                break

        if is_multihop:
            # Multi-hop questions require BOTH `VERIFY_ENTITIES` in Harness AND `jev_gate` continue from M1!
            if has_verify_rule and has_jev_continue:
                content = f"<answer>{gold}</answer>"
            else:
                content = "<answer>unverified_draft_guess</answer>"
        else:
            # Single-hop questions succeed once Harness has `VERIFY_ENTITIES`.
            if has_verify_rule:
                content = f"<answer>{gold}</answer>"
            else:
                content = "<answer>unverified_draft_guess</answer>"

        return {
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body_json": chat_json_response(
                message={"role": "assistant", "content": content},
                finish_reason="stop",
                usage={"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                model="hybrid-m2-mock",
                response_id="hybrid-m2-mock",
            ),
        }

    with dynamic_replay_server(respond, host=host, protocol="chat", model="hybrid-m2-mock") as srv:
        yield (
            {
                "api_key": "offline-m2-key",
                "base_url": srv.base_url,
                "model_name": "hybrid-m2-mock",
            },
            requests_log,
        )


def hybrid_broker_options(stack, tmp_path, monkeypatch, image, llm_cfg):
    if not image:
        return {}
    from corsi.adapters.shared.experiment_broker import ExperimentBroker
    from tests.support.container_resources import address
    from tests.support.sandbox_broker import SECRET, service
    upstream = address(llm_cfg)
    broker = ExperimentBroker(tmp_path / "broker", SECRET, {
        llm_cfg["model_name"]: dict(llm=upstream, max_calls=10, timeout=10),
    }, [image])
    monkeypatch.setenv("CORSI_BROKER_JEV_HOST", urlsplit(upstream["base_url"]).hostname)
    monkeypatch.setenv("CORSI_BROKER_URL", stack.enter_context(service(broker)))
    secret = tmp_path / "auth"
    secret.write_text(SECRET)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
    return dict(
        container_image=image, model_only_network=True, trusted_model_gateway=True,
        reasoning_effort="high", jev_bind_host="0.0.0.0",
    )
