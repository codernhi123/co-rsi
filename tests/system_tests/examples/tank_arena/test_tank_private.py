"""Exercise the Linux Landlock boundary in a child process."""

import sys

import pytest

pytestmark = pytest.mark.live_env


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock boundary")
def test_landlock_private_worker_cannot_read_opponent_tree(tmp_path):
    import subprocess

    own, opponent = tmp_path / "own", tmp_path / "opponent"
    own.mkdir()
    opponent.mkdir()
    (own / "policy").write_text("own")
    (opponent / "policy").write_text("opponent")
    program = """
import json
from pathlib import Path
from corsi.adapters.worker.isolated.landlock import restrict
import sys
own, opponent = map(Path, sys.argv[1:])
restrict(['/usr', '/lib', '/lib64', own], [own])
assert (own / 'policy').read_text() == 'own'
try:
    (opponent / 'policy').read_text()
except PermissionError:
    pass
else:
    raise AssertionError('opponent source visible')
(own / 'delivery').write_text('updated')
"""
    subprocess.run([sys.executable, "-c", program, str(own), str(opponent)], check=True)
    assert (own / "delivery").read_text() == "updated"
