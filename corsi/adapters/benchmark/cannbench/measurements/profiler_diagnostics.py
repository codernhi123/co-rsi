"""Bounded storage-failure evidence from the current profiler's device logs."""

import json
import posixpath
import re
import shlex
import sys
from pathlib import Path

STORAGE_ERROR = re.compile(
    r"Available volume:.*Data will not be collected|No space left on device|Disk quota exceeded", re.I
)


def storage_logs(root):
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return []
    lines = []
    for path in sorted(root.rglob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:32]:
        if path.is_symlink():
            continue
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            text = stream.read(65536).decode("utf-8", errors="replace")
        for line in text.splitlines():
            if STORAGE_ERROR.search(line):
                lines.append(line[:1024])
                if len(lines) == 8:
                    return lines
    return lines


def attach_storage_failure(benchmark, values, tool_path, value, remaining):
    if value.get("available") or value.get("correctness_status") != "passed":
        return
    from corsi.contracts.benchmark import AdapterError

    config = benchmark.config["eval"]
    try:
        if config["kind"] == "ssh":
            from corsi.adapters.target.cannbench.client import _ssh_binary

            command = (
                "python3 -I "
                + shlex.quote(posixpath.join(tool_path, "profiler_diagnostics.py"))
                + " "
                + shlex.quote(posixpath.join(values["reports"], "device-logs"))
            )
            reply = _ssh_binary(config, command, timeout=min(10, remaining()))
            if reply.get("code") != 0 or reply.get("timed_out") or len(reply["stdout"]) > 16384:
                return
            lines = json.loads(reply["stdout"])
        else:
            lines = storage_logs(Path(values["reports"]) / "device-logs")
        if not isinstance(lines, list) or not lines or len(lines) > 8:
            return
        if any(not isinstance(line, str) or len(line) > 1024 or not STORAGE_ERROR.search(line) for line in lines):
            return
        from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log
        from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

        previous = value.get("failure_log", {})
        log = failure_log(
            redact_text(previous.get("text", "") + "\n" + "\n".join(lines), secrets_from(config)), "profiling"
        )
        log["truncated"] |= previous.get("truncated") is True
        for key in ("exit_code", "timed_out"):
            if key in previous:
                log[key] = previous[key]
        value.update(
            reason="profiler_storage_exhausted",
            profiler_diagnostics=dict(
                category="storage_exhausted",
                message="Profiler storage is unavailable; release space before submitting another probe.",
            ),
            failure_log=log,
        )
    except (OSError, ValueError, TypeError, RuntimeError, AdapterError):
        # Optional evidence collection cannot erase the original measurement failure.
        return


if __name__ == "__main__":
    json.dump(storage_logs(sys.argv[1]), sys.stdout)
