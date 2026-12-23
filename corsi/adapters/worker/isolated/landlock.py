"""Mandatory inherited Linux filesystem rules for local untrusted worker tools."""

import ctypes
import os
from pathlib import Path


def restrict(read_roots, write_roots):
    """Allow runtime reads and private writes; fail closed without Landlock."""
    libc = ctypes.CDLL(None, use_errno=True)
    version = libc.syscall(444, 0, 0, 1)
    if version < 1:
        raise RuntimeError("Linux Landlock is required for private local workers")
    handled = (1 << 13) - 1
    if version >= 2:
        handled |= 1 << 13
    if version >= 3:
        handled |= 1 << 14

    class Ruleset(ctypes.Structure):
        _fields_ = [("handled_access_fs", ctypes.c_uint64)]

    class Beneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    attribute = Ruleset(handled)
    ruleset = libc.syscall(444, ctypes.byref(attribute), ctypes.sizeof(attribute), 0)
    if ruleset < 0:
        raise OSError(ctypes.get_errno(), "create Landlock ruleset")
    try:
        for path, writable in [(p, False) for p in read_roots] + [(p, True) for p in write_roots]:
            path = Path(path)
            if not path.exists():
                continue
            descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC, mode=0o600)
            try:
                access = handled if writable else (1 | 4 | 8)
                if not path.is_dir():
                    access &= 1 | 2 | 4 | (1 << 14)
                rule = Beneath(access, descriptor)
                if libc.syscall(445, ruleset, 1, ctypes.byref(rule), 0) < 0:
                    raise OSError(ctypes.get_errno(), "add Landlock path rule")
            finally:
                os.close(descriptor)
        if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(446, ruleset, 0) < 0:
            raise OSError(ctypes.get_errno(), "enforce Landlock")
    finally:
        os.close(ruleset)
    return version
