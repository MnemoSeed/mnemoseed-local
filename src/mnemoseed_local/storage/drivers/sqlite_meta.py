"""SQLite meta driver: profiles, tokens, score pool, config, audit, dream runs.

Every pool mutation (pool_add / pool_drain / advance_watermark) is a
transaction: the WAL journal makes concurrent writer waits safe (busy_timeout).
audit_log is append-only at the database level via BEFORE UPDATE/DELETE
triggers, not just by driver convention.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import secrets
import sqlite3
import time
import uuid
from collections.abc import Iterator, Sequence
from collections.abc import Sequence as CSeq
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import mnemoseed_local.config as config_module
from mnemoseed_local.storage.drivers._migrations import apply_migrations
from mnemoseed_local.storage.drivers._threadlocal import ThreadLocalConnections
from mnemoseed_local.storage.drivers._time import epoch_from_iso, iso8601_utc
from mnemoseed_local.storage.ports import (
    CANONICAL_NOMINATION_KINDS,
    AttemptReservation,
    AttemptReservationOutcome,
    AttemptReservationResult,
    AuditEntry,
    AuditFilter,
    Capability,
    ConfigEntry,
    ConsumptionEvent,
    ConsumptionEventFilter,
    ConsumptionEventKind,
    ConsumptionEvidenceKind,
    ConsumptionMethod,
    ConsumptionSource,
    DreamRun,
    DreamRunFilter,
    DriverInfo,
    ErrorEvent,
    ErrorEventFilter,
    ErrorSignalType,
    EvidenceKind,
    EvidencePointer,
    IngestAppliedEvent,
    IngestRecord,
    IngestStream,
    NominationOutcome,
    NominationRejectedError,
    NominationRequest,
    NominationResult,
    OwnerConflictError,
    Page,
    PageResult,
    PoolCreditOp,
    PoolState,
    ReconciliationNominationCarrier,
    ReconciliationNominationPage,
    StorageError,
    StoredProfile,
    StoredUser,
    Token,
    TurnRange,
    check_nomination_endpoints,
    check_nomination_provenance,
    derive_composite_group_id,
    derive_consumption_dedup_key,
    derive_nomination_id,
)
from mnemoseed_local.storage.registry import META_DRIVERS, register

_CAPABILITIES = frozenset({Capability.META_TRANSACTION, Capability.META_CONCURRENT_READERS})


class _CarrierDuplicate(Exception):
    """Internal: the carrier INSERT inserted no row (a genuine re-nomination)."""

    def __init__(self, nomination_id: str, composite_group_id: str) -> None:
        super().__init__(nomination_id)
        self.nomination_id = nomination_id
        self.composite_group_id = composite_group_id


@register(META_DRIVERS)
class SqliteMetaDriver:
    """MetaStore over a single SQLite file."""

    info = DriverInfo(
        name="sqlite_meta",
        capabilities=_CAPABILITIES,
        description="profiles/tokens/score-pool/config/audit/dream-runs over SQLite",
    )

    def __init__(self, path: str | os.PathLike[str] | None = None, **kwargs: Any) -> None:
        self.params: dict[str, Any] = kwargs
        # Read live, never a copy bound at import: the config home is process
        # state a caller may pin (tests, an isolated runtime).
        default_path = config_module.CONFIG_DIR / "meta.db"
        self._path = Path(os.path.expanduser(str(path))) if path is not None else default_path
        extra = kwargs.get("path")
        if extra is not None and path is None:
            self._path = Path(os.path.expanduser(str(extra)))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._pool = ThreadLocalConnections(self._path)
        # The main-thread connection is opened eagerly here so migrations and
        # any direct ``driver._conn`` access (internals, tests) run on a live
        # handle; worker threads get their own handle on first use.
        apply_migrations(self._pool.get(), "meta")

    def capabilities(self) -> frozenset[Capability]:
        return self.info.capabilities

    @property
    def _conn(self) -> sqlite3.Connection:
        """The calling thread's connection (one handle per thread)."""
        return self._pool.get()

    def claim_thread(self) -> None:
        """Declare the calling thread the owner of the handles it opens."""
        self._pool.claim_thread()

    def release_thread_claim(self) -> None:
        """Release the calling thread's own handle, if it opened one."""
        self._pool.release_thread_claim()

    async def close(self) -> None:
        self._pool.close_all()

    # ------------------------------------------------------------ score pool

    def pool_add(self, profile_id: str, points: float, turn_range: TurnRange) -> None:
        with _transaction(self._conn):
            self._conn.execute(
                "INSERT INTO profile_score_pool (profile_id, balance, watermark_start, "
                "watermark_end, last_event_start, last_event_end) "
                "VALUES (?, ?, 0, 0, ?, ?) "
                "ON CONFLICT(profile_id) DO UPDATE SET "
                "balance = balance + ?, last_event_start = ?, last_event_end = ?",
                (
                    profile_id,
                    points,
                    turn_range.start,
                    turn_range.end,
                    points,
                    turn_range.start,
                    turn_range.end,
                ),
            )

    def pool_credit(self, profile_id: str, balance: float, turn_range: TurnRange) -> None:
        with _transaction(self._conn):
            _pool_credit_conn(self._conn, profile_id, balance, turn_range)

    def pool_drain(self, profile_id: str, turn_range: TurnRange) -> float:
        """Move the whole pending gauge into the lifetime ledger atomically.

        The read of the pending balance and its reset + filing happen inside one
        BEGIN IMMEDIATE transaction, so concurrent drainers serialize: exactly
        one of them wins the balance and files it.
        """
        with _transaction(self._conn):
            return _pool_drain_conn(self._conn, profile_id, turn_range)

    def pool_state(self, profile_id: str) -> PoolState:
        """The profile's pending gauge plus its lifetime filed total."""
        row = self._conn.execute(
            "SELECT balance, watermark_start, watermark_end, filed_points_total "
            "FROM profile_score_pool WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        if row is None:
            return PoolState()
        # a row whose watermark never advanced still carries an honest gauge
        watermark = None
        if int(row["watermark_end"]) != 0:
            watermark = TurnRange(start=int(row["watermark_start"]), end=int(row["watermark_end"]))
        return PoolState(
            balance=float(row["balance"]),
            watermark=watermark,
            filed_points_total=float(row["filed_points_total"]),
        )

    def pool_states(self) -> dict[str, PoolState]:
        rows = self._conn.execute(
            "SELECT profile_id, balance, watermark_start, watermark_end, filed_points_total "
            "FROM profile_score_pool"
        ).fetchall()
        states: dict[str, PoolState] = {}
        for row in rows:
            watermark: TurnRange | None = None
            if int(row["watermark_end"]) != 0:
                watermark = TurnRange(start=int(row["watermark_start"]), end=int(row["watermark_end"]))
            states[str(row["profile_id"])] = PoolState(
                balance=float(row["balance"]),
                watermark=watermark,
                filed_points_total=float(row["filed_points_total"]),
            )
        return states

    def advance_watermark(self, profile_id: str, turn_range: TurnRange) -> None:
        current = self._conn.execute(
            "SELECT watermark_start, watermark_end FROM profile_score_pool WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        with _transaction(self._conn):
            if current is None or int(current["watermark_end"]) == 0:
                self._conn.execute(
                    "INSERT INTO profile_score_pool (profile_id, balance, watermark_start, "
                    "watermark_end, last_event_start, last_event_end) "
                    "VALUES (?, 0.0, ?, ?, 0, 0) "
                    "ON CONFLICT(profile_id) DO UPDATE SET watermark_start = excluded.watermark_start, "
                    "watermark_end = excluded.watermark_end",
                    (profile_id, turn_range.start, turn_range.end),
                )
                return
            start = int(current["watermark_start"])
            end = int(current["watermark_end"])
            new_start, new_end = _merge_watermark((start, end), (turn_range.start, turn_range.end))
            self._conn.execute(
                "UPDATE profile_score_pool SET watermark_start = ?, watermark_end = ? WHERE profile_id = ?",
                (new_start, new_end, profile_id),
            )

    # ------------------------------------------------------------ ingest queue

    def ingest_record(self, record: IngestRecord) -> None:
        with _transaction(self._conn):
            self._conn.execute(
                "INSERT OR IGNORE INTO ingest_events (event_id, profile_id, session_id, "
                "rollout_id, ordinal, kind, payload, actor, host, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.event_id,
                    record.profile_id,
                    record.session_id,
                    record.rollout_id,
                    record.ordinal,
                    record.kind,
                    record.payload,
                    record.actor,
                    record.host,
                    iso8601_utc(record.received_at),
                ),
            )
            self._raise_seen(self._conn, record.stream, record.ordinal)

    def ingest_seen(self, profile_id: str, session_id: str, rollout_id: str, ordinal: int) -> int:
        with _transaction(self._conn):
            return self._raise_seen(self._conn, IngestStream(profile_id, session_id, rollout_id), ordinal)

    @staticmethod
    def _raise_seen(conn: sqlite3.Connection, stream: IngestStream, ordinal: int) -> int:
        conn.execute(
            "INSERT INTO ingest_watermarks "
            "(profile_id, session_id, rollout_id, seen_ordinal, applied_ordinal) "
            "VALUES (?, ?, ?, ?, -1) "
            "ON CONFLICT(profile_id, session_id, rollout_id) DO UPDATE SET "
            "seen_ordinal = MAX(seen_ordinal, excluded.seen_ordinal)",
            (stream.profile_id, stream.session_id, stream.rollout_id, ordinal),
        )
        row = conn.execute(
            "SELECT seen_ordinal FROM ingest_watermarks WHERE profile_id = ? AND session_id = ? "
            "AND rollout_id = ?",
            (stream.profile_id, stream.session_id, stream.rollout_id),
        ).fetchone()
        return int(row["seen_ordinal"]) if row is not None else ordinal

    def ingest_watermarks(self, stream: IngestStream) -> tuple[int, int]:
        row = self._conn.execute(
            "SELECT seen_ordinal, applied_ordinal FROM ingest_watermarks "
            "WHERE profile_id = ? AND session_id = ? AND rollout_id = ?",
            (stream.profile_id, stream.session_id, stream.rollout_id),
        ).fetchone()
        if row is None:
            return (-1, -1)
        return (int(row["seen_ordinal"]), int(row["applied_ordinal"]))

    def ingest_pending(
        self,
        *,
        profile_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[IngestRecord, ...]:
        clauses = [
            "applied.event_id IS NULL",
            "(event.ordinal = -1 OR event.ordinal > watermark.applied_ordinal)",
        ]
        params: list[Any] = []
        if profile_id is not None:
            clauses.append("event.profile_id = ?")
            params.append(profile_id)
        if session_id is not None:
            clauses.append("event.session_id = ?")
            params.append(session_id)
        rows = self._conn.execute(
            "SELECT event.* FROM ingest_events event "
            "LEFT JOIN ingest_applied applied ON applied.event_id = event.event_id "
            "JOIN ingest_watermarks watermark ON watermark.profile_id = event.profile_id "
            "AND watermark.session_id = event.session_id AND watermark.rollout_id = event.rollout_id "
            "WHERE " + " AND ".join(clauses) + " ORDER BY event.id",
            params,
        ).fetchall()
        return tuple(
            IngestRecord(
                event_id=str(row["event_id"]),
                profile_id=str(row["profile_id"]),
                session_id=str(row["session_id"]),
                rollout_id=str(row["rollout_id"]),
                ordinal=int(row["ordinal"]),
                kind=str(row["kind"]),
                payload=str(row["payload"]),
                actor=str(row["actor"]),
                host=str(row["host"]),
                received_at=epoch_from_iso(str(row["received_at"])),
            )
            for row in rows
        )

    def ingest_apply(
        self,
        *,
        stream: IngestStream,
        applications: Sequence[IngestAppliedEvent],
        credits: Sequence[PoolCreditOp],
        at: float,
    ) -> None:
        with _transaction(self._conn):
            for application in applications:
                self._conn.execute(
                    "INSERT OR IGNORE INTO ingest_applied (event_id, profile_id, session_id, "
                    "rollout_id, ordinal, points, applied_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        application.event_id,
                        stream.profile_id,
                        stream.session_id,
                        stream.rollout_id,
                        application.ordinal,
                        application.points,
                        iso8601_utc(at),
                    ),
                )
            if applications:
                applied = max(application.ordinal for application in applications)
                self._conn.execute(
                    "INSERT INTO ingest_watermarks "
                    "(profile_id, session_id, rollout_id, seen_ordinal, applied_ordinal) "
                    "VALUES (?, ?, ?, -1, ?) "
                    "ON CONFLICT(profile_id, session_id, rollout_id) DO UPDATE SET "
                    "applied_ordinal = MAX(applied_ordinal, excluded.applied_ordinal)",
                    (stream.profile_id, stream.session_id, stream.rollout_id, applied),
                )
            for credit in credits:
                if credit.kind not in ("credit", "drain") or not math.isfinite(credit.balance):
                    raise ValueError("credit balance must be finite and non-negative")
                if credit.balance < 0:
                    raise ValueError("credit balance must be finite and non-negative")
                if credit.kind == "credit":
                    _pool_credit_conn(self._conn, credit.profile_id, credit.balance, credit.turn_range)
                else:
                    _pool_drain_conn(self._conn, credit.profile_id, credit.turn_range)

    def ingest_prune(self, *, keep: int) -> int:
        with _transaction(self._conn):
            cursor = self._conn.execute(
                "DELETE FROM ingest_events WHERE id IN ("
                "SELECT event.id FROM ingest_events event JOIN ingest_applied applied "
                "ON applied.event_id = event.event_id ORDER BY event.id DESC LIMIT -1 OFFSET ?"
                ")",
                (keep,),
            )
            return int(cursor.rowcount)

    # ------------------------------------------------------------ profiles

    def upsert_profile(self, profile: StoredProfile) -> None:
        created = profile.created_at if profile.created_at else time.time()
        self._conn.execute(
            "INSERT INTO profiles (profile_id, display_name, created_at, archived) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(profile_id) DO UPDATE SET display_name = excluded.display_name",
            (profile.profile_id, profile.display_name, iso8601_utc(created), int(profile.archived)),
        )

    def create_profile(self, profile: StoredProfile) -> bool:
        """Insert-only creation: one transaction serializes concurrent
        duplicate creates (the BEGIN IMMEDIATE create_owner precedent), so the
        loser re-reads an existing row and returns False instead of overwriting
        it; a UNIQUE-violation backstop maps to the same False."""
        with _transaction(self._conn):
            exists = self._conn.execute(
                "SELECT 1 FROM profiles WHERE profile_id = ?", (profile.profile_id,)
            ).fetchone()
            if exists is not None:
                return False
            created = profile.created_at if profile.created_at else time.time()
            try:
                self._conn.execute(
                    "INSERT INTO profiles (profile_id, display_name, created_at, archived) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        profile.profile_id,
                        profile.display_name,
                        iso8601_utc(created),
                        int(profile.archived),
                    ),
                )
            except sqlite3.IntegrityError:
                return False
            return True

    def get_profile(self, profile_id: str) -> StoredProfile | None:
        row = self._conn.execute(
            "SELECT profile_id, display_name, created_at, archived FROM profiles WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        if row is None:
            return None
        return StoredProfile(
            profile_id=str(row["profile_id"]),
            display_name=str(row["display_name"]),
            created_at=epoch_from_iso(str(row["created_at"])),
            archived=bool(int(row["archived"])),
        )

    def delete_profile(self, profile_id: str) -> None:
        # tokens cascade via FK
        self._conn.execute("DELETE FROM profiles WHERE profile_id = ?", (profile_id,))

    def archive_profile(self, profile_id: str, archived: bool) -> None:
        with _transaction(self._conn):
            cursor = self._conn.execute(
                "UPDATE profiles SET archived = ? WHERE profile_id = ?",
                (int(archived), profile_id),
            )
            if cursor.rowcount == 0:
                raise StorageError(f"cannot archive unknown profile {profile_id!r}")

    def list_profiles(self) -> list[StoredProfile]:
        rows = self._conn.execute(
            "SELECT profile_id, display_name, created_at, archived FROM profiles ORDER BY created_at"
        ).fetchall()
        return [
            StoredProfile(
                profile_id=str(r["profile_id"]),
                display_name=str(r["display_name"]),
                created_at=epoch_from_iso(str(r["created_at"])),
                archived=bool(int(r["archived"])),
            )
            for r in rows
        ]

    # ------------------------------------------------------------ tokens

    def issue_token(
        self,
        profile_id: str,
        scopes: CSeq[str],
        expires_at: float | None = None,
    ) -> Token:
        """Issue a profile token whose bearer secret is returned exactly once.

        Only the sha256 digest is persisted (``tokens.token_hash``); the raw
        secret survives solely in the returned Token.token_secret field, so a
        later table read can never recover a usable credential (PRD-06).
        """
        token_id = uuid.uuid4().hex
        secret = secrets.token_urlsafe(32)
        issued_at = time.time()
        with _transaction(self._conn):
            profile = self._conn.execute(
                "SELECT profile_id FROM profiles WHERE profile_id = ?", (profile_id,)
            ).fetchone()
            if profile is None:
                raise StorageError(f"cannot issue token for unknown profile {profile_id!r}")
            self._conn.execute(
                "INSERT INTO tokens (token_id, profile_id, scopes, issued_at, expires_at, "
                "revoked, token_hash) "
                "VALUES (?, ?, ?, ?, ?, 0, ?)",
                (
                    token_id,
                    profile_id,
                    json.dumps(list(scopes)),
                    iso8601_utc(issued_at),
                    iso8601_utc(expires_at) if expires_at is not None else None,
                    _token_hash(secret),
                ),
            )
        return Token(
            token_id=token_id,
            profile_id=profile_id,
            scopes=tuple(scopes),
            issued_at=issued_at,
            expires_at=expires_at,
            revoked=False,
            token_secret=secret,
        )

    def revoke_token(self, token_id: str) -> None:
        self._conn.execute("UPDATE tokens SET revoked = 1 WHERE token_id = ?", (token_id,))

    def authenticate_token(self, secret: str) -> Token | None:
        row = self._conn.execute(
            "SELECT token_id, profile_id, scopes, issued_at, expires_at, revoked "
            "FROM tokens WHERE token_hash = ? AND revoked = 0 "
            "AND (expires_at IS NULL OR expires_at >= ?)",
            (_token_hash(secret), iso8601_utc(time.time())),
        ).fetchone()
        if row is None:
            return None
        return _decode_token(row)

    # ------------------------------------------------------------ users (FR-6.1a)

    def create_user(self, user: StoredUser) -> None:
        self._conn.execute(
            "INSERT INTO users (user_id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                user.user_id,
                user.username,
                user.password_hash,
                user.role,
                iso8601_utc(user.created_at if user.created_at else time.time()),
            ),
        )

    def create_owner(self, owner: StoredUser, profile: StoredProfile, audit: AuditEntry) -> None:
        """Create the single owner + default profile + audit in one transaction.

        BEGIN IMMEDIATE serializes concurrent writers: the losing setup blocks
        here until the winner commits, then re-reads the owner count and raises
        the typed ``OwnerConflictError``. The username UNIQUE constraint is a
        final backstop, translated to the same typed conflict.
        """
        with _transaction(self._conn):
            row = self._conn.execute("SELECT COUNT(*) FROM users").fetchone()
            if row is not None and int(row[0]) > 0:
                raise OwnerConflictError("an owner account already exists")
            try:
                self._conn.execute(
                    "INSERT INTO users (user_id, username, password_hash, role, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        owner.user_id,
                        owner.username,
                        owner.password_hash,
                        owner.role,
                        iso8601_utc(owner.created_at if owner.created_at else time.time()),
                    ),
                )
                created = profile.created_at if profile.created_at else time.time()
                self._conn.execute(
                    "INSERT INTO profiles (profile_id, display_name, created_at) VALUES (?, ?, ?)",
                    (profile.profile_id, profile.display_name, iso8601_utc(created)),
                )
                self._conn.execute(
                    "INSERT INTO audit_log (actor, action, detail, at) VALUES (?, ?, ?, ?)",
                    (
                        audit.actor,
                        audit.action,
                        json.dumps(audit.detail),
                        iso8601_utc(audit.at if audit.at else time.time()),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise OwnerConflictError("an owner account already exists") from exc

    def get_user_by_username(self, username: str) -> StoredUser | None:
        row = self._conn.execute(
            "SELECT user_id, username, password_hash, role, created_at FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if row is None:
            return None
        return _decode_user(row)

    def count_users(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0]) if row is not None else 0

    def list_users(self) -> list[StoredUser]:
        rows = self._conn.execute("SELECT * FROM users ORDER BY created_at").fetchall()
        return [_decode_user(row) for row in rows]

    def update_user_password(self, user_id: str, password_hash: str) -> None:
        self._conn.execute(
            "UPDATE users SET password_hash = ? WHERE user_id = ?",
            (password_hash, user_id),
        )

    # ------------------------------------------------------------ config

    def get_config(self, key: str, version: int | None = None) -> ConfigEntry | None:
        if version is None:
            row = self._conn.execute(
                "SELECT key, value, version, updated_at FROM config "
                "WHERE key = ? ORDER BY version DESC LIMIT 1",
                (key,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT key, value, version, updated_at FROM config WHERE key = ? AND version = ?",
                (key, version),
            ).fetchone()
        if row is None:
            return None
        return ConfigEntry(
            key=str(row["key"]),
            value=json.loads(str(row["value"])),
            version=int(row["version"]),
            updated_at=epoch_from_iso(str(row["updated_at"])),
        )

    def set_config(self, key: str, value: dict[str, Any]) -> int:
        with _transaction(self._conn):
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM config WHERE key = ?", (key,)
            ).fetchone()
            version = int(row["v"]) + 1 if row is not None else 1
            self._conn.execute(
                "INSERT INTO config (key, value, version, updated_at) VALUES (?, ?, ?, ?)",
                (key, json.dumps(value), version, iso8601_utc(time.time())),
            )
        return version

    def rollback_config(self, key: str, version: int) -> None:
        row = self._conn.execute(
            "SELECT value FROM config WHERE key = ? AND version = ?", (key, version)
        ).fetchone()
        if row is None:
            raise StorageError(f"config key {key!r} has no version {version}")
        with _transaction(self._conn):
            current = self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM config WHERE key = ?", (key,)
            ).fetchone()
            next_version = int(current["v"]) + 1 if current is not None else 1
            self._conn.execute(
                "INSERT INTO config (key, value, version, updated_at) VALUES (?, ?, ?, ?)",
                (key, str(row["value"]), next_version, iso8601_utc(time.time())),
            )

    # ------------------------------------------------------------ audit

    def audit_append(self, entry: AuditEntry) -> None:
        self._conn.execute(
            "INSERT INTO audit_log (actor, action, detail, at, dedup_key) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(dedup_key) DO NOTHING",
            (
                entry.actor,
                entry.action,
                json.dumps(entry.detail),
                iso8601_utc(entry.at if entry.at else time.time()),
                entry.dedup_key,
            ),
        )

    def audit_query(self, filter: AuditFilter, page: Page) -> PageResult[AuditEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if filter.actor is not None:
            clauses.append("actor = ?")
            params.append(filter.actor)
        if filter.action is not None:
            clauses.append("action = ?")
            params.append(filter.action)
        if filter.since is not None:
            clauses.append("at >= ?")
            params.append(iso8601_utc(filter.since))
        if filter.until is not None:
            clauses.append("at <= ?")
            params.append(iso8601_utc(filter.until))
        where = " AND ".join(clauses) if clauses else "1 = 1"
        count_row = self._conn.execute(f"SELECT COUNT(*) FROM audit_log WHERE {where}", params).fetchone()
        total = int(count_row[0]) if count_row is not None else 0
        rows = self._conn.execute(
            f"SELECT id, actor, action, detail, at FROM audit_log WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
            [*params, page.limit, page.offset],
        ).fetchall()
        items = [_decode_audit(r) for r in rows]
        return PageResult(items=items, total=total, offset=page.offset, limit=page.limit)

    def count_reconciliation_deferred(self, *, profile_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action = 'reconcile_deferred' AND actor = 'dream-engine' "
            "AND json_extract(detail, '$.profile_id') = ? AND dedup_key IS NOT NULL",
            (profile_id,),
        ).fetchone()
        return int(row[0])

    # ------------------------------------------- error-event ledger (PRD-B2.13 E1)

    def append_error_event(self, event: ErrorEvent) -> None:
        """Append one error-event ledger row (deterministic, no model calls).

        ``observed_at`` is stored verbatim — including an explicit epoch-0
        ``0.0``, which is a caller-chosen value, not a "stamp it for me"
        sentinel (#151 F: only a runtime-None value falls back to insert
        time); ``profile_id`` is stored verbatim and never guessed (empty
        and whitespace-only ids are rejected). The evidence pointer is
        stored flat (kind + id) so the row reads as a single evidence
        pointer without any schema-side reinterpretation. Within one
        (profile_id, session_id) stream, ``observed_at`` must not move
        backwards (#151 E: reads order by id, so an out-of-order timestamp
        inside a session would make time-window queries disagree with
        id-order pagination; cross-session and cross-profile timestamps are
        never compared). ``composite_group_id`` marks the row as one source
        of a composite signal; a blank value normalizes to NULL so the
        "NULL means single-source" contract cannot be broken by whitespace.
        Immutability is enforced at the database level by
        the append-only triggers.
        """
        if not (event.profile_id or "").strip():
            raise ValueError("error event profile_id is required and never guessed")
        observed = event.observed_at if event.observed_at is not None else time.time()
        if event.session_id is not None and event.session_id != "":
            row = self._conn.execute(
                "SELECT observed_at FROM error_events "
                "WHERE profile_id = ? AND session_id = ? ORDER BY id DESC LIMIT 1",
                (event.profile_id, event.session_id),
            ).fetchone()
            if row is not None and observed < epoch_from_iso(str(row["observed_at"])):
                raise ValueError(
                    "error event observed_at must not move backwards within "
                    f"(profile_id, session_id) = ({event.profile_id!r}, {event.session_id!r})"
                )
        composite_group = (
            event.composite_group_id.strip()
            if event.composite_group_id and event.composite_group_id.strip()
            else None
        )
        self._conn.execute(
            "INSERT INTO error_events (profile_id, signal_type, observed_at, "
            "evidence_kind, evidence_id, session_id, turn_start, turn_end, "
            "detector_id, eligibility_tag, provider, model, status, reason, "
            "retryable, composite_group_id, nomination_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.profile_id,
                event.signal_type.value,
                iso8601_utc(observed),
                event.evidence_ptr.kind.value,
                event.evidence_ptr.id,
                event.session_id,
                event.turn_range.start if event.turn_range is not None else None,
                event.turn_range.end if event.turn_range is not None else None,
                event.detector_id,
                event.eligibility_tag,
                event.provider,
                event.model,
                event.status,
                event.reason,
                event.retryable,
                composite_group,
                event.nomination_id,
            ),
        )

    def query_error_events(self, filter: ErrorEventFilter, page: Page) -> PageResult[ErrorEvent]:
        """Profile-scoped, paginated error-event read in stable append order."""
        clauses = ["profile_id = ?"]
        params: list[Any] = [filter.profile_id]
        if filter.signal_type is not None:
            clauses.append("signal_type = ?")
            params.append(filter.signal_type.value)
        if filter.evidence_kind is not None:
            clauses.append("evidence_kind = ?")
            params.append(filter.evidence_kind.value)
        if filter.session_id is not None:
            clauses.append("session_id = ?")
            params.append(filter.session_id)
        if filter.since is not None:
            clauses.append("observed_at >= ?")
            params.append(iso8601_utc(filter.since))
        if filter.until is not None:
            clauses.append("observed_at <= ?")
            params.append(iso8601_utc(filter.until))
        if filter.composite_group_id is not None:
            clauses.append("composite_group_id = ?")
            params.append(filter.composite_group_id)
        where = " AND ".join(clauses)
        count_row = self._conn.execute(f"SELECT COUNT(*) FROM error_events WHERE {where}", params).fetchone()
        total = int(count_row[0]) if count_row is not None else 0
        rows = self._conn.execute(
            f"SELECT * FROM error_events WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
            [*params, page.limit, page.offset],
        ).fetchall()
        items = [_decode_error_event(r) for r in rows]
        return PageResult(items=items, total=total, offset=page.offset, limit=page.limit)

    # ------------------------------------------- consumption-event ledger (S1)

    def append_consumption_event(self, event: ConsumptionEvent) -> bool:
        """Append one consumption-ledger row; a repeated dedup key returns False.

        ``profile_id`` is stored verbatim and never guessed; ``observed_at``
        must not move backwards within (profile_id, session_id) so id-order
        pagination and time-window reads agree. A pre-check returns False for
        a duplicate before the monotonic guard, keeping repeated deliveries
        idempotent; the conflict clause still covers a concurrent duplicate.
        """
        if not (event.profile_id or "").strip():
            raise ValueError("consumption event profile_id is required and never guessed")
        dedup_key = event.dedup_key or derive_consumption_dedup_key(
            event.profile_id,
            event.correlation_id,
            getattr(event.event_kind, "value", event.event_kind),
            event.evidence_id,
            getattr(event.method, "value", event.method),
        )
        existing = self._conn.execute(
            "SELECT 1 FROM consumption_events WHERE profile_id = ? AND dedup_key = ?",
            (event.profile_id, dedup_key),
        ).fetchone()
        if existing is not None:
            return False
        if event.session_id:
            row = self._conn.execute(
                "SELECT observed_at FROM consumption_events "
                "WHERE profile_id = ? AND session_id = ? ORDER BY id DESC LIMIT 1",
                (event.profile_id, event.session_id),
            ).fetchone()
            if row is not None and event.observed_at < float(row["observed_at"]):
                raise ValueError(
                    "consumption event observed_at must not move backwards within "
                    f"(profile_id, session_id) = ({event.profile_id!r}, {event.session_id!r})"
                )
        cursor = self._conn.execute(
            "INSERT INTO consumption_events (profile_id, observed_at, correlation_id, "
            "event_kind, evidence_kind, evidence_id, source, method, rank, needle_len, "
            "needle_hash, session_id, query_hash, dedup_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(profile_id, dedup_key) DO NOTHING",
            (
                event.profile_id,
                event.observed_at,
                event.correlation_id,
                getattr(event.event_kind, "value", event.event_kind),
                getattr(event.evidence_kind, "value", event.evidence_kind),
                event.evidence_id,
                getattr(event.source, "value", event.source),
                getattr(event.method, "value", event.method) if event.method is not None else None,
                event.rank,
                event.needle_len,
                event.needle_hash,
                event.session_id,
                event.query_hash,
                dedup_key,
            ),
        )
        return cursor.rowcount > 0

    def query_consumption_events(
        self, filter: ConsumptionEventFilter, page: Page
    ) -> PageResult[ConsumptionEvent]:
        """Profile-scoped, paginated read in stable append order."""
        clauses = ["profile_id = ?"]
        params: list[Any] = [filter.profile_id]
        if filter.event_kind is not None:
            clauses.append("event_kind = ?")
            params.append(filter.event_kind.value)
        if filter.evidence_kind is not None:
            clauses.append("evidence_kind = ?")
            params.append(filter.evidence_kind.value)
        if filter.session_id is not None:
            clauses.append("session_id = ?")
            params.append(filter.session_id)
        if filter.correlation_id is not None:
            clauses.append("correlation_id = ?")
            params.append(filter.correlation_id)
        if filter.since is not None:
            clauses.append("observed_at >= ?")
            params.append(filter.since)
        if filter.until is not None:
            clauses.append("observed_at <= ?")
            params.append(filter.until)
        where = " AND ".join(clauses)
        count_row = self._conn.execute(
            f"SELECT COUNT(*) FROM consumption_events WHERE {where}", params
        ).fetchone()
        total = int(count_row[0]) if count_row is not None else 0
        rows = self._conn.execute(
            f"SELECT * FROM consumption_events WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
            [*params, page.limit, page.offset],
        ).fetchall()
        return PageResult(
            items=[_decode_consumption_event(row) for row in rows],
            total=total,
            offset=page.offset,
            limit=page.limit,
        )

    # ------------------------------- reconcile nomination

    def append_reconcile_nomination(self, request: NominationRequest) -> NominationResult:
        """Atomically materialize one named nomination (S-A/F8).

        One BEGIN IMMEDIATE transaction inserts the immutable carrier row and
        the two NODE ledger rows sharing its composite group. Dedup is
        decided by the carrier INSERT itself — ``ON CONFLICT(nomination_id)
        DO NOTHING`` plus the affected rowcount — but a zero rowcount maps
        to typed ``DUPLICATED`` only when the carrier row already existed
        before this call's first write; otherwise a loud ``IntegrityError``
        reports the suppressed insert. Every other integrity fault (ledger
        rows, CHECK, NOT NULL, triggers) raises unwrapped, never a half-group
        and never a silent dedup. Endpoint ids
        are validated non-blank and producer-backed kinds additionally pass
        ``check_nomination_provenance`` (freeze F9) before any write; the
        accepted ``canonical_kind`` vocabulary is the closed set
        ``CANONICAL_NOMINATION_KINDS``. Retry replays N times → one carrier.
        """
        if not (request.profile_id or "").strip():
            raise NominationRejectedError("nomination profile_id is required and never guessed")
        if request.canonical_kind not in CANONICAL_NOMINATION_KINDS:
            raise NominationRejectedError(
                f"nomination canonical_kind {request.canonical_kind!r} is outside the "
                f"closed set {sorted(CANONICAL_NOMINATION_KINDS)}"
            )
        if request.node_a == request.node_b:
            raise NominationRejectedError("nomination endpoints must differ (self pair is not a conflict)")
        check_nomination_endpoints(request)
        check_nomination_provenance(request)
        nomination_id = derive_nomination_id(
            request.canonical_kind,
            request.profile_id,
            request.node_a,
            request.version_a,
            request.node_b,
            request.version_b,
            request.source_generation,
        )
        composite_group = derive_composite_group_id(nomination_id)
        lo, hi = sorted(
            [
                (request.node_a, int(request.version_a), request.expected_peer_a),
                (request.node_b, int(request.version_b), request.expected_peer_b),
            ]
        )
        channels_json = json.dumps(list(request.source_channels))
        observed = iso8601_utc(request.observed_at)
        try:
            with _transaction(self._conn):
                # DUPLICATED means the carrier was already materialized before
                # this call began. The check runs before every write so a
                # trigger synthesizing rows mid-transaction can never fake it.
                preexists = self._conn.execute(
                    "SELECT 1 FROM reconcile_nominations WHERE nomination_id = ?",
                    (nomination_id,),
                ).fetchone()
                event_ids: list[int] = []
                for node_id, _peer_id in ((lo[0], lo[2]), (hi[0], hi[2])):
                    cursor = self._conn.execute(
                        "INSERT INTO error_events (profile_id, signal_type, observed_at, "
                        "evidence_kind, evidence_id, session_id, turn_start, turn_end, "
                        "detector_id, eligibility_tag, provider, model, status, reason, "
                        "retryable, composite_group_id, nomination_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            request.profile_id,
                            ErrorSignalType.PUBLISHED.value,
                            observed,
                            EvidenceKind.NODE.value,
                            node_id,
                            None,
                            None,
                            None,
                            "read_conflict_scanner",
                            "mark-as-is",
                            None,
                            None,
                            None,
                            None,
                            None,
                            composite_group,
                            nomination_id,
                        ),
                    )
                    event_ids.append(int(cursor.lastrowid or 0))
                carrier_cursor = self._conn.execute(
                    "INSERT INTO reconcile_nominations (nomination_id, profile_id, "
                    "canonical_kind, composite_group_id, source_generation, "
                    "lo_node_id, hi_node_id, lo_version, hi_version, "
                    "lo_expected_peer, hi_expected_peer, evidence_event_ids, "
                    "source_channels, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(nomination_id) DO NOTHING",
                    (
                        nomination_id,
                        request.profile_id,
                        request.canonical_kind,
                        composite_group,
                        int(request.source_generation),
                        lo[0],
                        hi[0],
                        lo[1],
                        hi[1],
                        lo[2],
                        hi[2],
                        json.dumps(event_ids),
                        channels_json,
                        iso8601_utc(time.time()),
                    ),
                )
                if carrier_cursor.rowcount == 0:
                    if preexists is None:
                        raise sqlite3.IntegrityError(f"carrier insert for {nomination_id} stored no row")
                    raise _CarrierDuplicate(nomination_id, composite_group)
        except _CarrierDuplicate as duplicate:
            return NominationResult(
                outcome=NominationOutcome.DUPLICATED,
                nomination_id=duplicate.nomination_id,
                composite_group_id=duplicate.composite_group_id,
            )
        return NominationResult(
            outcome=NominationOutcome.APPENDED,
            nomination_id=nomination_id,
            composite_group_id=composite_group,
        )

    def query_reconciliation_nominations(
        self, *, profile_id: str, limit: int, cursor: str | None = None
    ) -> ReconciliationNominationPage:
        _require_positive_int(limit, "limit")
        if cursor is None:
            boundary = int(self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM error_events").fetchone()[0])
            last_key = ""
        else:
            boundary, last_key = _decode_nomination_cursor(cursor, profile_id)
        rows = self._conn.execute(
            "SELECT * FROM reconcile_nominations WHERE profile_id = ? AND nomination_id > ? "
            "AND json_extract(evidence_event_ids, '$[0]') <= ? ORDER BY nomination_id LIMIT ?",
            (profile_id, last_key, boundary, limit + 1),
        ).fetchall()
        items = tuple(_decode_nomination(row) for row in rows[:limit])
        next_cursor = None
        if len(rows) > limit:
            payload = json.dumps([1, profile_id, boundary, items[-1].nomination_id], separators=(",", ":"))
            next_cursor = base64.urlsafe_b64encode(payload.encode()).decode("ascii")
        return ReconciliationNominationPage(items, next_cursor)

    def read_reconciliation_evidence(
        self, *, profile_id: str, nomination_id: str
    ) -> tuple[ErrorEvent, ...] | None:
        row = self._conn.execute(
            "SELECT * FROM reconcile_nominations WHERE profile_id = ? AND nomination_id = ?",
            (profile_id, nomination_id),
        ).fetchone()
        if row is None:
            return None
        carrier = _decode_nomination(row)
        ids = carrier.evidence_event_ids
        placeholders = ", ".join("?" for _ in ids)
        rows = self._conn.execute(
            f"SELECT * FROM error_events WHERE id IN ({placeholders}) ORDER BY id", ids
        ).fetchall()
        if len(rows) != len(ids) or any(
            event["profile_id"] != profile_id
            or event["nomination_id"] != nomination_id
            or event["composite_group_id"] != carrier.composite_group_id
            for event in rows
        ):
            raise StorageError("corrupt reconciliation evidence membership")
        return tuple(_decode_error_event(event) for event in rows)

    def reserve_attempt(
        self,
        *,
        profile_id: str,
        nomination_id: str,
        dream_run_id: str,
        attempt_limit: int,
        reserved_at: float,
        next_eligible_at: float,
    ) -> AttemptReservationResult:
        _require_positive_int(attempt_limit, "attempt_limit")
        for value in (reserved_at, next_eligible_at):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("attempt times must be finite numbers")
        if next_eligible_at <= reserved_at:
            raise ValueError("next_eligible_at must be after reserved_at")
        with _transaction(self._conn):
            nomination = self._conn.execute(
                "SELECT 1 FROM reconcile_nominations WHERE profile_id = ? AND nomination_id = ?",
                (profile_id, nomination_id),
            ).fetchone()
            if nomination is None:
                raise StorageError("nomination does not belong to profile")
            existing = self._conn.execute(
                "SELECT * FROM reconciliation_attempts WHERE nomination_id = ? AND dream_run_id = ?",
                (nomination_id, dream_run_id),
            ).fetchone()
            if existing is not None:
                return AttemptReservationResult(
                    AttemptReservationOutcome.RESERVED, _decode_attempt(existing), False
                )
            count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM reconciliation_attempts WHERE nomination_id = ?", (nomination_id,)
                ).fetchone()[0]
            )
            if count >= attempt_limit:
                return AttemptReservationResult(AttemptReservationOutcome.BUDGET_EXHAUSTED, None, False)
            reservation = AttemptReservation(
                profile_id, nomination_id, dream_run_id, count + 1, reserved_at, next_eligible_at
            )
            inserted = self._conn.execute(
                "INSERT INTO reconciliation_attempts "
                "(profile_id, nomination_id, dream_run_id, attempt_ordinal, reserved_at, next_eligible_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (profile_id, nomination_id, dream_run_id, count + 1, reserved_at, next_eligible_at),
            )
            if inserted.rowcount != 1:
                raise StorageError("attempt reservation insert stored no row")
            return AttemptReservationResult(AttemptReservationOutcome.RESERVED, reservation, True)

    def list_reconciliation_attempts(
        self, *, profile_id: str, nomination_id: str
    ) -> tuple[AttemptReservation, ...]:
        rows = self._conn.execute(
            "SELECT * FROM reconciliation_attempts WHERE profile_id = ? AND nomination_id = ? "
            "ORDER BY attempt_ordinal",
            (profile_id, nomination_id),
        ).fetchall()
        return tuple(_decode_attempt(row) for row in rows)

    # ------------------------------------------------------------ dream runs

    def record_dream_run(self, run: DreamRun) -> str:
        run_id = run.run_id if run.run_id else uuid.uuid4().hex
        with _transaction(self._conn):
            self._conn.execute(
                "INSERT INTO dream_runs (run_id, session_id, turn_start, turn_end, model_id, "
                "started_at, finished_at, tokens, cost, interrupted, dropped_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    run.session_id,
                    run.turn_range.start if run.turn_range is not None else None,
                    run.turn_range.end if run.turn_range is not None else None,
                    run.model_id,
                    iso8601_utc(run.started_at if run.started_at else time.time()),
                    iso8601_utc(run.finished_at) if run.finished_at is not None else None,
                    run.tokens,
                    run.cost,
                    int(run.interrupted),
                    run.dropped_count,
                ),
            )
        return run_id

    def list_dream_runs(self, filter: DreamRunFilter, page: Page) -> PageResult[DreamRun]:
        clauses: list[str] = []
        params: list[Any] = []
        if filter.session_id is not None:
            clauses.append("session_id = ?")
            params.append(filter.session_id)
        if filter.since is not None:
            clauses.append("started_at >= ?")
            params.append(iso8601_utc(filter.since))
        if filter.until is not None:
            clauses.append("started_at <= ?")
            params.append(iso8601_utc(filter.until))
        if filter.interrupted is not None:
            clauses.append("interrupted = ?")
            params.append(int(filter.interrupted))
        where = " AND ".join(clauses) if clauses else "1 = 1"
        count_row = self._conn.execute(f"SELECT COUNT(*) FROM dream_runs WHERE {where}", params).fetchone()
        total = int(count_row[0]) if count_row is not None else 0
        rows = self._conn.execute(
            f"SELECT * FROM dream_runs WHERE {where} ORDER BY started_at DESC LIMIT ? OFFSET ?",
            [*params, page.limit, page.offset],
        ).fetchall()
        items = [_decode_dream_run(r) for r in rows]
        return PageResult(items=items, total=total, offset=page.offset, limit=page.limit)

    def update_dream_run_model(self, run_id: str, model_id: str) -> None:
        """F2: record the model pinned at reflect run start (the run row is
        registered at snapshot capture, before route resolution)."""
        self._conn.execute(
            "UPDATE dream_runs SET model_id = ? WHERE run_id = ?",
            (model_id, run_id),
        )

    def finish_dream_run(
        self,
        run_id: str,
        *,
        finished_at: float,
        tokens: int,
        cost: float,
        dropped_count: int,
    ) -> None:
        """Complete a run row at merge commit (finish time + metered totals)."""
        self._conn.execute(
            "UPDATE dream_runs SET finished_at = ?, tokens = ?, cost = ?, dropped_count = ? WHERE run_id = ?",
            (iso8601_utc(finished_at), int(tokens), float(cost), int(dropped_count), run_id),
        )

    # ------------------------------------------------------------ dream token ledger (FR-2.5b)

    def add_token_usage(self, profile_id: str, year_month: str, tokens: int) -> None:
        with _transaction(self._conn):
            self._conn.execute(
                "INSERT INTO dream_token_ledger (profile_id, year_month, tokens) VALUES (?, ?, ?) "
                "ON CONFLICT(profile_id, year_month) DO UPDATE SET "
                "tokens = tokens + excluded.tokens",
                (profile_id, year_month, tokens),
            )

    def token_usage(self, profile_id: str, year_month: str) -> int:
        row = self._conn.execute(
            "SELECT tokens FROM dream_token_ledger WHERE profile_id = ? AND year_month = ?",
            (profile_id, year_month),
        ).fetchone()
        return int(row["tokens"]) if row is not None else 0

    # ------------------------------------------------------------ migrations

    def schema_version(self) -> int:
        from mnemoseed_local.storage.drivers._migrations import current_schema_version

        return current_schema_version(self._conn, "meta")

    def migrate(self, target: int | None = None) -> int:
        return apply_migrations(self._conn, "meta", target)


