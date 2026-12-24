"""Worker entry point bundled with each image-side EvalPlus 0.3.1 runner."""

import multiprocessing
import os
from functools import partial


def _security_fields(status):
    fields = dict(line.split(":", 1) for line in status.splitlines() if line.startswith(("Cap", "NoNewPrivs:")))
    if fields.get("NoNewPrivs", "").strip() != "1":
        raise PermissionError("EvalPlus requires no-new-privileges")
    return fields


def prepare_supervisor():
    multiprocessing.set_start_method("spawn")
    with open("/proc/self/status", encoding="utf-8") as status:
        fields = _security_fields(status.read())
    # Linux CAP_KILL, CAP_SETGID, CAP_SETUID. Check before running trusted reference code.
    required = (1 << 5) | (1 << 6) | (1 << 7)
    if os.getresuid() != (0, 0, 0) or int(fields.get("CapEff", "-1"), 16) != required:
        raise PermissionError("Expected EvalPlus supervisor with only KILL, SETGID and SETUID")


def _check_capabilities(status):
    fields = _security_fields(status)
    if any(int(fields.get(name, "-1"), 16) != 0 for name in ("CapPrm", "CapEff", "CapInh", "CapAmb")):
        raise PermissionError("Unexpected EvalPlus worker capabilities")


def _drop_privileges():
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
    if os.getresuid() != (65534,) * 3 or os.getresgid() != (65534,) * 3 or os.getgroups():
        raise PermissionError("Unexpected EvalPlus worker identity")
    with open("/proc/self/status", encoding="utf-8") as status:
        _check_capabilities(status.read())


def _execute(ready, *args):
    # Spawn imports a fresh copy of the official worker, without the parent's private row.
    _drop_privileges()
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        # Keep initialization errors on stderr until the trusted import succeeds.
        from evalplus.eval import unsafe_execute

        os.dup2(sink.fileno(), 2)

    ready.value = 1
    unsafe_execute(*args)


def isolated_check(*args, **kwargs):
    if multiprocessing.get_start_method() != "spawn" or os.getuid() != 0:
        raise RuntimeError("Expected a separate privileged EvalPlus supervisor")
    from evalplus import eval as kernel

    # EvalPlus 0.3.1 binds this target in untrusted_check. Keep its timeouts,
    # shared results, and oracles intact. Each runner handles one suite at a time.
    ready = multiprocessing.RawValue("b", 0)
    original = kernel.unsafe_execute
    kernel.unsafe_execute = partial(_execute, ready)
    try:
        result = kernel.untrusted_check(*args, **kwargs)
    finally:
        kernel.unsafe_execute = original
    if not ready.value:
        raise RuntimeError("EvalPlus worker failed to initialize under the restricted identity")
    return result
