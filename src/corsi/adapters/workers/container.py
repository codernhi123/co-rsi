# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ask and Scope-controlled edit through the Harness Broker."""

import asyncio
import os
import shutil
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.shared.broker_task import run_task
from corsi.adapters.shared.candidate_artifact import pack_candidate_files
from corsi.adapters.workers.workspace.staging import edit_scoped
from corsi.substrate.metering.external_agent_meter import external_agent_call
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.environment import environment_value


class CandidateWorkerError(RuntimeError):
    """Recoverable error raised when a dynamic candidate Worker fails."""

    recoverable = True


class ContainerWorker:
    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.records = []

    @classmethod
    def liteagent(cls, llm, config):
        worker = cls()
        worker.__dict__.update(
            name="liteagent",
            llm_config=llm,
            timeout=config["timeout"],
            container_image=config["container_image"],
            max_turns=config["max_turns"],
            max_calls=config.get("max_calls"),
            upstream_stream=config.get("upstream_stream", False),
        )
        return worker

    worker_label = "Container"

    def _record(self, operation):
        record = dict(
            usage_role="worker",
            operation=operation,
            usage=UsageStats(usage_unknown=True),
            output="",
            error=None,
            execution_completed=False,
            committed=False,
            changed_paths=[],
            written_paths=[],
        )
        self.records.append(record)
        return record

    async def _invoke(
        self,
        stage,
        prompt,
        record,
        *,
        history_query=None,
        worker_snapshot_id=None,
        worker_source_artifact=None,
        worker_entry=None,
    ):
        call = external_agent_call.get()
        context = (
            dict(run_id=call[0], task_id=call[1], execution_id=call[1])
            if call
            else {
                "run_id": os.environ.get("CORSI_WORKER_RUN_ID", "standalone-worker"),
            }
        )
        try:
            answer, steps, usage, error = await run_task(
                self,
                stage,
                prompt,
                context,
                worker_operation=record["operation"],
                worker_scope=record.get("editable_rules"),
                **({"history_query": history_query} if history_query is not None else {}),
                **({"worker_source_artifact": worker_source_artifact} if worker_source_artifact is not None else {}),
                **({"worker_snapshot_id": worker_snapshot_id} if worker_snapshot_id is not None else {}),
                **({"worker_entry": worker_entry} if worker_entry is not None else {}),
            )
        except asyncio.CancelledError as exc:
            partial = getattr(exc, "target_result", None)
            if partial is not None:
                _, steps, usage, _ = partial
                record.update(trace_events=steps, usage=usage)
            record.update(cancelled=True, error=f"{self.worker_label} Worker cancelled")
            raise
        except Exception as error:
            record["error"] = str(error)
            raise
        record.update(output=answer, trace_events=steps, usage=usage, error=error)
        if error:
            if str(error).startswith("CandidateWorkerError:"):
                raise CandidateWorkerError(error)
            raise RuntimeError(error)
        record["execution_completed"] = True
        return answer

    async def aask(self, prompt):
        record = self._record("ask")
        with TemporaryDirectory(prefix=f"corsi-{self.name}-ask-") as temporary:
            return await self._invoke(Path(temporary), prompt, record)

    async def aedit(
        self,
        checkout_dir,
        instruction,
        scope,
        *,
        history_query=None,
        worker_snapshot_id=None,
        worker_source_artifact=None,
        worker_source_files=None,
        worker_entry=None,
    ):
        record = self._record("edit")
        if worker_snapshot_id is not None:
            record["worker_snapshot_id"] = worker_snapshot_id
        artifact_dir = environment_value("CORSI_CANDIDATE_WORKER_ARTIFACTS")
        needs_pack = worker_source_artifact is None and worker_source_files is not None
        if needs_pack and not artifact_dir and not getattr(self, "container_image", None):
            raise ValueError("Candidate worker source files require CORSI_CANDIDATE_WORKER_ARTIFACTS or container mode")
        temp_ctx = (
            TemporaryDirectory(prefix="corsi-candidate-artifacts-")
            if needs_pack and not artifact_dir
            else nullcontext(None)
        )
        with temp_ctx as tmp_artifacts:
            if needs_pack:
                worker_source_artifact = pack_candidate_files(worker_source_files, artifact_dir or tmp_artifacts)
            try:
                return await edit_scoped(
                    checkout_dir,
                    instruction,
                    scope,
                    record,
                    lambda stage, prompt: self._invoke(
                        stage,
                        prompt,
                        record,
                        history_query=history_query,
                        worker_snapshot_id=worker_snapshot_id,
                        worker_source_artifact=worker_source_artifact,
                        worker_entry=worker_entry,
                    ),
                    lambda: [self.llm_config.get("api_key"), self.llm_config.get("base_url")],
                )
            except RuntimeError as error:
                if record.get("validation_error_type") == "CandidateWorkerError":
                    raise CandidateWorkerError(str(error)) from None
                raise


def restore_workspace(root, files):
    """Restore the exported Worker stage before the caller verifies Scope."""
    from corsi.substrate.sandbox.payload import decode_files, relative_path

    returned = {}
    for name, data in decode_files(files).items():
        if not name.startswith("workspace/"):
            raise ValueError("Broker Worker result escaped its workspace")
        returned[relative_path(name.removeprefix("workspace/"))] = data
    for path in root.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    for name, data in returned.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
