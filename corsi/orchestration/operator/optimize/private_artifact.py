"""Role-private artifact views, fresh workers and durable per-role evidence files."""

import copy
import dataclasses
import gzip
import json
import shutil
from pathlib import Path

from corsi.contracts.models import DiagnosisReport, to_plain_data
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator._artifact_task import files_of, instructions, matches, roles
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator


class PrivateView:
    def __init__(self, candidate, files, role):
        self.candidate, self.role = candidate, role
        self.supervisor_files = files
        self.files = {
            p: b
            for p, b in files.items()
            if p.startswith("context/") or any(matches(p, pattern) for pattern in role["editable"])
        }

    @property
    def parent_id(self):
        return self.candidate.parent_id

    def list_paths(self):
        return tuple(self.files)

    def access(self, path):
        if any(matches(path, p) for p in self.role["editable"]):
            return "editable" if self.candidate.access(path) == "editable" else "readonly"
        return "readonly" if path in self.files else "noaccess"

    def read_bytes(self, path):
        if self.access(path) == "noaccess":
            raise PermissionError("Another role's source is private")
        return self.files[path]

    def write_bytes(self, path, content):
        if self.access(path) != "editable":
            raise InvalidOperatorOutput("Private role cannot modify this path")
        self.files[path] = content

    def delete(self, path):
        if self.access(path) != "editable":
            raise InvalidOperatorOutput("Private role cannot delete this path")
        del self.files[path]


