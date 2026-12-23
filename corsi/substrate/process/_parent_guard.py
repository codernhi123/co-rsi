# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""POSIX process-group guard. A parent pipe must stay open for the entire call."""

import fcntl
import os
import select
import signal
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path


def main():
    parent_fd = int(sys.argv[1])
    directory = os.environ.get("CORSI_EXECUTION_SCOPES")
    # Parent grants permission only after publishing this group's identity.
    if os.read(parent_fd, 1) != b"1":
        return 125
    lock = (Path(directory) / "admission.lock").open("a+b") if directory else nullcontext()
    with lock as handle:
        if directory:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if (Path(directory) / "closed.json").exists() or (Path(directory) / "stopping").exists():
                return 125
        child = subprocess.Popen(sys.argv[2:])
    while child.poll() is None:
        ready, _, _ = select.select([parent_fd], [], [], 0.02)
        if ready and not os.read(parent_fd, 1):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    code = child.wait()
    if code < 0:
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(main())
