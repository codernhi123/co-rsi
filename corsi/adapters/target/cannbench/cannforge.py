# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Drive the RSIagent ``cannforge`` outer script for one CANNBench operator.

The agent body (Workswarm/Pi/Mini-Agent inside the experience container) is not
modified. This adapter only supplies the platform-owned seed bundle
(``brief.md``) and projects the resulting operator directory back into the run
archive.

The adapter invokes the RSIagent CLI in a private shadow workspace:

    node --experimental-strip-types src/cli.ts cannforge \\
        --workspace <shadow> --task level1/exp --rounds N --agent-mode single \\
        --docker-image rsi-cannbench:clean --json-out <shadow>/cannforge-result.json
"""

import json
import time
import uuid
from pathlib import Path

from corsi.adapters.benchmark.cannbench.benchmark import dataset_revision, scan_operators
from corsi.adapters.shared.project_bundle import digest, pack
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text
from corsi.substrate.process.command import run
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

BRIEF_FILE = "brief.md"


class CannforgeAgent:
    metering = "none"
    execution_timeout = 5400
    retry_safe = False
    requires_usage = False

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                rsi_root="",
                mode="agent",
                agent_mode="single",
                rounds=1,
                attempts=1,
                image="rsi-cannbench:clean",
                node="node",
                timeout=5400,
            ),
            ("dataset_root",),
        )
        result["dataset_root"] = _path(result["dataset_root"], base_dir, "dataset_root")
        if not isinstance(result["rsi_root"], str):
            raise ConfigurationError("rsi_root", "Expected text")
        result["rsi_root"] = (
            _path(result["rsi_root"], base_dir, "rsi_root") if result["rsi_root"].strip() else ""
        )
        if result["mode"] != "agent":
            raise ConfigurationError("mode", "Expected agent")
        if not result["rsi_root"]:
            raise ConfigurationError("rsi_root", "Agent mode requires the RSIagent checkout")
        if result["agent_mode"] not in ("single", "dual"):
            raise ConfigurationError("agent_mode", "Expected one of: single, dual")
        integer(result["rounds"], "rounds", 1)
        if result["rounds"] > 100:
            raise ConfigurationError("rounds", "Expected at most 100 rounds")
        integer(result["attempts"], "attempts", 1)
        if result["attempts"] > 5:
            raise ConfigurationError("attempts", "Expected at most 5 M0 attempts")
        text(result["image"], "image")
        text(result["node"], "node")
        number(result["timeout"], "timeout")
        return result

    @classmethod
    def from_runtime(cls, config, runtime):
        config = cls.normalize_config(config, base_dir=None)
        revision = dataset_revision(scan_operators(config["dataset_root"]))
        if runtime["conditions"].get("dataset_full_revision") != revision:
            raise ValueError("CANNBench dataset revision changed since preparation")
        from corsi.adapters.target.cannbench.execution import CannBenchExecution

        value = cls(runtime["directory"], runtime["run_id"], config)
        value.execution = CannBenchExecution.from_runtime(runtime)
        measurement = value.execution.config["eval"]
        value.execution_timeout += measurement["timeout"] if measurement else 0
        return value

    def __init__(self, directory, run_id, config):
        self.directory, self.run_id, self.config = Path(directory), run_id, config
        self.execution_timeout = config["timeout"]
        self.execution = None

    def execute(self, snapshot_id, task, *, timeout):
        started = time.monotonic()
        if self.execution is None:
            raise ValueError("CANN Target requires a prepared measurement binding")
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "cannbench-seed"), create=False)
        snapshot = store.load(snapshot_id)
        workspace = self.directory / "target-workspaces" / uuid.uuid4().hex
        workspace.mkdir(parents=True, exist_ok=True)
        with store.materialize(snapshot) as resources:
            brief_path = Path(resources) / BRIEF_FILE
            if not brief_path.is_file():
                raise ValueError(f"Seed snapshot is missing {BRIEF_FILE}")
            brief = brief_path.read_text(encoding="utf-8")
        result = self._agent(task, brief, workspace, started, timeout)
        if result["status"] == "completed":
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("CANN Target exhausted its execution deadline before measurement")
            project = result["output"]["project"]
            receipt = self.execution.score_project(
                snapshot_id, task, (self.directory / project["path"]).read_bytes(), project, timeout=remaining,
            )
            result["score_receipt"] = receipt
            result["artifacts"] = list(result["artifacts"]) + [
                ref for ref in receipt["artifacts"] if ref not in result["artifacts"]
            ]
            result["elapsed"] = time.monotonic() - started
        return result

    def _agent(self, task, brief, workspace, started, timeout):
        shadow = workspace / "workspace"
        task_dir = shadow / "cann-bench" / "tasks" / task.public_input["spec_dir"]
        task_dir.mkdir(parents=True, exist_ok=True)
        templates = shadow / ".rsi" / "templates"
        templates.mkdir(parents=True, exist_ok=True)
        (templates / "liteagent.json").write_text(
            json.dumps(
                dict(objective=brief, docker=dict(image=self.config["image"])),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        summary_file = shadow / "cannforge-result.json"
        command = [
            self.config["node"],
            "--experimental-strip-types",
            "src/cli.ts",
            "cannforge",
            "--workspace",
            str(shadow),
            "--task",
            task.task_id,
            "--rounds",
            str(self.config["rounds"]),
            "--attempts",
            str(self.config["attempts"]),
            "--agent-mode",
            self.config["agent_mode"],
            "--docker-image",
            self.config["image"],
            "--json-out",
            str(summary_file),
        ]
        outcome = run(
            command,
            cwd=self.config["rsi_root"],
            timeout=min(timeout, self.execution_timeout),
        )
        summary = _read_json(summary_file)
        experiment_id = (summary or {}).get("experimentId") or _experiment_id(outcome["stdout"])
        project = _project_directory(shadow, experiment_id, task.task_id)
        slots = (summary or {}).get("slots")
        note = _slot_note(shadow, summary, experiment_id, task.task_id)
        evidence = dict(
            experiment_id=experiment_id,
            agent_mode=self.config["agent_mode"],
            rounds=self.config["rounds"],
            note=note,
            slots=slots if isinstance(slots, list) else [],
            log=_tail(outcome["stdout"], outcome["stderr"], outcome["code"], outcome["timed_out"]),
        )
        if project is None:
            evidence["reason"] = "Agent produced no operator directory" + (
                " before the deadline" if outcome["timed_out"] else ""
            )
            return self._failed(task, evidence, started)
        return self._result(task, project, evidence, started)

    def _result(self, task, project, evidence, started):
        reference = self._publish(f"target-outputs/{uuid.uuid4().hex}.tar.gz", pack(project))
        report = dict(
            evidence,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
            project=reference,
        )
        artifact = self._publish(
            f"target-outputs/{uuid.uuid4().hex}.json",
            json.dumps(report, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
        report["evidence"] = artifact
        return dict(
            status="completed",
            output=report,
            artifacts=[reference, artifact],
            elapsed=time.monotonic() - started,
        )

    def _failed(self, task, evidence, started):
        report = dict(
            evidence,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
        )
        artifact = self._publish(
            f"target-outputs/{uuid.uuid4().hex}.json",
            json.dumps(report, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
        return dict(
            status="failed",
            output=dict(report, evidence=artifact),
            artifacts=[artifact],
            elapsed=time.monotonic() - started,
        )

    def _publish(self, relative, data):
        """Persist candidate evidence inside the run directory without the archive log."""
        path = self.directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return dict(path=relative, sha256=digest(data))


def _slug(task_id):
    return "".join(
        character if character.isalnum() or character in "._-" else "-" for character in task_id
    )


def _path(value, base_dir, path):
    text(value, path)
    candidate = Path(value)
    if not candidate.is_absolute():
        if base_dir is None:
            raise ConfigurationError(
                path, "Absolute path is required when the base directory is unknown"
            )
        candidate = Path(base_dir) / candidate
    return str(candidate.resolve())


def _experiment_id(stdout):
    for line in reversed(stdout.splitlines()):
        if line.startswith("EXPERIMENT_ID="):
            return line.partition("=")[2].strip() or None
    return None


def _project_directory(shadow, experiment_id, task_id):
    if not experiment_id:
        return None
    artifacts = shadow / ".rsi" / "experiments" / experiment_id / "artifacts"
    if not artifacts.is_dir():
        return None
    slug = _slug(task_id)
    found = [path for path in artifacts.rglob("*") if path.is_dir() and path.name == slug]
    if not found:
        return None
    return min(found, key=lambda path: len(path.parts))


def _slot_note(shadow, summary, experiment_id, task_id):
    if isinstance(summary, dict) and isinstance(summary.get("note"), str):
        return summary["note"]
    if not experiment_id:
        return ""
    path = shadow / ".rsi" / "experiments" / experiment_id / "slots" / _slug(task_id) / "note.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _tail(stdout, stderr, code, timed_out):
    output_tail = (stdout or "")[-2000:] + (("\n" + stderr[-2000:]) if stderr else "")
    return f"exit={code} timed_out={timed_out}\n{output_tail}"
