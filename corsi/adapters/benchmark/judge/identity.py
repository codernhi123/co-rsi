"""Freeze the executable grading logic as well as its task configuration."""

import hashlib
import sys
from pathlib import Path


def implementation_identity(*extra_files):
    root = Path(__file__).parent
    names = (
        "checks.py",
        "evidence.py",
        "comparison.py",
        "client.py",
        "identity.py",
        "office.py",
        "office_data.py",
        "render.py",
        "recalculate.py",
        "planning.py",
        "retrieval.py",
        "tool_judge.py",
        "paper_profile.py",
        "collection.py",
        "locations.py",
        "pagination_ocr.py",
        "gateway_usage.py",
        "statistical.py",
        "policy.py",
    )
    paths = [root / name for name in names]
    paths.extend(Path(path) for path in extra_files)
    return dict(
        python=sys.version,
        sources={
            str(path.parent.name + "/" + path.name): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths
            if path.is_file()
        },
    )