# ---------------------------------------------------------------- module helpers


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Explicit BEGIN IMMEDIATE / COMMIT transaction, ROLLBACK on any error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _pool_credit_conn(
    conn: sqlite3.Connection, profile_id: str, balance: float, turn_range: TurnRange
) -> None:
    conn.execute(
        "INSERT INTO profile_score_pool (profile_id, balance, watermark_start, "
        "watermark_end, last_event_start, last_event_end) "
        "VALUES (?, ?, ?, ?, 0, 0) "
        "ON CONFLICT(profile_id) DO UPDATE SET "
        "balance = excluded.balance, watermark_start = excluded.watermark_start, "
        "watermark_end = excluded.watermark_end",
        (profile_id, balance, turn_range.start, turn_range.end),
    )


def _pool_drain_conn(conn: sqlite3.Connection, profile_id: str, turn_range: TurnRange) -> float:
    row = conn.execute(
        "SELECT balance FROM profile_score_pool WHERE profile_id = ?", (profile_id,)
    ).fetchone()
    drained = float(row["balance"]) if row is not None else 0.0
    conn.execute(
        "INSERT INTO profile_score_pool (profile_id, balance, watermark_start, "
        "watermark_end, last_event_start, last_event_end, filed_points_total) "
        "VALUES (?, 0, 0, 0, ?, ?, ?) "
        "ON CONFLICT(profile_id) DO UPDATE SET "
        "balance = 0, last_event_start = excluded.last_event_start, "
        "last_event_end = excluded.last_event_end, "
        "filed_points_total = filed_points_total + excluded.filed_points_total",
        (profile_id, turn_range.start, turn_range.end, drained),
    )
    return drained


