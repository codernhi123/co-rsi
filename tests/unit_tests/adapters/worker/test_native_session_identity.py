"""Machine-mode new sessions are distinct from platform call correlation IDs."""

import json
from pathlib import Path

from corsi.adapters.worker.agentic.native_usage import observed_session


def test_session_identity_is_taken_only_from_the_matching_native_request(tmp_path):
    requested = "11111111-1111-4111-8111-111111111111"
    actual = "22222222-2222-4222-8222-222222222222"
    log = tmp_path / "agent.log"
    log.write_text(json.dumps(dict(schema_version="0.1", type="event", request_id="other", session_id=actual)) + "\n")
    assert observed_session(log, requested) == requested
    with log.open("a") as stream:
        stream.write(
            json.dumps(dict(schema_version="0.1", type="event", request_id=requested, session_id=actual)) + "\n"
        )
    assert observed_session(log, requested) == actual
    compact = actual.replace("-", "")
    log.write_text(json.dumps(dict(schema_version="0.1", type="result", request_id=requested, session_id=compact)))
    assert observed_session(log, requested) == compact


def test_observed_native_process_cli_session_format_from_real_preflight(tmp_path):
    # Actual 2026-12-11 machine-mode metadata; prompt/event payload omitted.
    raw = (Path(__file__).parent / "fixtures/workswarm-session-created.json").read_text()
    event = json.loads(raw)
    log = tmp_path / "agent.log"
    log.write_text(raw)
    assert observed_session(log, event["request_id"]) == event["session_id"]
