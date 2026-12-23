# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Incremental, read-only view of a run's committed facts and observations."""

from datetime import datetime
from pathlib import Path

from corsi.report.records import RunContext, _run_id, evaluation_progress
from corsi.substrate.storage.archive import Archive, ArchiveError
from corsi.substrate.storage.run_events import RunEvents
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.substrate.telemetry.observation_stream import ObservationCursor


class LiveRun:
    """Read new formal and observation pages and rebuild durable item counts."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.service = None
        self.formal = self.observed = None
        self.archive_stamp = None
        self.evaluations = {}
        self.evaluation_refs = {}
        self.evaluation_times = {}
        self.context = RunContext(self.directory)

    def _open(self):
        path = self.directory / "archive.jsonl"
        if path.is_symlink() or not path.is_file():
            return
        run_id = _run_id(self.directory)
        if not run_id:
            return
        snapshots = {}
        if (self.directory / "snapshots").is_dir():
            snapshots[run_id] = SnapshotStore(self.directory, FileRules(lambda _: True, "view"), create=False)
        archive = Archive(self.directory, run_id, snapshots=snapshots, read_only=True)
        self.service = RunEvents(archive)
        self.observed = ObservationCursor(run_id)

    def _formal_events(self):
        archive = self.service.archive
        stamp = archive.path.stat()
        revision = stamp.st_ino, stamp.st_size, stamp.st_mtime_ns
        if revision == self.archive_stamp:
            return
        archive.reload()
        while True:
            rows, self.formal = self.service.read_events(self.formal)
            for row in rows:
                event = row["event"]
                if event["kind"] == "evaluation_recorded":
                    identity = event["evaluation_id"]
                    self.evaluation_refs[identity] = event["artifacts"]
                    if event.get("source") != "legacy" and event.get("observed_at"):
                        self.evaluation_times[identity] = datetime.fromisoformat(event["observed_at"]).timestamp()
                yield self.context.project(event)
            if len(rows) < 100:
                break
        self.archive_stamp = revision

    def _observations(self):
        while True:
            rows, self.observed = self.service.read_events(self.observed)
            yield from rows
            if len(rows) < 100:
                return

    def read(self):
        """Return independent streams, even when one stream has a read gap."""
        if self.service is None:
            self._open()
        if self.service is None:
            return [], [], []
        formal, observations = [], []
        try:
            formal.extend(self._formal_events())
        except (ArchiveError, OSError, ValueError):
            pass
        try:
            observations.extend(self._observations())
        except (AttributeError, OSError, ValueError):
            # Resume at the first available segment after expiration. A damaged
            # segment can't prevent durable evaluation progress from being read.
            from corsi.report.records import page

            cursor = dict(
                run_id=self.observed.run_id,
                stream="observations",
                file=f"events-{self.observed.segment:08d}.jsonl",
                offset=self.observed.offset,
            )
            result = page(self.directory, stream="observations", cursor=cursor)
            observations.extend(result["events"])
            end = result["cursor"]
            self.observed = ObservationCursor(end["run_id"], segment=int(end["file"][7:15]), offset=end["offset"])
        return (
            formal,
            observations,
            evaluation_progress(
                self.directory,
                self.service.archive.run_id,
                references=self.evaluation_refs,
                recorded_times=self.evaluation_times,
                cache=self.evaluations,
                history=True,
            ),
        )
