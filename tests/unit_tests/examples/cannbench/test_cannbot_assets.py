"""Packaging metadata must never legitimize a changed knowledge card."""

import hashlib
import importlib.util
import sqlite3
from pathlib import Path

import pytest


def test_index_packaging_preserves_cards_and_rejects_changed_content(tmp_path):
    script = Path(__file__).resolve().parents[4] / "examples/cannbench/docker/pack_cannbot_index.py"
    spec = importlib.util.spec_from_file_location("pack_cannbot_index", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    card = tmp_path / "knowledge/card.md"
    card.parent.mkdir()
    card.write_bytes(b"original public evidence")
    database = tmp_path / "artifacts/indexes/knowledge.sqlite3"
    database.parent.mkdir(parents=True)
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE manifest(relative_path TEXT, file_sha256 TEXT, mtime_ns INTEGER)")
    connection.execute(
        "INSERT INTO manifest VALUES (?, ?, ?)",
        ("knowledge/card.md", hashlib.sha256(card.read_bytes()).hexdigest(), card.stat().st_mtime_ns),
    )
    connection.commit()
    connection.close()

    module.normalize(tmp_path)
    assert card.read_bytes() == b"original public evidence"
    connection = sqlite3.connect(database)
    expected = connection.execute("SELECT mtime_ns FROM manifest").fetchone()[0]
    connection.close()
    assert card.stat().st_mtime_ns == expected
    card.write_bytes(b"altered evidence")
    with pytest.raises(ValueError, match="Knowledge changed before packaging"):
        module.normalize(tmp_path)
    # Windows also rejects this if the packaging helper leaked its connection.
    database.unlink()
