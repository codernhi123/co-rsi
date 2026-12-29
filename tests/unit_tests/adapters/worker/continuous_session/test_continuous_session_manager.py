# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session leases preserve identity, serialize turns and refuse uncertain replay."""

from pathlib import Path

import pytest

from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, SessionManager, read_json, write_json


def manager(tmp_path, **changes):
    values = dict(scope_id="0123456789abcdef0123456789abcdef", binding="b" * 64, backend="fake-agent")
    values.update(changes)
    return SessionManager(str(tmp_path / "conversation"), **values)


def receipt(lease, **changes):
    result = {
        key: lease.turn[key]
        for key in TURN_IDENTITY
    }
    result.update(
        status="completed", dispatched=True, safe_to_resume=True, native_session_id="native-1"
    )
    result.update(changes)
    write_json(Path(lease.turn["receipt_path"]), result)


def finish(lease, **changes):
    receipt(lease, **changes)
    return lease.validate_delivery()


def test_two_turns_preserve_session_but_align_current_parent(tmp_path):
    first = manager(tmp_path)
    with first.turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
        assert lease.turn["previous_session_id"] is None
        finish(lease)
    with manager(tmp_path).turn(attempt_id="attempt-1", parent_snapshot="c" * 64) as lease:
        assert lease.turn["previous_session_id"] == "native-1"
        assert lease.turn["parent_snapshot"] == "c" * 64
        finish(lease)
    state = read_json(first.state_file)
    assert state["status"] == "ready"
    assert state["sequence"] == 2
    with pytest.raises(ValueError, match="already dispatched"):
        with first.turn(attempt_id="attempt-1", parent_snapshot="c" * 64):
            pass


def test_concurrent_turn_is_rejected(tmp_path):
    with manager(tmp_path).turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
        with pytest.raises(BlockingIOError):
            with manager(tmp_path).turn(attempt_id="attempt-1", parent_snapshot="a" * 64):
                pass
        finish(lease)


def test_ace_and_batch_attempt_rules(tmp_path):
    attempt = "attempt-2-reflection-0"
    with manager(tmp_path).turn(attempt_id=attempt, parent_snapshot="a" * 64) as lease:
        finish(lease)
    assert read_json(manager(tmp_path).state_file)["last_turn"]["attempt_id"] == attempt
    sibling_root = tmp_path / "sibling"
    with pytest.raises(ValueError, match="Batch siblings"):
        with manager(sibling_root).turn(
            attempt_id="attempt-0-candidate-1", call_key="custom:optimize", parent_snapshot="a" * 64
        ):
            pass
    assert not manager(sibling_root).state_file.exists()


@pytest.mark.parametrize("attempt", ["../attempt-1"])
def test_invalid_attempts_fail_before_state_creation(tmp_path, attempt):
    with pytest.raises(ValueError, match="Invalid attempt"):
        with manager(tmp_path).turn(attempt_id=attempt, parent_snapshot="a" * 64):
            pass
    assert not manager(tmp_path).state_file.exists()


def test_predispatch_failure_is_safe_but_does_not_replay_attempt(tmp_path):
    m = manager(tmp_path)

    def fail_predispatch():
        with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
            receipt(
                lease,
                status="failed",
                dispatched=False,
                safe_to_resume=True,
                native_session_id=None,
            )
            raise RuntimeError("preflight")

    with pytest.raises(RuntimeError, match="preflight"):
        fail_predispatch()
    assert read_json(m.state_file)["status"] == "ready"
    assert read_json(m.state_file)["sequence"] == 0
    with pytest.raises(ValueError, match="already dispatched"):
        with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64):
            pass
    with m.turn(attempt_id="attempt-1", parent_snapshot="a" * 64) as lease:
        finish(lease)


def test_completed_import_failure_records_failed_but_session_is_safe(tmp_path):
    m = manager(tmp_path)

    def fail_after_finish():
        with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
            finish(lease)
            raise RuntimeError("Scope")

    with pytest.raises(RuntimeError, match="Scope"):
        fail_after_finish()
    state = read_json(m.state_file)
    assert state["status"] == "ready"
    assert state["native_session_id"] == "native-1"
    assert state["last_turn"]["status"] == "failed"


@pytest.mark.parametrize("field,value", [("scope_id", "other-run")])
def test_mismatched_receipt_blocks(tmp_path, field, value):
    m = manager(tmp_path)

    def deliver_mismatched():
        with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
            receipt(lease, **{field: value})
            lease.validate_delivery()

    with pytest.raises(ValueError, match="receipt identity"):
        deliver_mismatched()
    assert read_json(m.state_file)["status"] == "blocked"


def test_native_session_cannot_change_between_turns(tmp_path):
    m = manager(tmp_path)
    with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
        finish(lease)
    with pytest.raises(ValueError, match="expected native conversation"):
        with m.turn(attempt_id="attempt-1", parent_snapshot="a" * 64) as lease:
            finish(lease, native_session_id="different")
    assert read_json(m.state_file)["status"] == "blocked"


@pytest.mark.parametrize("changes", [dict(binding="c" * 64)])
def test_other_run_identity_cannot_reuse_checkpoint(tmp_path, changes):
    with manager(tmp_path).turn(attempt_id="attempt-0", parent_snapshot="a" * 64) as lease:
        finish(lease)
    with pytest.raises(ValueError, match="different run or Agent"):
        with manager(tmp_path, **changes).turn(attempt_id="attempt-1", parent_snapshot="a" * 64):
            pass


def test_uncertain_or_missing_receipt_blocks_future_turns(tmp_path):
    m = manager(tmp_path)
    with pytest.raises(ValueError, match="lacks a valid session receipt"):
        with m.turn(attempt_id="attempt-0", parent_snapshot="a" * 64):
            pass
    assert read_json(m.state_file)["status"] == "blocked"
    with pytest.raises(ValueError, match="uncertain"):
        with m.turn(attempt_id="attempt-1", parent_snapshot="a" * 64):
            pass


def test_symlink_records_and_root_are_rejected(tmp_path):
    target = tmp_path / "target"
    target.write_text("{}")
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    with pytest.raises(ValueError, match="Invalid session record"):
        read_json(alias)
    with pytest.raises(ValueError, match="must not be a symlink"):
        write_json(alias, {})
    directory = tmp_path / "directory"
    directory.mkdir()
    conversation = tmp_path / "conversation"
    conversation.symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError, match="must not be a symlink"):
        manager(tmp_path)
