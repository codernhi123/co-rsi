# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-independent source checkpoints and bounded, evidence-only attempt notes."""

import base64
import hashlib
import json
import math
import time
from pathlib import Path

from corsi.adapters.worker.agentic.workspace import strip_untracked_runtime_paths
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from


class AttemptJournal:
    def __init__(
        self,
        candidate,
        before,
        directory,
        record,
        call_id,
        *,
        max_bytes=67108864,
        ignore_untracked_runtime_paths=False,
    ):
        self.candidate, self.before, self.record, self.call_id = candidate, before, record, call_id
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700)
        self.max_bytes, self.used = max_bytes, 0
        self.ignore_untracked_runtime_paths = bool(ignore_untracked_runtime_paths)
        self.snapshots, self.entries = {}, []
        self.verified = None

    def capture(self, files, *, recoverable=True):
        if self.ignore_untracked_runtime_paths:
            files = strip_untracked_runtime_paths(self.before, files)
        if recoverable:
            for name in self.before.keys() | files.keys():
                if self.before.get(name) != files.get(name) and self.candidate.access(name) != "editable":
                    raise InvalidOperatorOutput("Checkpoint changed a non-editable path")
            content = {p: b for p, b in files.items() if self.candidate.access(p) == "editable"}
        else:
            content = dict(files)
        hashes = {p: hashlib.sha256(b).hexdigest() for p, b in sorted(content.items())}
        identity = hashlib.sha256(json.dumps([recoverable, hashes], sort_keys=True).encode()).hexdigest()
        if identity not in self.snapshots:
            size = sum(map(len, content.values()))
            stored = self.used + size <= self.max_bytes
            if stored:
                payload = dict(files={p: base64.b64encode(b).decode() for p, b in content.items()})
                (self.directory / (identity + ".json")).write_text(json.dumps(payload), encoding="utf8")
                self.record("attempt-source-" + identity, payload)
                self.used += size
            self.snapshots[identity] = dict(
                source_id=identity,
                stored=stored,
                recoverable=recoverable,
                paths=sorted(content),
                bytes=size,
                changed_paths=[
                    p for p in sorted(self.before.keys() | files.keys()) if self.before.get(p) != files.get(p)
                ][:12],
            )
        return identity

    def begin(self, files, kind, purpose="", *, recoverable=True):
        source = self.capture(files, recoverable=recoverable)
        entry = dict(
            sequence=len(self.entries) + 1,
            source_id=source,
            kind=str(kind)[:80],
            checkpoint_stored=self.snapshots[source]["stored"],
            purpose=redact_text(str(purpose)[:400], secrets_from()),
            status="pending",
            started_at=time.time(),
            evidence_scope="this request and these source bytes only",
        )
        self.entries.append(entry)
        self.record("attempt-trial-" + str(entry["sequence"]) + "-started", dict(entry))
        return entry

    def finish(self, entry, public):
        # Only machine facts enter shared notes; logs, arguments, secrets and private grading stay out.
        fields = (
            "available",
            "build_status",
            "correctness_status",
            "complete",
            "operator_matches",
            "elapsed_us",
            "case_id",
            "measurement_device",
            "reason",
            "score",
            "passed",
            "coverage",
            "validation_status",
            "task_id",
        )
        facts = {
            k: public[k] for k in fields if k in public and isinstance(public[k], (str, int, float, bool, type(None)))
        }
        facts = {
            k: (redact_text(v[:240], secrets_from()) if isinstance(v, str) else v)
            for k, v in facts.items()
            if not isinstance(v, float) or math.isfinite(v)
        }
        if isinstance(public.get("metrics"), dict):
            facts["metrics"] = {
                str(k)[:80]: v
                for k, v in list(public["metrics"].items())[:12]
                if isinstance(v, (int, float, bool)) and math.isfinite(v)
            }
        entry.update(status="finished", ended_at=time.time(), facts=facts)
        source = self.snapshots[entry["source_id"]]
        complete = (
            facts.get("build_status") == "passed"
            and facts.get("correctness_status") == "passed"
            and facts.get("complete") is True
            and facts.get("operator_matches") is True
        )
        if complete and source["stored"] and source["recoverable"]:
            self.verified = entry["source_id"]
        self.record("attempt-trial-" + str(entry["sequence"]) + "-result", dict(entry))

    def recover(self):
        if self.verified is None:
            return None
        files = dict(self.before)
        for name in list(files):
            if self.candidate.access(name) == "editable":
                del files[name]
        payload = json.loads((self.directory / (self.verified + ".json")).read_text(encoding="utf8"))
        files.update({p: base64.b64decode(b, validate=True) for p, b in payload["files"].items()})
        return files

    def summary(self):
        return dict(
            schema_version=1,
            call_id=self.call_id,
            source_count=len(self.snapshots),
            trial_count=len(self.entries),
            verified_checkpoint=self.verified,
            changed_paths=(self.snapshots[self.entries[-1]["source_id"]]["changed_paths"] if self.entries else []),
            records=[
                dict(
                    sequence=e["sequence"],
                    source_id=e["source_id"],
                    kind=e["kind"],
                    checkpoint_stored=e["checkpoint_stored"],
                    purpose=e["purpose"],
                    status=e["status"],
                    facts=e.get("facts", {}),
                )
                for e in self.entries[-12:]
            ],
            warning="Case results, timeouts and build failures do not refute a direction globally. "
            "Check source, regime and full receipts before reusing a conclusion.",
        )

    def publish(self, termination):
        summary = self.summary()
        summary["termination"] = termination
        self.record("attempt-index", summary)
        (self.directory / "index.json").write_text(json.dumps(summary), encoding="utf8")
        return summary
