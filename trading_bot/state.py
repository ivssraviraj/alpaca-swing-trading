"""Durable journal and whole-run single-writer lock. No secrets stored here."""

from __future__ import annotations

import base64
import json
import sqlite3
import uuid
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .diagnostics import audit_summary, emit, run_id, safe_value, traced
from .models import fingerprint


class Store:
    @traced("state.connect")
    def __init__(self, path: Path, database_url: str = "", debug_traces_enabled=True):
        self.path = path
        self.postgres = bool(database_url)
        self.locked = False
        self._audit_ids = []
        self._scan_traces = []
        self._statements = 0
        self._bar_bytes = 0
        self._bar_write_bytes = 0
        self._intent_bytes = 0
        self.debug_traces_enabled = debug_traces_enabled
        emit("state_backend", backend="postgresql" if database_url else "sqlite")
        if database_url:
            import psycopg

            self.db = psycopg.connect(database_url, autocommit=True, connect_timeout=10)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
        for statement in (
            "CREATE TABLE IF NOT EXISTS bar_cache ("
            "scope TEXT NOT NULL, session_date TEXT NOT NULL, symbol TEXT NOT NULL, "
            "value TEXT NOT NULL, PRIMARY KEY(scope, session_date, symbol))",
            "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS audit (id TEXT PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS audit_kind_at_id ON audit(kind,at,id)",
            "CREATE TABLE IF NOT EXISTS intents (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL)",
        ):
            self.execute(statement)

    def execute(self, sql, params=()):
        self._statements += 1
        return self.db.execute(sql.replace("?", "%s") if self.postgres else sql, params)

    @contextmanager
    def writer(self):
        import fcntl

        handle = None
        acquired = False
        try:
            emit("writer_lock_requested", backend="postgresql" if self.postgres else "sqlite")
            if self.postgres:
                acquired = self.execute("SELECT pg_try_advisory_lock(714209331)").fetchone()[0]
            else:
                handle = self.path.with_suffix(".lock").open("a")
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    pass
            if not acquired:
                emit("writer_lock_busy", "WARNING")
                raise RuntimeError("Another trading invocation holds the writer lock")
            self.locked = True
            emit("writer_lock_acquired")
            yield self
        finally:
            self.locked = False
            if acquired and self.postgres:
                self.execute("SELECT pg_advisory_unlock(714209331)")
            if handle:
                handle.close()
            emit("writer_lock_released", acquired=acquired)

    def require_lock(self):
        if not self.locked:
            raise RuntimeError("Durable writer lock required")
        if self.postgres:
            # A lost PostgreSQL session also loses its advisory lock. Never reconnect
            # and continue execution under a stale lock flag.
            self.execute("SELECT 1")

    def get(self, key, default=None):
        row = self.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def get_many(self, keys):
        keys = list(dict.fromkeys(keys))
        values = {}
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            slots = ",".join("?" for _ in batch)
            rows = self.execute(f"SELECT key,value FROM kv WHERE key IN ({slots})", batch)
            values.update((key, json.loads(value)) for key, value in rows)
        return values

    def put(self, key, value):
        self.require_lock()
        self.execute(
            "INSERT INTO kv(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, default=str, sort_keys=True)),
        )

    def get_bars(self, scope, session_date, symbols):
        cached = {}
        symbols = list(dict.fromkeys(symbols))
        for start in range(0, len(symbols), 500):
            batch = symbols[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            # PostgreSQL binary results avoid sending base64 overhead over the wire.
            column = "decode(value, 'base64')" if self.postgres else "value"
            sql = (
                f"SELECT symbol,{column} FROM bar_cache WHERE scope=? AND session_date=? "
                f"AND symbol IN ({placeholders})"
            )
            params = (scope, session_date, *batch)
            if self.postgres:
                self._statements += 1
            rows = (
                self.db.execute(sql.replace("?", "%s"), params, binary=True)
                if self.postgres
                else self.execute(sql, params)
            )
            for symbol, value in rows:
                self._bar_bytes += len(value)
                packed = value if self.postgres else base64.b64decode(value)
                cached[symbol] = json.loads(zlib.decompress(packed))
        return cached

    def put_bars(self, scope, session_date, frames):
        if not frames:
            return
        self.require_lock()
        sql = (
            "INSERT INTO bar_cache(scope,session_date,symbol,value) VALUES (?,?,?,?) "
            "ON CONFLICT(scope,session_date,symbol) DO UPDATE SET value=excluded.value"
        )

        def rows():
            for symbol, frame in frames.items():
                packed = zlib.compress(json.dumps(frame, separators=(",", ":")).encode())
                encoded = base64.b64encode(packed).decode()
                self._bar_write_bytes += len(encoded)
                self._statements += 1
                yield scope, session_date, symbol, encoded

        cursor = self.db.cursor()
        try:
            cursor.executemany(sql.replace("?", "%s") if self.postgres else sql, rows())
        finally:
            cursor.close()
        self.execute(
            "DELETE FROM bar_cache WHERE scope=? AND session_date<?",
            (scope, session_date),
        )

    def audit(self, kind, payload, at=None, key=None):
        self.require_lock()
        identifier = key or str(uuid.uuid4())
        result = self.execute(
            "INSERT INTO audit VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (
                identifier,
                (at or datetime.now(timezone.utc)).isoformat(),
                kind,
                json.dumps(payload, default=str, sort_keys=True),
            ),
        )
        if result.rowcount == 1:
            self._audit_ids.append(identifier)
        level = (
            "WARNING"
            if "failure" in kind
            or "warning" in kind
            or kind in {"candidate_rejected", "entry_freeze"}
            else "INFO"
        )
        emit(
            "audit." + kind,
            level,
            audit_id=identifier,
            audit_at=at,
            details=audit_summary(kind, payload),
        )
        return identifier

    def trace(self, kind, payload, at=None):
        if self.debug_traces_enabled:
            detail = safe_value({**payload, "run_id": run_id()})
            if kind != "scan_diagnostic":
                self.audit(kind, detail, at)
                return
            # Per-symbol debug traces belong to the run artifact. No trading
            # decision, ledger checkpoint or candidate record uses this path.
            if not self.locked:
                raise RuntimeError("Durable writer lock required")
            identifier = str(uuid.uuid4())
            self._scan_traces.append(
                dict(
                    id=identifier,
                    kind=kind,
                    payload=detail,
                    at=(at or datetime.now(timezone.utc)).isoformat(),
                )
            )
            emit(
                "audit." + kind,
                "INFO",
                audit_id=identifier,
                audit_at=at,
                details=audit_summary(kind, detail),
            )

    def events(self, kind=None, *, start=None, end=None):
        filters, params = [], []
        for clause, value in (("kind=?", kind), ("at>=?", start), ("at<?", end)):
            if value is not None:
                filters.append(clause)
                params.append(value)
        rows = self.execute(
            "SELECT id,at,kind,payload FROM audit"
            + (" WHERE " + " AND ".join(filters) if filters else "")
            + " ORDER BY at,id",
            tuple(params),
        ).fetchall()
        return [dict(id=r[0], at=r[1], kind=r[2], payload=json.loads(r[3])) for r in rows]

    def intent(self, identifier, symbol, payload):
        self.require_lock()
        result = self.execute(
            "INSERT INTO intents VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (identifier, symbol, json.dumps(payload, default=str), "RESERVED"),
        )
        return result.rowcount == 1

    def submission_intent(self, identifier):
        # Submission must re-read the entire original approval from durable state.
        row = self.execute(
            "SELECT id,symbol,payload,state FROM intents WHERE id=?", (identifier,)
        ).fetchone()
        if row:
            self._intent_bytes += len(row[2].encode())
        return (
            dict(id=row[0], symbol=row[1], payload=json.loads(row[2]), state=row[3])
            if row
            else None
        )

    def intents(self, *, compact=False):
        column = "payload"
        if compact and self.postgres:
            column = "(payload::jsonb - 'events' - 'news' - 'approval')::text"
        elif compact:
            column = "json_remove(payload, '$.events', '$.news', '$.approval')"
        rows = self.execute(f"SELECT id,symbol,{column},state FROM intents ORDER BY id").fetchall()
        self._intent_bytes += sum(len(row[2].encode()) for row in rows)
        return [dict(id=r[0], symbol=r[1], payload=json.loads(r[2]), state=r[3]) for r in rows]

    def mark_intent(self, identifier, state):
        self.require_lock()
        self.execute("UPDATE intents SET state=? WHERE id=?", (state, identifier))

    def reserve_ai(self, now, amount, max_cost, max_calls, interval):
        self.require_lock()
        key = "budget:" + now.date().isoformat()
        value = self.get(key, {"reserved_usd": 0.0, "calls": 0})
        last = self.get("ai:last_call")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < interval:
            emit(
                "ai_budget_blocked",
                "WARNING",
                reason="minimum_call_interval",
                minimum_seconds=interval,
            )
            return False
        if value["calls"] >= max_calls or value["reserved_usd"] + amount > max_cost:
            emit(
                "ai_budget_blocked",
                "WARNING",
                reason="daily_limit",
                used=value,
                requested_usd=amount,
                max_cost=max_cost,
                max_calls=max_calls,
            )
            return False
        # Pessimistic reservation is deliberately never refunded after timeout.
        value["calls"] += 1
        value["reserved_usd"] += amount
        self.put(key, value)
        self.put("ai:last_call", now.isoformat())
        emit(
            "ai_budget_reserved",
            reservation_usd=amount,
            daily_usage=value,
            max_cost=max_cost,
            max_calls=max_calls,
        )
        return True

    @traced("state.export")
    def export(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        # Read only rows inserted through this Store. SQL excludes rolled-back inserts.
        events = list(self._scan_traces)
        for start in range(0, len(self._audit_ids), 500):
            batch = self._audit_ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self.execute(
                f"SELECT id,at,kind,payload FROM audit WHERE id IN ({placeholders})", batch
            )
            events.extend(dict(id=r[0], at=r[1], kind=r[2], payload=json.loads(r[3])) for r in rows)
        events.sort(key=lambda row: (row["at"], row["id"]))
        (directory / "audit.jsonl").write_text("".join(json.dumps(r) + "\n" for r in events))
        records = [row for row in events if row["kind"] == "research_record"]
        archive = {
            "provenance": "Forward runtime records; no generated historical approvals",
            "approvals": {},
            "events": [],
            "identities": {},
            "calendar_snapshots": [],
        }
        event_map = {}
        from .models import Candidate

        for row in records:
            record = row["payload"]
            candidate = Candidate.model_validate(record["candidate"])
            archive["approvals"][candidate.signal_id] = record
            archive["identities"][candidate.symbol] = {
                "name": candidate.company,
                "sector": candidate.sector,
            }
            event_map.update({e["id"] + e["known_at"]: e for e in record["events"]})
        archive["events"] = list(event_map.values())
        archive["calendar_snapshots"] = [
            e["payload"] for e in events if e["kind"] == "calendar_snapshot"
        ]
        (directory / "forward_archive.json").write_text(json.dumps(archive, indent=2))
        emit(
            "audit_exported",
            "INFO",
            audit_events=len(events),
            approvals=len(archive["approvals"]),
            calendar_snapshots=len(archive["calendar_snapshots"]),
        )
        emit(
            "database_activity",
            "INFO",
            statements=self._statements,
            durable_audit_rows=len(events) - len(self._scan_traces),
            artifact_scan_traces=len(self._scan_traces),
            bar_read_bytes=self._bar_bytes,
            bar_write_bytes=self._bar_write_bytes,
            intent_read_bytes=self._intent_bytes,
        )
        return fingerprint(events)

    def close(self):
        self.db.close()
