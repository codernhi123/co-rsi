"""Receipt authentication, idempotency and persistence precede acknowledgement."""

import json

import pytest

from corsi.adapters.shared.receipt_inbox import ReceiptInbox


def test_receipt_identity_authentication_and_replay(tmp_path):
    inbox = ReceiptInbox(tmp_path, "job", "private-token")
    raw = json.dumps(dict(job_id="job", completion={"code": 0})).encode()
    with pytest.raises(PermissionError):
        inbox.accept("wrong", raw)
    with pytest.raises(ValueError, match="identity"):
        inbox.accept("private-token", b'{"job_id":"other"}')
    assert inbox.read() is None
    inbox.accept("private-token", raw)
    before = (tmp_path / "received.json").read_bytes()
    inbox.accept("private-token", raw)
    assert (tmp_path / "received.json").read_bytes() == before
    reopened = ReceiptInbox(tmp_path, "job", "private-token")
    assert reopened.read()["completion"]["code"] == 0
    with pytest.raises(ValueError, match="Conflicting"):
        reopened.accept("private-token", b'{"job_id":"job","completion":{"code":1}}')
    assert reopened.read()["completion"]["code"] == 0
