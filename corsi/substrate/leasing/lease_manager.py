# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic SQLite-backed exclusive resource lease manager with verified release."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence

from corsi.substrate.execution.retry_policy import InfeasibleRequestError

from .probe_spi import (
    ProbeError,
    ResourceBusyError,
    ResourceProbe,
    ResourceRequest,
    ResourceSnapshot,
)
from .sqlite_ledger import LedgerError, SqliteLedger, StaleFenceError


def _normalize_id_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [str(x) for x in json.loads(raw)]


class SqliteResourceLeaseManager:
    """Fenced resource lease manager backed by a shared SQLite WAL ledger and ResourceProbe SPI."""

    def __init__(
        self,
        ledger: SqliteLedger,
        *,
        probes: dict[str, ResourceProbe] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ledger = ledger
        self._probes: dict[str, ResourceProbe] = dict(probes or {})
        self._clock = clock
        self._sleep = sleep

    def register_probe(self, probe: ResourceProbe) -> None:
        self._probes[probe.domain] = probe

    def get_probe(self, domain: str) -> ResourceProbe:
        probe = self._probes.get(domain)
        if probe is None:
            raise ProbeError(f"No ResourceProbe registered for domain {domain!r}")
        return probe

    @staticmethod
    def _ensure_resource_row(conn, domain: str, snap: ResourceSnapshot, ts: float) -> dict:
        row = conn.execute(
            "SELECT * FROM resource_leases WHERE domain = ? AND resource_id = ?",
            (domain, snap.resource_id),
        ).fetchone()
        if row is not None:
            return dict(row)
        conn.execute(
            """
            INSERT INTO resource_leases (
                domain, resource_id, state, host_id, device_type, updated_at
            ) VALUES (?, ?, 'available', ?, ?, ?)
            """,
            (domain, snap.resource_id, snap.host_id, snap.device_type, ts),
        )
        created = conn.execute(
            "SELECT * FROM resource_leases WHERE domain = ? AND resource_id = ?",
            (domain, snap.resource_id),
        ).fetchone()
        if created is None:
            raise LedgerError(f"Failed to create resource lease row for {domain}:{snap.resource_id}")
        return dict(created)

    def reserve(self, domain: str, resource_id: str, *, reason: str = "maintenance", now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO resource_leases (domain, resource_id, state, quarantine_reason, updated_at)
                VALUES (?, ?, 'reserved', ?, ?)
                ON CONFLICT(domain, resource_id) DO UPDATE SET
                    state = 'reserved',
                    quarantine_reason = excluded.quarantine_reason,
                    updated_at = excluded.updated_at
                """,
                (domain, resource_id, reason, ts),
            )

    def unreserve(self, domain: str, resource_id: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            conn.execute(
                """
                UPDATE resource_leases
                   SET state = 'available', quarantine_reason = NULL, updated_at = ?
                 WHERE domain = ? AND resource_id = ? AND state = 'reserved'
                """,
                (ts, domain, resource_id),
            )

    def set_claim(self, domain: str, resource_id: str, claim_pool: str | None, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO resource_leases (domain, resource_id, state, claim_pool, updated_at)
                VALUES (?, ?, 'available', ?, ?)
                ON CONFLICT(domain, resource_id) DO UPDATE SET
                    claim_pool = excluded.claim_pool,
                    updated_at = excluded.updated_at
                """,
                (domain, resource_id, claim_pool, ts),
            )

    def quarantine(self, domain: str, resource_id: str, reason: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO resource_leases (domain, resource_id, state, quarantine_reason, updated_at)
                VALUES (?, ?, 'quarantined', ?, ?)
                ON CONFLICT(domain, resource_id) DO UPDATE SET
                    state = 'quarantined',
                    quarantine_reason = excluded.quarantine_reason,
                    updated_at = excluded.updated_at
                """,
                (domain, resource_id, reason, ts),
            )

    def clear_quarantine(self, domain: str, resource_id: str, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            conn.execute(
                """
                UPDATE resource_leases
                   SET state = 'available',
                       execution_id = NULL,
                       owner_id = NULL,
                       affinity_group = NULL,
                       expected_pids_json = '[]',
                       quarantine_reason = NULL,
                       updated_at = ?
                 WHERE domain = ? AND resource_id = ? AND state = 'quarantined'
                """,
                (ts, domain, resource_id),
            )

    def unbind_affinity_group(self, domain: str, affinity_group: str) -> bool:
        """Remove an affinity_group binding so callers can recover after a pinned card is quarantined."""
        with self.ledger.immediate_tx() as conn:
            cursor = conn.execute(
                "DELETE FROM affinity_bindings WHERE domain = ? AND affinity_group = ?",
                (domain, affinity_group),
            )
            return cursor.rowcount > 0

    @staticmethod
    def _is_eligible_for_request(row: dict, snap: ResourceSnapshot, req: ResourceRequest) -> bool:
        if not snap.healthy:
            return False
        if row["state"] in ("reserved", "quarantined"):
            return False
        if req.claim_pool is not None and row["claim_pool"] not in (None, req.claim_pool):
            return False
        if req.claim_pool is None and row["claim_pool"] is not None:
            return False
        if req.host_id is not None and snap.host_id != req.host_id:
            return False
        if req.device_type is not None and snap.device_type and snap.device_type != req.device_type:
            return False
        return True

    @staticmethod
    def _is_free_now(row: dict, snap: ResourceSnapshot) -> bool:
        if row["state"] != "available":
            return False
        return not snap.foreign_occupied and not snap.adopted_occupied

    def acquire(
        self,
        execution_id: str,
        owner_id: str,
        req: ResourceRequest,
        ttl_sec: float,
        *,
        now: float | None = None,
    ) -> tuple[int, tuple[str, ...]]:
        if req.count < 1:
            raise InfeasibleRequestError("Resource request count must be positive")
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        probe = self.get_probe(req.domain)
        try:
            snapshots = list(probe.inspect(req.allowed_ids))
        except ProbeError:
            raise
        except Exception as exc:
            raise ProbeError(f"Probe inspection failed for {req.domain}: {exc}") from exc

        ts = time.time() if now is None else float(now)
        expires_at = ts + ttl_sec
        snapshot_ids = {snap.resource_id for snap in snapshots}
        with self.ledger.read_connection() as conn:
            expired_rows = conn.execute(
                """
                SELECT resource_id, lease_generation, expected_pids_json
                  FROM resource_leases
                 WHERE domain = ?
                   AND state IN ('leased', 'draining', 'verifying_release')
                   AND lease_expires_at IS NOT NULL
                   AND lease_expires_at <= ?
                """,
                (req.domain, ts),
            ).fetchall()
        expired_candidates = [
            (
                str(row["resource_id"]),
                int(row["lease_generation"]),
                [int(p) for p in json.loads(row["expected_pids_json"] or "[]")],
            )
            for row in expired_rows
            if str(row["resource_id"]) in snapshot_ids
        ]

        # Probe verification may shell out or poll slowly; never hold SQLite locks across it.
        verified_results: list[tuple[str, int, bool]] = []
        for rid, expected_gen, expected_pids in expired_candidates:
            try:
                cleaned = bool(probe.verify_released(rid, expected_pids))
            except Exception:
                cleaned = False
            verified_results.append((rid, expected_gen, cleaned))

        if verified_results:
            with self.ledger.immediate_tx() as conn:
                for rid, expected_gen, cleaned in verified_results:
                    if cleaned:
                        conn.execute(
                            """
                            UPDATE resource_leases
                               SET state = 'available',
                                   execution_id = NULL,
                                   owner_id = NULL,
                                   affinity_group = NULL,
                                   expected_pids_json = '[]',
                                   updated_at = ?
                             WHERE domain = ?
                               AND resource_id = ?
                               AND lease_generation = ?
                               AND state IN ('leased', 'draining', 'verifying_release')
                               AND lease_expires_at IS NOT NULL
                               AND lease_expires_at <= ?
                            """,
                            (ts, req.domain, rid, expected_gen, ts),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE resource_leases
                               SET state = 'quarantined',
                                   quarantine_reason = 'lease_expired_unclean',
                                   updated_at = ?
                             WHERE domain = ?
                               AND resource_id = ?
                               AND lease_generation = ?
                               AND state IN ('leased', 'draining', 'verifying_release')
                               AND lease_expires_at IS NOT NULL
                               AND lease_expires_at <= ?
                            """,
                            (ts, req.domain, rid, expected_gen, ts),
                        )

        with self.ledger.immediate_tx() as conn:
            rows_by_id: dict[str, dict] = {}
            snaps_by_id: dict[str, ResourceSnapshot] = {}
            for snap in snapshots:
                rows_by_id[snap.resource_id] = self._ensure_resource_row(conn, req.domain, snap, ts)
                snaps_by_id[snap.resource_id] = snap

            eligible = [
                snap.resource_id
                for snap in snapshots
                if self._is_eligible_for_request(rows_by_id[snap.resource_id], snap, req)
            ]
            if len(eligible) < req.count:
                raise InfeasibleRequestError(
                    f"Infeasible request for {req.count} {req.domain} resource(s); only {len(eligible)} eligible"
                )

            selected: list[str]
            if req.affinity_group:
                binding = conn.execute(
                    "SELECT resource_ids_json FROM affinity_bindings WHERE domain = ? AND affinity_group = ?",
                    (req.domain, req.affinity_group),
                ).fetchone()
                if binding is not None:
                    pinned = _normalize_id_list(binding["resource_ids_json"])
                    if len(pinned) != req.count or any(rid not in eligible for rid in pinned):
                        raise InfeasibleRequestError(
                            f"Pinned affinity_group {req.affinity_group} resources {pinned} are no longer eligible"
                        )
                    if any(not self._is_free_now(rows_by_id.get(rid), snaps_by_id.get(rid)) for rid in pinned):
                        raise ResourceBusyError(f"Affinity-pinned {req.domain} resources {pinned} are busy")
                    selected = pinned
                else:
                    free_snaps = [
                        snaps_by_id.get(rid)
                        for rid in eligible
                        if self._is_free_now(rows_by_id.get(rid), snaps_by_id.get(rid))
                    ]
                    if len(free_snaps) < req.count:
                        raise ResourceBusyError(
                            f"Insufficient free {req.domain} resources: need {req.count}, free {len(free_snaps)}"
                        )
                    free_snaps.sort(key=lambda s: (s.used_ratio, -s.free_memory_mb, s.resource_id))
                    selected = [s.resource_id for s in free_snaps[: req.count]]
                    conn.execute(
                        """
                        INSERT INTO affinity_bindings (domain, affinity_group, resource_ids_json, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (req.domain, req.affinity_group, json.dumps(selected), ts),
                    )
            else:
                free_snaps = [
                    snaps_by_id.get(rid)
                    for rid in eligible
                    if self._is_free_now(rows_by_id.get(rid), snaps_by_id.get(rid))
                ]
                if len(free_snaps) < req.count:
                    raise ResourceBusyError(
                        f"Insufficient free {req.domain} resources: need {req.count}, free {len(free_snaps)}"
                    )
                free_snaps.sort(key=lambda s: (s.used_ratio, -s.free_memory_mb, s.resource_id))
                selected = [s.resource_id for s in free_snaps[: req.count]]

            next_generation = (
                max((int((rows_by_id.get(rid) or {})["lease_generation"]) for rid in selected), default=0) + 1
            )
            for rid in selected:
                conn.execute(
                    """
                    UPDATE resource_leases
                       SET state = 'leased',
                           execution_id = ?,
                           owner_id = ?,
                           affinity_group = ?,
                           lease_generation = ?,
                           lease_expires_at = ?,
                           expected_pids_json = '[]',
                           updated_at = ?
                     WHERE domain = ? AND resource_id = ?
                    """,
                    (
                        execution_id,
                        owner_id,
                        req.affinity_group,
                        next_generation,
                        expires_at,
                        ts,
                        req.domain,
                        rid,
                    ),
                )
            self.ledger.insert_event(
                conn,
                execution_id,
                "leasing",
                event_kind="lease_acquired",
                stage="Acquiring",
                actor=owner_id,
                detail={
                    "domain": req.domain,
                    "resource_ids": selected,
                    "lease_generation": next_generation,
                    "affinity_group": req.affinity_group,
                },
                now=ts,
            )
            return next_generation, tuple(selected)

    def record_expected_pids(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        pids: Sequence[int],
        *,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        encoded = json.dumps([int(p) for p in pids])
        with self.ledger.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE resource_leases
                   SET expected_pids_json = ?, updated_at = ?
                 WHERE execution_id = ? AND owner_id = ? AND lease_generation = ?
                   AND state IN ('leased', 'draining', 'verifying_release')
                """,
                (encoded, ts, execution_id, owner_id, lease_generation),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(f"Stale lease pid update for {execution_id} gen={lease_generation}")

    def renew(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        ttl_sec: float,
        *,
        now: float | None = None,
    ) -> None:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE resource_leases
                   SET lease_expires_at = ?, updated_at = ?
                 WHERE execution_id = ? AND owner_id = ? AND lease_generation = ?
                   AND state = 'leased'
                """,
                (ts + ttl_sec, ts, execution_id, owner_id, lease_generation),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(
                    f"Stale lease renew for {execution_id} owner={owner_id} gen={lease_generation}"
                )

    def release_after_verify(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        probe: ResourceProbe,
        *,
        teardown_timeout_sec: float = 30.0,
        poll_interval_sec: float = 0.05,
        expected_pids: Sequence[int] | None = None,
        now: float | None = None,
    ) -> bool:
        """Transition leased resources through Draining -> VerifyingRelease before releasing."""
        ts = time.time() if now is None else float(now)
        with self.ledger.immediate_tx() as conn:
            rows = conn.execute(
                """
                SELECT domain, resource_id, expected_pids_json
                  FROM resource_leases
                 WHERE execution_id = ? AND owner_id = ? AND lease_generation = ?
                   AND state IN ('leased', 'draining', 'verifying_release')
                """,
                (execution_id, owner_id, lease_generation),
            ).fetchall()
            if not rows:
                raise StaleFenceError(
                    f"Stale release_after_verify for {execution_id} owner={owner_id} gen={lease_generation}"
                )
            conn.execute(
                """
                UPDATE resource_leases
                   SET state = 'verifying_release', updated_at = ?
                 WHERE execution_id = ? AND owner_id = ? AND lease_generation = ?
                """,
                (ts, execution_id, owner_id, lease_generation),
            )

        targets: list[tuple[str, str, list[int]]] = []
        for row in rows:
            raw_pids = expected_pids if expected_pids is not None else json.loads(row["expected_pids_json"] or "[]")
            targets.append((str(row["domain"]), str(row["resource_id"]), [int(p) for p in raw_pids]))
        deadline = float(self._clock()) + max(0.0, teardown_timeout_sec)
        verified_ids: set[tuple[str, str]] = set()
        probe_failure: str | None = None

        while len(verified_ids) < len(targets):
            for domain, rid, pids in targets:
                if (domain, rid) in verified_ids:
                    continue
                try:
                    if probe.verify_released(rid, pids):
                        verified_ids.add((domain, rid))
                except Exception as exc:
                    probe_failure = f"{type(exc).__name__}: {exc}"
            if len(verified_ids) == len(targets):
                break
            if float(self._clock()) >= deadline:
                break
            if poll_interval_sec > 0:
                self._sleep(min(poll_interval_sec, max(0.0, deadline - float(self._clock()))))

        end_ts = time.time()
        all_clean = len(verified_ids) == len(targets)
        with self.ledger.immediate_tx() as conn:
            for domain, rid, _ in targets:
                if (domain, rid) in verified_ids:
                    cursor = conn.execute(
                        """
                        UPDATE resource_leases
                           SET state = 'available',
                               execution_id = NULL,
                               owner_id = NULL,
                               affinity_group = NULL,
                               expected_pids_json = '[]',
                               updated_at = ?
                         WHERE domain = ? AND resource_id = ?
                           AND execution_id = ? AND owner_id = ? AND lease_generation = ?
                        """,
                        (end_ts, domain, rid, execution_id, owner_id, lease_generation),
                    )
                else:
                    reason = probe_failure or "teardown_timeout_unverified_release"
                    cursor = conn.execute(
                        """
                        UPDATE resource_leases
                           SET state = 'quarantined',
                               quarantine_reason = ?,
                               updated_at = ?
                         WHERE domain = ? AND resource_id = ?
                           AND execution_id = ? AND owner_id = ? AND lease_generation = ?
                        """,
                        (reason, end_ts, domain, rid, execution_id, owner_id, lease_generation),
                    )
                if cursor.rowcount == 0:
                    raise StaleFenceError(
                        f"Lease ownership changed during release_after_verify for {execution_id}"
                    )
            self.ledger.insert_event(
                conn,
                execution_id,
                "leasing",
                event_kind="lease_released" if all_clean else "lease_quarantined",
                stage="Completed" if all_clean else "Quarantined",
                actor=owner_id,
                detail={
                    "lease_generation": lease_generation,
                    "verified": [rid for _, rid in sorted(verified_ids)],
                    "quarantined": [
                        rid for domain, rid, _ in targets if (domain, rid) not in verified_ids
                    ],
                },
                now=end_ts,
            )
        return all_clean

    def list_leases(self, domain: str | None = None) -> list[dict]:
        with self.ledger.read_connection() as conn:
            if domain is None:
                rows = conn.execute("SELECT * FROM resource_leases ORDER BY domain, resource_id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM resource_leases WHERE domain = ? ORDER BY resource_id",
                    (domain,),
                ).fetchall()
            return [dict(row) for row in rows]

    def busy_summary(self) -> str | None:
        leases = self.list_leases()
        if not leases:
            return None
        by_domain: dict[str, list[dict]] = {}
        for row in leases:
            by_domain.setdefault(str(row["domain"]), []).append(row)
        for domain, rows in sorted(by_domain.items()):
            total = len(rows)
            busy = sum(1 for r in rows if r["state"] in ("leased", "draining", "verifying_release"))
            if total > 0 and busy >= total:
                return f"exclusive.{domain} ({busy}/{total} busy)"
        return None
