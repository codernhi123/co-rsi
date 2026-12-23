# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cross-process resource admission, independent of task or operator strategy."""

import math
import os
import time
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def resource_slot(directory, capacity, *, deadline=None):
    """Hold one POSIX slot until scope exit; process death releases its lock.

    The absolute pool directory is trusted runtime configuration, never a
    candidate-selected path. Waiting consumes the caller's original deadline.
    Every caller sharing a directory must declare the same positive capacity.
    None disables the optional pool for existing callers.
    """
    if directory is None:
        yield
        return
    import fcntl

    if type(capacity) is not int or capacity < 1:
        raise ValueError("Resource capacity must be a positive integer")
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("Resource deadline must be finite")
    root = Path(directory)
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("Resource directory must be absolute and not a symlink")
    root.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
    with os.fdopen(os.open(root / "capacity", flags, 0o600), "r+") as config:
        fcntl.flock(config, fcntl.LOCK_EX)
        saved = config.read()
        if saved and saved != str(capacity):
            raise ValueError("Resource pool capacity differs from its persisted identity")
        if not saved:
            config.write(str(capacity))
            config.flush()
            os.fsync(config.fileno())
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Resource admission deadline reached")
        for index in range(capacity):
            slot = os.open(root / f"slot-{index}", flags, 0o600)
            try:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Resource admission deadline reached")
                yield
                return
            finally:
                os.close(slot)
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())) if deadline is not None else 0.05)