def _merge_watermark(current: tuple[int, int], incoming: tuple[int, int]) -> tuple[int, int]:
    """Monotonic forward merge of watermark ranges; gaps raise."""
    cur_start, cur_end = current
    new_start, new_end = incoming
    if cur_end == 0:
        return new_start, new_end
    if new_start > cur_end + 1:
        raise ValueError(
            f"watermark advance jumps over unprocessed turns "
            f"(current end {cur_end}, incoming start {new_start})"
        )
    return min(cur_start, new_start), max(cur_end, new_end)


def _require_positive_int(value: int, name: str) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")


def _decode_nomination_cursor(cursor: str, profile_id: str) -> tuple[int, str]:
    try:
        if not isinstance(cursor, str):
            raise ValueError("cursor must be a string")
        parts = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        if (
            not isinstance(parts, list)
            or len(parts) != 4
            or type(parts[0]) is not int
            or parts[0] != 1
            or parts[1] != profile_id
            or type(parts[2]) is not int
            or parts[2] < 0
            or not isinstance(parts[3], str)
            or not parts[3]
        ):
            raise ValueError("invalid cursor fields")
        return parts[2], parts[3]
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise ValueError("invalid reconciliation nomination cursor") from exc


def _decode_nomination(row: sqlite3.Row) -> ReconciliationNominationCarrier:
    try:
        ids = json.loads(row["evidence_event_ids"])
        channels = json.loads(row["source_channels"])
        if (
            not isinstance(ids, list)
            or not ids
            or any(type(value) is not int or value <= 0 for value in ids)
            or len(set(ids)) != len(ids)
            or not isinstance(channels, list)
            or any(not isinstance(value, str) for value in channels)
        ):
            raise ValueError("invalid frozen membership")
        return ReconciliationNominationCarrier(
            nomination_id=str(row["nomination_id"]),
            profile_id=str(row["profile_id"]),
            canonical_kind=str(row["canonical_kind"]),
            composite_group_id=str(row["composite_group_id"]),
            source_generation=int(row["source_generation"]),
            lo_node_id=str(row["lo_node_id"]),
            hi_node_id=str(row["hi_node_id"]),
            lo_version=int(row["lo_version"]),
            hi_version=int(row["hi_version"]),
            lo_expected_peer=str(row["lo_expected_peer"]),
            hi_expected_peer=str(row["hi_expected_peer"]),
            evidence_event_ids=tuple(ids),
            source_channels=tuple(channels),
            created_at=str(row["created_at"]),
        )
    except (ValueError, TypeError) as exc:
        raise StorageError("corrupt reconciliation nomination carrier") from exc


