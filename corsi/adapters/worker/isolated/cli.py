"""One fresh Jiuwen call under a private UID and inherited filesystem policy."""

import argparse
import asyncio
import json
import os
import resource
import signal
import sys
import tempfile
import time
from pathlib import Path

from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.telemetry.runtime_logging import progress_logger


def write_state(state, name, content):
    """Replace an owned output entry without following an Agent-planted link."""
    if state.is_symlink() or not state.is_dir() or Path(name).name != name:
        raise ValueError("Invalid private worker state output")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(state / name)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def owned_processes(uid):
    result = []
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            status = (path / "status").read_text()
            if any(line.startswith("Uid:") and int(line.split()[1]) == uid for line in status.splitlines()):
                if not any(line.startswith("State:") and "Z" in line for line in status.splitlines()):
                    result.append(int(path.name))
        except (OSError, ValueError):
            pass
    return result


def reap(uid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in owned_processes(uid):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 3
        while owned_processes(uid) and time.monotonic() < deadline:
            time.sleep(0.05)
    return not owned_processes(uid)


def child(args):
    from corsi.adapters.worker.isolated.landlock import restrict

    # No supplementary groups, capabilities or shared writable temp directory.
    os.umask(0o077)
    os.setgroups([])
    os.setgid(args.uid)
    os.setuid(args.uid)
    resource.setrlimit(resource.RLIMIT_NPROC, (192, 192))
    resource.setrlimit(resource.RLIMIT_NOFILE, (1024, 1024))
    root = args.workspace.parent
    abi = restrict(
        [
            "/usr",
            "/bin",
            "/lib",
            "/lib64",
            "/etc",
            "/dev",
            f"/proc/{os.getpid()}",
            "/proc/cpuinfo",
            "/proc/meminfo",
            "/proc/stat",
            "/proc/uptime",
            "/proc/sys/kernel/random/boot_id",
            "/opt/corsi-env",
            "/opt/corsi-process",
            "/opt/corsi/src",
            "/opt/corsi/library",
            root,
            "/.dockerenv",
        ],
        [args.workspace, args.state_dir, "/dev/null"],
    )
    progress_logger(__name__, sys.stderr).info(
        "%s", json.dumps(dict(type="worker.isolation", uid=os.getuid(), landlock_abi=abi))
    )
    if args.probe:
        exec(args.probe.read_text(), {"__name__": "__main__"})
        return
    from corsi.harness.jiuwenswarm.runtime import ENTRY

    env = dict(os.environ)
    env["PYTHONPATH"] += ":/opt/corsi-process/sources/jiuwenswarm:/opt/corsi-process/sources/agent-core"
    command = ["/opt/corsi-process/venv/bin/python", "-B", str(ENTRY)]
    arguments = ["--run-jsonl"] if args.corsi_stage_tools else ["--run-json", "-"]
    os.execve(command[0], [*command, *arguments], env)


def relay_stage(args):
    """Keep the duplex bridge in the trusted launch, outside the private UID."""
    from corsi.adapters.worker.agentic.workswarm_tools import discover, relay

    if os.getuid() != 0 or not args.corsi_stage_tools:
        raise ValueError("Stage tools require the private worker supervisor")
    request = json.load(sys.stdin)
    endpoint = str(args.corsi_stage_tools)
    request["host_tools"] = discover(endpoint)
    for tool in request["host_tools"]:
        name = tool["name"]
        request["agent"]["tools"].append(name)
        request["permissions"]["tools"][name] = "allow"
    child_args = [argument for argument in sys.argv[1:] if argument != "--relay-stage"]
    command = [sys.executable, "-m", __package__ + ".cli", *child_args, "--child"]
    return relay(command, request, endpoint, keep_tool_events=True)


async def native_request(args, env):
    """Retired legacy JiuwenSwarm Process CLI setup."""
    del args, env
    raise RuntimeError(
        "Legacy JiuwenSwarm Process CLI isolated runner is retired; use ACP transport='acp' instead."
    )


async def supervise(args):
    if os.getuid() != 0 or args.uid < 20000 or not Path("/.dockerenv").is_file():
        raise ValueError("Private workers require the managed Linux root supervisor")
    if owned_processes(args.uid):
        raise RuntimeError("Private UID is already occupied")
    root = args.workspace.parent
    if args.state_dir != root / "state" or args.prompt_file != args.state_dir / "TASK.md":
        raise ValueError("Worker paths must belong to one managed staging root")
    env = {k: os.environ[k] for k in ("PATH", "CORSI_MODEL_API_KEY", "CORSI_MODEL_BASE_URL") if k in os.environ}
    request = None if args.probe else await native_request(args, env)
    root.chmod(0o711)
    for tree in (args.workspace, args.state_dir):
        for p in (tree, *tree.rglob("*")):
            if p.is_symlink():
                continue
            os.chown(p, args.uid, args.uid)
            p.chmod(0o700 if p.is_dir() else 0o600)
    temp = args.state_dir / "tmp"
    temp.mkdir(mode=0o700, exist_ok=True)
    os.chown(temp, args.uid, args.uid)
    env.update(
        HOME=str(args.state_dir),
        TMPDIR=str(temp),
        PYTHONDONTWRITEBYTECODE="1",
        USER=f"corsi-{args.uid}",
        LOGNAME=f"corsi-{args.uid}",
        PYTHONPATH="/opt/corsi/src:/opt/corsi",
        PYTHONUTF8="1",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        CORSI_GAME_PROBE_MAILBOX=str(args.state_dir / "probe"),
        CORSI_TANK_PROBE_MAILBOX=str(args.state_dir / "probe"),
    )
    run = ProcessRun()
    closed = False

    async def fence_detached_children():
        # A daemon may keep stdout open after its leader exits. Fence this
        # exclusively leased UID before waiting for pipe EOF or scope cleanup.
        while True:
            if run.process is not None and run.process.returncode is not None:
                reap(args.uid)
                return
            await asyncio.sleep(0.05)

    fence = asyncio.create_task(fence_detached_children())
    try:
        entry = "--relay-stage" if args.corsi_stage_tools and request else "--child"
        argv = [sys.executable, "-m", __package__ + ".cli", *sys.argv[1:], entry]
        stdout, stderr = await run.execute(
            argv,
            json.dumps(request).encode() if request else b"",
            cwd=args.workspace,
            env=env,
            timeout=args.timeout + 60,
            output_limit=32 * 1024 * 1024,
            fail_on_output_limit=True,
        )
        if not reap(args.uid):
            raise RuntimeError("Private UID still active before evidence capture")
        if request:
            raise RuntimeError(
                "Legacy JiuwenSwarm Process CLI isolated runner is retired; use ACP transport='acp' instead."
            )
        else:
            sys.stdout.buffer.write(stdout)
        sys.stderr.buffer.write(stderr)
    finally:
        closed = reap(args.uid)
        fence.cancel()
        await asyncio.gather(fence, return_exceptions=True)
        receipt = dict(
            uid=args.uid,
            cleanup_confirmed=closed,
            active_processes=owned_processes(args.uid),
            process_lifecycle=run.state,
        )
        write_state(args.state_dir, "resource-cleanup.json", json.dumps(receipt))
        progress_logger(__name__, sys.stdout).info("%s", json.dumps(dict(type="worker.cleanup", **receipt)))
    if not closed or not run.state.get("scope_closed") or run.process.returncode:
        raise RuntimeError("Private worker failed or resource cleanup was not confirmed")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("workspace", "state-dir", "prompt-file"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--uid", type=int, required=True)
    p.add_argument("--model", default="")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--corsi-stage-tools", type=Path)
    p.add_argument("--child", action="store_true")
    p.add_argument("--relay-stage", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--probe", type=Path, help="Offline isolation acceptance program")
    args = p.parse_args()
    if args.child:
        child(args)
    elif args.relay_stage:
        raise SystemExit(relay_stage(args))
    else:
        import fcntl

        if os.getuid() != 0 or args.uid < 20000:
            raise ValueError("A supervisor-owned private UID is required")
        leases = Path("/run/corsi-private/uid-leases")
        leases.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (leases / str(args.uid)).open("a") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            asyncio.run(supervise(args))


if __name__ == "__main__":
    main()
