# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Container entry point. The candidate never inherits the judgement channel."""

import stat
import subprocess
import sys
from pathlib import Path

BOOTSTRAP = """
import glob, runpy, sys
sys.path.extend(glob.glob('/job/*.whl'))
runpy.run_path('/job/answer.py', run_name='__main__')
"""


def main():
    try:
        status = subprocess.run(
            [sys.executable, "-I", "-B", "-c", BOOTSTRAP],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
        )
    except subprocess.TimeoutExpired:
        sys.stdout.buffer.write(b"TIMEOUT")
        return
    path = Path("/tmp/output.xlsx")
    if status.returncode or not path.exists():
        return
    info = path.lstat()
    if stat.S_ISREG(info.st_mode) and info.st_size <= 8388608:
        sys.stdout.buffer.write(path.read_bytes())


if __name__ == "__main__":
    main()