def _decode_attempt(row: sqlite3.Row) -> AttemptReservation:
    return AttemptReservation(
        profile_id=str(row["profile_id"]),
        nomination_id=str(row["nomination_id"]),
        dream_run_id=str(row["dream_run_id"]),
        attempt_ordinal=int(row["attempt_ordinal"]),
        reserved_at=float(row["reserved_at"]),
        next_eligible_at=float(row["next_eligible_at"]),
    )


def _decode_audit(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        actor=str(row["actor"]),
        action=str(row["action"]),
        detail=json.loads(str(row["detail"])),
        at=epoch_from_iso(str(row["at"])),
        id=int(row["id"]),
    )


def _decode_error_event(row: sqlite3.Row) -> ErrorEvent:
    # v12 columns are nullable and may be absent on old DBs; use dict-like access with fallback
    try:
        provider = row["provider"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        provider = None
    try:
        model = row["model"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        model = None
    try:
        status = row["status"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        status = None
    try:
        reason = row["reason"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        reason = None
    try:
        retryable = row["retryable"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        retryable = None
    try:
        composite_group = row["composite_group_id"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        composite_group = None
    try:
        nomination_id = row["nomination_id"]  # type: ignore[index]
    except KeyError, IndexError, ValueError:
        nomination_id = None
    return ErrorEvent(
        profile_id=str(row["profile_id"]),
        signal_type=ErrorSignalType(str(row["signal_type"])),
        observed_at=epoch_from_iso(str(row["observed_at"])),
        evidence_ptr=EvidencePointer(
            kind=EvidenceKind(str(row["evidence_kind"])),
            id=str(row["evidence_id"]),
        ),
        session_id=row["session_id"],
        turn_range=_turn_range_or_none(row["turn_start"], row["turn_end"]),
        detector_id=row["detector_id"],
        eligibility_tag=row["eligibility_tag"],
        id=int(row["id"]),
        provider=str(provider) if provider is not None else None,
        model=str(model) if model is not None else None,
        status=str(status) if status is not None else None,
        reason=str(reason) if reason is not None else None,
        retryable=int(retryable) if retryable is not None else None,
        composite_group_id=str(composite_group) if composite_group is not None else None,
        nomination_id=str(nomination_id) if nomination_id is not None else None,
    )


def _decode_consumption_event(row: sqlite3.Row) -> ConsumptionEvent:
    return ConsumptionEvent(
        profile_id=str(row["profile_id"]),
        correlation_id=str(row["correlation_id"]),
        event_kind=ConsumptionEventKind(str(row["event_kind"])),
        evidence_kind=ConsumptionEvidenceKind(str(row["evidence_kind"])),
        evidence_id=str(row["evidence_id"]),
        source=ConsumptionSource(str(row["source"])),
        observed_at=float(row["observed_at"]),
        method=ConsumptionMethod(str(row["method"])) if row["method"] is not None else None,
        rank=int(row["rank"]) if row["rank"] is not None else None,
        needle_len=int(row["needle_len"]) if row["needle_len"] is not None else None,
        needle_hash=str(row["needle_hash"]) if row["needle_hash"] is not None else None,
        session_id=row["session_id"],
        query_hash=str(row["query_hash"]) if row["query_hash"] is not None else None,
        dedup_key=str(row["dedup_key"]) if row["dedup_key"] is not None else None,
        id=int(row["id"]),
    )


def _decode_dream_run(row: sqlite3.Row) -> DreamRun:
    return DreamRun(
        run_id=str(row["run_id"]),
        session_id=row["session_id"],
        turn_range=_turn_range_or_none(row["turn_start"], row["turn_end"]),
        model_id=str(row["model_id"]) if row["model_id"] is not None else "",
        started_at=epoch_from_iso(str(row["started_at"])),
        finished_at=_maybe_epoch(row["finished_at"]),
        tokens=int(row["tokens"]),
        cost=float(row["cost"]),
        interrupted=bool(int(row["interrupted"])),
        dropped_count=int(row["dropped_count"]),
    )


def _turn_range_or_none(start: Any, end: Any) -> TurnRange | None:
    if start is None or end is None:
        return None
    return TurnRange(start=int(start), end=int(end))


def _maybe_epoch(value: Any) -> float | None:
    return epoch_from_iso(str(value)) if value is not None else None


def _token_hash(secret: str) -> str:
    """Deterministic sha256 digest of a bearer secret (never reversible)."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _decode_token(row: sqlite3.Row) -> Token:
    return Token(
        token_id=str(row["token_id"]),
        profile_id=str(row["profile_id"]),
        scopes=tuple(json.loads(str(row["scopes"]))) if row["scopes"] else (),
        issued_at=epoch_from_iso(str(row["issued_at"])),
        expires_at=_maybe_epoch(row["expires_at"]),
        revoked=bool(int(row["revoked"])),
    )


def _decode_user(row: sqlite3.Row) -> StoredUser:
    return StoredUser(
        user_id=str(row["user_id"]),
        username=str(row["username"]),
        password_hash=str(row["password_hash"]),
        role=str(row["role"]),
        created_at=epoch_from_iso(str(row["created_at"])),
    )