class PrivateArtifactAgent(AgenticMutator):
    benchmark_tools_for_filter = False

    session_scope = None

    @staticmethod
    def state_file(path, state, *, base=None):
        anchor = state if base is None else base
        try:
            relative = path.relative_to(anchor)
        except ValueError:
            return False
        if not relative.parts or not path.is_file() or path.is_symlink():
            return False
        current = anchor
        for part in relative.parts[:-1]:
            current = current / part
            if current.is_symlink():
                return False
        return True

    @staticmethod
    def _native_worker_usage(payload, call_id):
        if not isinstance(payload, dict):
            return None
        turns = payload.get("turns")
        if not isinstance(turns, list) or not turns:
            return None
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        calls = 0
        missing_usage_calls = 0
        for turn in turns:
            if not isinstance(turn, dict):
                missing_usage_calls += 1
                continue
            usage = turn.get("usage")
            model_calls = usage.get("model_calls") if isinstance(usage, dict) else None
            if not isinstance(model_calls, list):
                missing_usage_calls += 1
                continue
            for item in model_calls:
                calls += 1
                entry = item.get("usage") if isinstance(item, dict) else None
                if not isinstance(entry, dict):
                    missing_usage_calls += 1
                    continue
                prompt_val = entry.get("prompt_tokens")
                completion_val = entry.get("completion_tokens")
                if not isinstance(prompt_val, int) or prompt_val < 0:
                    missing_usage_calls += 1
                    continue
                if not isinstance(completion_val, int) or completion_val < 0:
                    missing_usage_calls += 1
                    continue
                reported_total = entry.get("total_tokens")
                computed_total = prompt_val + completion_val
                if isinstance(reported_total, int) and reported_total != computed_total:
                    missing_usage_calls += 1
                    continue
                input_tokens += prompt_val
                output_tokens += completion_val
                total_tokens += computed_total
        if calls == 0 and missing_usage_calls == 0:
            return None
        return dict(
            native_session_id=str(call_id),
            sequence=0,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            calls=calls,
            missing_usage_calls=missing_usage_calls,
            complete=calls > 0 and missing_usage_calls == 0,
            source="native_edit.liteagent",
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        config = dict(config)
        history = Path(config.pop("history_directory"))
        if not history.is_absolute():
            history = Path(base_dir) / history
        uid_base = config.pop("uid_base", 21000)
        if uid_base is not None and (type(uid_base) is not int or uid_base < 20000):
            raise ValueError("Private worker UID base must be >=20000")
        result = super().normalize_config(config, base_dir=base_dir)
        if result["sandbox"]["profile"] != "process":
            raise ValueError("Private artifact worker uses mandatory UID/Landlock isolation")
        result.update(history_directory=str(history.resolve()), uid_base=uid_base)
        return result

    def __init__(self, history_directory, uid_base=21000, **config):
        super().__init__(**config)
        self.history_directory, self.uid_base = Path(history_directory), uid_base

    def delivery_instructions(self, ctx):
        return (
            self.task_instructions + "\nThis is a fresh worker for one round. Only your own source and "
            "history are visible. Use the authorized private practice tools for opponent matches; "
            "opponent policies and their trajectories are never provided. "
            "All child jobs must finish before delivery."
        )

    def session_service(self, workspace, state, candidate, ctx):
        from corsi.orchestration.operator.optimize.agentic_mutator import service_factory

        reference = self.config.get("session_service")
        if reference is None:
            return None
        return service_factory(reference)(
            workspace,
            state,
            candidate,
            ctx,
            reference["config"],
            timeout=self.config["timeout"],
            max_bytes=self.config["max_product_bytes"],
            uid=self.private_uid,
        )

    history_attempts = 3
    history_practices = 3

    def history_prompt(self, ctx, state):
        index = self.role_history / "index.json"
        prior = json.loads(index.read_text()) if index.exists() else dict(role=self.role["id"], attempts=[])
        prior["latest_feedback"] = self.feedback
        index.write_text(json.dumps(prior, ensure_ascii=False))
        target = state.parent / "history"
        target.mkdir(mode=0o755)
        # Bound each fresh worker view; the complete canonical history stays
        # supervisor-owned. Never link files: chmod must not alter the archive.
        directories = sorted(
            (p for p in self.role_history.iterdir() if p.is_dir() and not p.is_symlink() and p.name != "practice"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
        )
        recent = directories[-self.history_attempts:]
        view = dict(
            prior,
            visible_attempts=[p.name for p in recent],
            history_policy=dict(attempts=self.history_attempts, practices=self.history_practices),
            summary=[],
        )
        for directory in directories:
            entry = dict(attempt=directory.name)
            for name in ("delivery-status.json", "failure.json"):
                path = directory / name
                if self.state_file(path, state, base=self.role_history):
                    try:
                        value = json.loads(path.read_bytes())
                        if not isinstance(value, dict):
                            raise ValueError("History status must be an object")
                    except (OSError, ValueError):
                        # Interrupted optional evidence must not poison every
                        # later worker. Preserve the original file for diagnosis.
                        entry[name] = dict(unreadable=True)
                        continue
                    entry[name] = {k: value[k] for k in ("status", "error", "feedback") if k in value}
            view["summary"].append(entry)
        for directory in recent:
            for path in directory.rglob("*"):
                if self.state_file(path, state, base=self.role_history):
                    destination = target / path.relative_to(self.role_history)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, destination)
        practice = self.role_history / "practice"
        if practice.is_dir() and not practice.is_symlink():
            paths = sorted(
                (p for p in practice.iterdir() if self.state_file(p, state, base=self.role_history)),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
            )[-self.history_practices:]
            for path in paths:
                destination = target / "practice" / path.name
                destination.parent.mkdir(exist_ok=True)
                shutil.copyfile(path, destination)
        (target / "index.json").write_text(json.dumps(view, ensure_ascii=False))
        dir_mode = 0o555 if getattr(self, "private_uid", None) is not None else 0o755
        for path in target.rglob("*"):
            path.chmod(dir_mode if path.is_dir() else 0o444)
        target.chmod(dir_mode)
        state_view = getattr(ctx, "state", None)
        records = [to_plain_data(h) for h in state_view.records()] if state_view is not None else []
        return (
            f"YOUR OWN READONLY HISTORY: {target}. Read index.json for all attempt outcomes and "
            "the latest complete attempts/practices. Use Python gzip to read .gz files. "
            + json.dumps(records, ensure_ascii=False)
        )

    def record_delivery(self, candidate, before, workspace, state, log, result, ctx):
        from corsi.adapters.worker.agentic.workspace import scan

        try:
            observed = scan(workspace, self.config["max_product_bytes"])
        except InvalidOperatorOutput:
            observed = before
        self.archive_attempt(observed, state, log, ctx)
        receipt = state / "fresh-receipt.json"
        native_worker = state / "native-worker.json"
        if self.state_file(receipt, state):
            usage = json.loads(receipt.read_text()).get("usage")
            if usage:
                ctx.record("native-usage", usage)
        elif self.state_file(native_worker, state):
            try:
                worker_payload = json.loads(native_worker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                worker_payload = None
            usage = self._native_worker_usage(worker_payload, ctx.call_id)
            if usage:
                ctx.record("native-usage", usage)
        attempt = self.role_history / ctx.call_id.replace(":", "_")
        (attempt / "delivery-status.json").write_text(json.dumps(result))

    def archive_attempt(self, files, state, log, ctx):
        from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

        attempt = self.role_history / ctx.call_id.replace(":", "_")
        attempt.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path, data in files.items():
            if any(matches(path, p) for p in self.role["editable"]):
                output = attempt / "source" / path
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(data)
        for name in (
            "resource-cleanup.json",
            "fresh-receipt.json",
            "native-worker.json",
            "TASK.md",
            "native-protocol.jsonl",
            "native-stderr.txt",
        ):
            path = state / name
            if self.state_file(path, state):
                (attempt / name).write_text(redact_text(path.read_text(), secrets_from()), encoding="utf-8")
        if self.state_file(log, state):
            (attempt / "agent.log.gz").write_bytes(
                gzip.compress(redact_text(log.read_text(errors="replace"), secrets_from()).encode(), mtime=0)
            )
        for index, path in enumerate(sorted((state / "fresh-conversation").rglob("history.jsonl"))):
            if not self.state_file(path, state):
                continue
            (attempt / f"conversation-{index}.jsonl.gz").write_bytes(
                gzip.compress(redact_text(path.read_text(errors="replace"), secrets_from()).encode(), mtime=0)
            )
        (self.role_history / "index.json").write_text(
            json.dumps(
                dict(
                    role=self.role["id"],
                    attempts=sorted(p.name for p in self.role_history.iterdir() if p.is_dir()),
                    latest_feedback=self.feedback,
                ),
                ensure_ascii=False,
            )
        )

    def optimize(
        self,
        candidate,
        diagnosis,
        ctx,
        *,
        shared_workspace=None,
        evolution_tree=None,
        stage_notes=None,
        coevolution_handoff=None,
    ):
        files = files_of(candidate)
        entries = roles(files, ctx.config.get("num_agents"), access=candidate.access)
        index = next(i for i, r in enumerate(entries) if r["id"] == ctx.config["agent_id"])
        role = entries[index]
        bound = copy.copy(self)
        bound.role = role
        bound.private_uid = None if self.uid_base is None else self.uid_base + index
        bound.role_history = self.history_directory / ctx.config["run_id"] / role["id"]
        bound.role_history.mkdir(parents=True, exist_ok=True, mode=0o700)
        raw = json.loads(diagnosis.summary)
        previous = raw.get("previous_round")
        bound.feedback = (
            None
            if not previous
            else dict(round=previous["round"], decision=previous.get("decisions", {}).get(role["id"]))
        )
        bound.task_instructions = instructions(files)
        bound.config = copy.deepcopy(self.config)
        bound.config["objective"] = role["objective"]
        if bound.private_uid is not None:
            bound.config["agent"]["args"] += ["--uid", str(bound.private_uid)]
        agent_cfg = bound.config.get("agent") or {}
        agent_args = list(agent_cfg.get("args") or [])
        if agent_cfg.get("backend") == "command" and agent_args[:2] == ["-m", "corsi.adapters.worker.native_edit"]:
            if "--agent-id" not in agent_args:
                agent_args += ["--agent-id", role["id"]]
            if "--editable" not in agent_args:
                for pattern in role.get("editable") or ():
                    agent_args += ["--editable", pattern]
            bound.config["agent"]["args"] = agent_args
        if bound.config.get("session_service") is not None:
            bound.config["session_service"]["config"]["history_directory"] = str(bound.role_history)
        view = PrivateView(candidate, files, role)
        safe_diagnosis = DiagnosisReport(
            diagnosis.parent_snapshot_id,
            json.dumps(dict(objective=role["objective"], previous_round=bound.feedback), ensure_ascii=False),
        )
        safe_ctx = dataclasses.replace(
            ctx,
            config=dict(
                ctx.config,
                scope=json.dumps(
                    dict(
                        editable_globs=role["editable"],
                        readonly_globs=["context/**"],
                        no_access="Other roles and their history are private",
                    )
                ),
            ),
        )
        try:
            merged_notes = {"agent_id": role["id"], "group_round": ctx.config.get("group_round")}
            if stage_notes:
                merged_notes = {**stage_notes, **merged_notes}
            AgenticMutator.optimize(
                bound,
                view,
                safe_diagnosis,
                safe_ctx,
                shared_workspace=shared_workspace,
                evolution_tree=evolution_tree,
                stage_notes=merged_notes,
                coevolution_handoff=coevolution_handoff,
            )
        except BaseException as error:
            failed = bound.role_history / ctx.call_id.replace(":", "_")
            failed.mkdir(parents=True, exist_ok=True)
            (failed / "failure.json").write_text(json.dumps(dict(error=type(error).__name__, feedback=bound.feedback)))
            raise
        # Hidden opponent files stay in the parent, never in the staged worker view.
        for path in set(files) | set(view.files):
            if view.access(path) != "editable" or files.get(path) == view.files.get(path):
                continue
            candidate.write_bytes(path, view.files[path]) if path in view.files else candidate.delete(path)
