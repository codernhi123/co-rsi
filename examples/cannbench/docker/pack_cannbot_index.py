"""Preserve official index freshness across Docker's timestamp serialization.

Only packaging metadata changes. Verify source bytes against the already-checked
index before normalizing both card and manifest mtimes to whole seconds.
"""

import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def normalize(root):
    root = Path(root).resolve()
    timestamp_ns = 946684800 * 10**9
    with closing(sqlite3.connect(root / "artifacts/indexes/knowledge.sqlite3")) as db, db:
        for relative, expected in db.execute("SELECT relative_path, file_sha256 FROM manifest"):
            path = root / relative
            if not path.resolve().is_relative_to(root):
                raise ValueError("Knowledge manifest escapes its resource root")
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f"Knowledge changed before packaging: {relative}")
            os.utime(path, ns=(timestamp_ns, timestamp_ns))
        db.execute("UPDATE manifest SET mtime_ns = ?", (timestamp_ns,))


if __name__ == "__main__":
    normalize("/opt/cannbot/knowledge")
