# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the pinned Sierra SDK outside CO-RSI's Python environment."""

import subprocess
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.tau_bench import worker
from corsi.adapters.benchmark.tau_bench.benchmark import DEFAULT_JUDGE, GRADER, REVISION, identity, reward
from corsi.adapters.benchmark.tau_bench.catalog import DOMAINS, WORKFLOW, source_domain
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields, number, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage.archive import Archive, ArchiveError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

SCORED = ("agent_stop", "user_stop", "max_steps", "too_many_errors", "context_window_exceeded")
USAGE_LIMIT = 4096
TRIAL_LIMIT = 64 * 1024


def _read(path, *, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("Invalid tau file")
    value = load_json_strict(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("Invalid tau record")
    return value


def _billing(directory, *, finished):
    receipt = dict(provider="sierra", model="aggregate", granularity="aggregate",
                   usage=None, complete=False, call_count=None)
    try:
        data = _read(directory / "usage.json", limit=USAGE_LIMIT)
    except (ValueError, OSError):
        return receipt
    counts, calls = data.get("usage"), data.get("call_count")
    if not isinstance(counts, dict) or type(calls) is not int or calls < 1:
        return receipt
    known = {}
    for key in ("input_tokens", "output_tokens"):
        value = counts.get(key)
        if type(value) is int and value >= 0:
            known[key] = value
    complete = finished and data.get("complete") is True and len(known) == 2
    receipt.update(usage=known or None, complete=complete, call_count=calls if complete else None)
    return receipt


def _failure(directory, reason):
    return AdapterError(reason, fatal=True, facts={"token_usage": _billing(directory, finished=False)})


def guidance(candidate, domain):
    files = [candidate / "prompt.md", candidate / "skills/common/SKILL.md",
             candidate / "skills" / source_domain(domain) / "SKILL.md"]
    parts = []
    for path in files:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
            raise AdapterError("Invalid tau guidance file", fatal=False)
        try:
            content = path.read_text(encoding="utf-8")
            parts.append(text(content, "guidance"))
        except (OSError, ValueError) as exc:
            raise AdapterError("Invalid tau guidance file", fatal=False) from exc
    return "\n\n".join(parts)


class TauTarget:
    metering = "external"
    retry_safe = False
    execution_timeout = 3600
    grader_id = GRADER

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = fields(config, {"timeout": 3600, "provider": "openai", "judge_model": DEFAULT_JUDGE},
                         required=("python", "agent_model", "user_model"))
        for key in ("python", "agent_model", "user_model", "judge_model", "provider"):
            text(options.get(key), key)
        # Preserve virtualenv interpreter symlinks.
        root = Path.cwd() if base_dir is None else Path(base_dir)
        options["python"] = str((root / options.get("python")).absolute())
        number(options.get("timeout"), "timeout")
        return options

    @staticmethod
    def input_resources(config):
        return [dict(field="python", path=config.get("python"), kind="file")]

    @classmethod
    def from_runtime(cls, config, runtime):
        conditions = runtime.get("conditions")
        if conditions.get("grader_id") != GRADER or conditions.get("revision") != REVISION:
            raise ValueError("Expected Sierra v1.0.1")
        options = cls.normalize_config(config, base_dir=Path.cwd())
        if conditions.get("judge_model") != options.get("judge_model"):
            raise ValueError("Tau judge model differs from benchmark evaluation conditions")
        return cls(options, runtime)

    def __init__(self, config, runtime):
        self.config = config
        self.execution_timeout = config.get("timeout")
        self.conditions = runtime.get("conditions")
        self.directory = Path(runtime.get("directory"))
        self.run_id = runtime.get("run_id")

    def _run(self, request, timeout):
        with TemporaryDirectory(prefix="tau-trial-") as tmp:
            directory = Path(tmp)
            try:
                process = subprocess.run(
                    [self.config.get("python"), "-I", worker.__file__], cwd=tmp, input=encode(request),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
                )
            except subprocess.TimeoutExpired:
                raise _failure(directory, f"Sierra worker timed out after {timeout}s") from None
            except OSError as exc:
                raise _failure(directory, f"Sierra interpreter failed (errno {exc.errno})") from None
            if process.returncode:
                reason = worker.ERRORS.get(process.returncode, "unexpected worker exit")
                raise _failure(directory, f"Sierra {reason} (exit {process.returncode})")
            try:
                trial = _read(directory / "trial.json", limit=TRIAL_LIMIT)
            except (OSError, ValueError):
                raise _failure(directory, "Invalid Sierra trial artifact") from None
            trial["token_usage"] = _billing(directory, finished=True)
            return trial

    @staticmethod
    def _validate(trial):
        reason = trial.get("termination")
        facts = {"token_usage": trial.get("token_usage")}
        if reason not in SCORED:
            known = ("agent_error", "user_error", "timeout", "infrastructure_error", "unexpected_error")
            label = reason if reason in known else "unknown"
            raise AdapterError(f"Unscored tau termination: {label}", fatal=label != "agent_error", facts=facts)
        messages = trial.get("messages")
        if type(messages) is not int or messages < 0:
            raise AdapterError("Invalid Sierra message count", fatal=True, facts=facts)
        try:
            return reward(trial.get("reward"))
        except AdapterError as exc:
            raise AdapterError(str(exc), fatal=True, facts=facts) from exc

    def execute(self, snapshot_id, task, *, timeout):
        started = time.monotonic()
        public = task.public_input
        domain = public.get("domain")
        if domain not in (*DOMAINS, WORKFLOW) or domain not in self.conditions.get("domains"):
            raise AdapterError("Unknown tau domain", fatal=True)
        expected = digest(encode([GRADER, REVISION, public, task.task_id, task.split]))
        if public.get("mode") != self.conditions.get("mode") or task.content_id != expected:
            raise AdapterError("Changed tau input", fatal=True)
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "tau-candidate"), create=False)
        with store.materialize(store.load(snapshot_id)) as candidate:
            advice = guidance(candidate, domain)
        request = dict(public, task_id=task.task_id, split=task.split, root=self.conditions.get("root"),
                       guidance=advice, seed=((task.seed or 0) + task.repetition) % (2 ** 32),
                       agent_model=self.config.get("agent_model"), user_model=self.config.get("user_model"),
                       judge_model=self.config.get("judge_model"),
                       provider=self.config.get("provider"))
        trial = self._run(request, min(number(timeout, "timeout"), self.execution_timeout))
        score = self._validate(trial)
        receipt = dict(identity=identity(task, snapshot_id, request["judge_model"]), reward=score)
        try:
            archive = Archive(self.directory / "target-outputs", self.run_id)
            ref = archive.write_artifact(f"tau/{uuid.uuid4().hex}.json", encode(receipt))
        except (ArchiveError, OSError) as exc:
            raise AdapterError("Cannot publish tau receipt", fatal=True,
                               facts={"token_usage": trial.get("token_usage")}) from exc
        ref = dict(ref, path=f"target-outputs/{ref.get('path')}")
        output = dict(domain=domain, termination=trial.get("termination"), messages=trial.get("messages"),
                      components=trial.get("components", {}))
        return dict(status="completed", output=output, artifacts=[ref], result_artifacts={"tau_trial": ref},
                    token_usage=trial.get("token_usage"), elapsed=time.monotonic() - started)
