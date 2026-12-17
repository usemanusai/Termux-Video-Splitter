"""Durable delivery queue backed by SQLite.

Every stored file is an artifact. Every artifact owes one delivery to each
enabled destination. The queue survives crashes and restarts, which is what
lets the watchdog delete a local file the moment all its deliveries are
confirmed, and never before.
"""

from __future__ import annotations

import random
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from .h264 import now_ms

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    source     TEXT NOT NULL CHECK (source IN ('live', 'import')),
    dir        TEXT NOT NULL,
    started_ms INTEGER NOT NULL,
    ended_ms   INTEGER,
    state      TEXT NOT NULL CHECK (state IN ('recording', 'finalized'))
);
CREATE TABLE IF NOT EXISTS artifacts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL CHECK (kind IN ('frame', 'doc')),
    rel_path      TEXT NOT NULL,
    bytes         INTEGER NOT NULL CHECK (bytes >= 0),
    sha256        TEXT NOT NULL,
    captured_ms   INTEGER NOT NULL,
    caption       TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL CHECK (state IN ('held', 'ready', 'dropped')),
    local_present INTEGER NOT NULL DEFAULT 1 CHECK (local_present IN (0, 1)),
    created_ms    INTEGER NOT NULL,
    UNIQUE (session_id, rel_path)
);
CREATE TABLE IF NOT EXISTS deliveries (
    artifact_id     INTEGER NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
    sink            TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('pending', 'done', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_ms INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT NOT NULL DEFAULT '',
    pending_state   TEXT NOT NULL DEFAULT '',
    queued_ms       INTEGER NOT NULL,
    updated_ms      INTEGER NOT NULL,
    PRIMARY KEY (artifact_id, sink)
);
CREATE INDEX IF NOT EXISTS deliveries_by_sink ON deliveries (sink, state, next_attempt_ms);
CREATE INDEX IF NOT EXISTS artifacts_by_session ON artifacts (session_id, state);
CREATE INDEX IF NOT EXISTS artifacts_local ON artifacts (local_present, state);
"""

RETRY_BASE_S = 5.0
RETRY_CAP_S = 600.0


def retry_delay_s(attempts: int) -> float:
    """Exponential backoff with jitter: 5 s, 10 s, 20 s ... capped at 10 minutes."""
    delay = min(RETRY_CAP_S, RETRY_BASE_S * (2 ** max(0, attempts - 1)))
    return delay * random.uniform(0.8, 1.2)


@dataclass(frozen=True)
class Artifact:
    id: int
    session_id: str
    session_dir: str
    kind: str
    rel_path: str
    bytes: int
    sha256: str
    captured_ms: int
    caption: str
    queued_ms: int = 0
    # The last delivery error this item produced at this destination.
    last_error: str = ""
    # Structured delivery state this sink recorded with its last retry, as
    # JSON. The email sink keeps the full set of refused recipients here,
    # because reconstructing it from the error text could read a diagnostic
    # that the queue truncates.
    pending_state: str = ""

    @property
    def path(self) -> Path:
        return Path(self.session_dir) / self.rel_path


class Store:
    """Thread-safe wrapper around the queue database."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            # FULL: a delivery confirmed to a destination must still be
            # confirmed after the phone loses power, or the local copy would
            # be recycled while one destination never received it.
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(_SCHEMA)
            row = self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                self._db.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row["value"]) == 1 and SCHEMA_VERSION == 2:
                # Version 2 added the structured pending-recipient state for
                # the email sink; the diagnostic text alone could be truncated.
                self._db.execute("ALTER TABLE deliveries ADD COLUMN pending_state TEXT NOT NULL DEFAULT ''")
                self._db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION),))
            elif int(row["value"]) != SCHEMA_VERSION:
                raise RuntimeError(
                    f"queue database {path} has schema {row['value']}, this build needs {SCHEMA_VERSION}"
                )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def create_session(self, session_id: str, source: str, directory: Path, started_ms: int) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions (id, source, dir, started_ms, state) VALUES (?, ?, ?, ?, 'recording')",
                (session_id, source, str(directory), started_ms),
            )

    def finish_session(self, session_id: str, ended_ms: int) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE sessions SET state='finalized', ended_ms=? WHERE id=?", (ended_ms, session_id)
            )

    def unfinished_sessions(self) -> list[tuple[str, str, str, int]]:
        """Sessions a previous run left open: id, source, directory, start time."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, source, dir, started_ms FROM sessions WHERE state='recording' ORDER BY started_ms"
            ).fetchall()
        return [(r["id"], r["source"], r["dir"], r["started_ms"]) for r in rows]

    def add_artifact(
        self,
        session_id: str,
        kind: str,
        rel_path: str,
        size: int,
        sha256: str,
        captured_ms: int,
        caption: str,
        state: str,
    ) -> int:
        """Insert an artifact, or refresh it when the same file is written again."""
        stamp = now_ms()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT id FROM artifacts WHERE session_id=? AND rel_path=?", (session_id, rel_path)
                ).fetchone()
                if row is None:
                    cursor = self._db.execute(
                        "INSERT INTO artifacts (session_id, kind, rel_path, bytes, sha256, captured_ms, caption,"
                        " state, local_present, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                        (session_id, kind, rel_path, size, sha256, captured_ms, caption, state, stamp),
                    )
                    artifact_id = int(cursor.lastrowid)
                else:
                    artifact_id = int(row["id"])
                    self._db.execute(
                        "UPDATE artifacts SET bytes=?, sha256=?, captured_ms=?, caption=?, state=?,"
                        " local_present=1 WHERE id=?",
                        (size, sha256, captured_ms, caption, state, artifact_id),
                    )
                    self._db.execute("DELETE FROM deliveries WHERE artifact_id=?", (artifact_id,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return artifact_id

    def set_caption(self, artifact_id: int, caption: str) -> None:
        with self._lock:
            self._db.execute("UPDATE artifacts SET caption=? WHERE id=?", (caption, artifact_id))

    def release(self, artifact_ids: list[int], sinks_by_kind: dict[str, list[str]]) -> None:
        """Mark held artifacts ready and queue one delivery per destination."""
        if not artifact_ids:
            return
        stamp = now_ms()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for artifact_id in artifact_ids:
                    row = self._db.execute(
                        "SELECT kind, state FROM artifacts WHERE id=?", (artifact_id,)
                    ).fetchone()
                    if row is None or row["state"] == "dropped":
                        continue
                    self._db.execute("UPDATE artifacts SET state='ready' WHERE id=?", (artifact_id,))
                    for sink in sinks_by_kind.get(row["kind"], []):
                        self._db.execute(
                            "INSERT OR IGNORE INTO deliveries (artifact_id, sink, state, queued_ms, updated_ms)"
                            " VALUES (?, ?, 'pending', ?, ?)",
                            (artifact_id, sink, stamp, stamp),
                        )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def drop(self, artifact_ids: list[int]) -> list[Path]:
        """Mark artifacts dropped and return their local paths for deletion."""
        paths: list[Path] = []
        with self._lock:
            for artifact_id in artifact_ids:
                # One transaction per artifact: a crash between the update and
                # the delete must not leave pending delivery rows attached to
                # a dropped artifact, where nothing would ever transition them.
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    row = self._db.execute(
                        "SELECT a.rel_path, s.dir FROM artifacts a JOIN sessions s ON s.id=a.session_id WHERE a.id=?",
                        (artifact_id,),
                    ).fetchone()
                    if row is None:
                        self._db.execute("COMMIT")
                        continue
                    self._db.execute(
                        "UPDATE artifacts SET state='dropped', local_present=0 WHERE id=?", (artifact_id,)
                    )
                    self._db.execute("DELETE FROM deliveries WHERE artifact_id=?", (artifact_id,))
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
                paths.append(Path(row["dir"]) / row["rel_path"])
        return paths

    def held_artifacts(self) -> list[int]:
        """Artifacts a crashed run left on hold."""
        with self._lock:
            rows = self._db.execute("SELECT id FROM artifacts WHERE state='held'").fetchall()
        return [int(r["id"]) for r in rows]

    def artifact_rel_paths(self, session_id: str) -> set[str]:
        """Every stored path the session already has an artifact row for."""
        with self._lock:
            rows = self._db.execute(
                "SELECT rel_path FROM artifacts WHERE session_id=?", (session_id,)
            ).fetchall()
        return {r["rel_path"] for r in rows}

    def dropped_artifact_paths(self, session_id: str) -> list[Path]:
        """Local paths of dropped artifacts, for a final deletion attempt."""
        with self._lock:
            rows = self._db.execute(
                "SELECT a.rel_path, s.dir FROM artifacts a JOIN sessions s ON s.id=a.session_id"
                " WHERE a.session_id=? AND a.state='dropped'",
                (session_id,),
            ).fetchall()
        return [Path(r["dir"]) / r["rel_path"] for r in rows]

    def pending(self, sink: str, limit: int, at_ms: int) -> list[Artifact]:
        """Deliveries for one destination that are due, oldest capture first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT a.id, a.session_id, s.dir, a.kind, a.rel_path, a.bytes, a.sha256, a.captured_ms,"
                " a.caption, d.queued_ms, d.last_error, d.pending_state FROM deliveries d"
                " JOIN artifacts a ON a.id=d.artifact_id JOIN sessions s ON s.id=a.session_id"
                " WHERE d.sink=? AND d.state='pending' AND d.next_attempt_ms<=? AND a.state='ready'"
                " ORDER BY a.captured_ms, a.id LIMIT ?",
                (sink, at_ms, limit),
            ).fetchall()
        return [
            Artifact(
                id=int(r["id"]), session_id=r["session_id"], session_dir=r["dir"], kind=r["kind"],
                rel_path=r["rel_path"], bytes=int(r["bytes"]), sha256=r["sha256"],
                captured_ms=int(r["captured_ms"]), caption=r["caption"], queued_ms=int(r["queued_ms"]),
                last_error=r["last_error"], pending_state=r["pending_state"],
            )
            for r in rows
        ]

    def mark_done(self, artifact_id: int, sink: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE deliveries SET state='done', attempts=attempts+1, last_error='', updated_ms=?"
                " WHERE artifact_id=? AND sink=?",
                (now_ms(), artifact_id, sink),
            )

    def mark_retry(
        self, artifact_id: int, sink: str, error: str, retry_after_s: float | None = None,
        pending_state: str = "",
    ) -> None:
        stamp = now_ms()
        with self._lock:
            row = self._db.execute(
                "SELECT attempts FROM deliveries WHERE artifact_id=? AND sink=?", (artifact_id, sink)
            ).fetchone()
            attempts = (int(row["attempts"]) if row else 0) + 1
            delay = retry_after_s if retry_after_s is not None else retry_delay_s(attempts)
            self._db.execute(
                "UPDATE deliveries SET attempts=?, next_attempt_ms=?, last_error=?, pending_state=?, updated_ms=?"
                " WHERE artifact_id=? AND sink=?",
                (
                    attempts, stamp + int(delay * 1000), error[:500], pending_state, stamp,
                    artifact_id, sink,
                ),
            )

    def mark_failed(self, artifact_id: int, sink: str, error: str) -> None:
        with self._lock:
            # A permanent verdict ends the waiting set: if this delivery is
            # ever re-queued by hand, it starts from the full recipient list
            # instead of a refusal that may be stale by then.
            self._db.execute(
                "UPDATE deliveries SET state='failed', attempts=attempts+1, last_error=?,"
                " pending_state='', updated_ms=? WHERE artifact_id=? AND sink=?",
                (error[:500], now_ms(), artifact_id, sink),
            )

    def retry_failed(self, sink: str | None = None) -> int:
        """Put permanently failed deliveries back in the queue."""
        with self._lock:
            if sink is None:
                cursor = self._db.execute(
                    "UPDATE deliveries SET state='pending', next_attempt_ms=0 WHERE state='failed'"
                )
            else:
                cursor = self._db.execute(
                    "UPDATE deliveries SET state='pending', next_attempt_ms=0 WHERE state='failed' AND sink=?",
                    (sink,),
                )
            return cursor.rowcount

    def remove_unknown_sinks(self, known: list[str]) -> int:
        """Discard queued deliveries for destinations that no longer exist."""
        with self._lock:
            if known:
                marks = ",".join("?" for _ in known)
                cursor = self._db.execute(
                    f"DELETE FROM deliveries WHERE state!='done' AND sink NOT IN ({marks})", known
                )
            else:
                cursor = self._db.execute("DELETE FROM deliveries WHERE state!='done'")
            return cursor.rowcount

    def queue_stats(self) -> dict[str, dict[str, int | str]]:
        """Per destination: pending, done and failed counts plus the latest error."""
        stats: dict[str, dict[str, int | str]] = {}
        with self._lock:
            rows = self._db.execute(
                "SELECT sink, state, COUNT(*) AS n FROM deliveries GROUP BY sink, state"
            ).fetchall()
            for r in rows:
                stats.setdefault(r["sink"], {"pending": 0, "done": 0, "failed": 0, "last_error": ""})[r["state"]] = int(r["n"])
            errors = self._db.execute(
                "SELECT sink, last_error FROM deliveries WHERE last_error!='' AND state!='done'"
                " ORDER BY updated_ms DESC LIMIT 500"
            ).fetchall()
            seen: set[str] = set()
            for r in errors:
                if r["sink"] in seen:
                    continue
                seen.add(r["sink"])
                stats.setdefault(r["sink"], {"pending": 0, "done": 0, "failed": 0, "last_error": ""})["last_error"] = r["last_error"]
        return stats

    def pending_total(self, sinks: list[str] | None = None) -> int:
        with self._lock:
            if sinks is None:
                row = self._db.execute(
                    "SELECT COUNT(*) AS n FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id"
                    " WHERE d.state='pending' AND a.state='ready'"
                ).fetchone()
            elif not sinks:
                return 0
            else:
                marks = ",".join("?" for _ in sinks)
                row = self._db.execute(
                    "SELECT COUNT(*) AS n FROM deliveries d JOIN artifacts a ON a.id=d.artifact_id"
                    f" WHERE d.state='pending' AND a.state='ready' AND d.sink IN ({marks})",
                    sinks,
                ).fetchone()
        return int(row["n"])

    def recyclable(self, limit: int = 200) -> list[tuple[int, Path]]:
        """Ready artifacts still on disk whose deliveries all succeeded."""
        with self._lock:
            rows = self._db.execute(
                "SELECT a.id, a.rel_path, s.dir FROM artifacts a JOIN sessions s ON s.id=a.session_id"
                " WHERE a.local_present=1 AND a.state='ready'"
                " AND EXISTS (SELECT 1 FROM deliveries d WHERE d.artifact_id=a.id)"
                " AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.artifact_id=a.id AND d.state!='done')"
                " ORDER BY a.id LIMIT ?",
                (limit,),
            ).fetchall()
        return [(int(r["id"]), Path(r["dir"]) / r["rel_path"]) for r in rows]

    def mark_recycled(self, artifact_ids: list[int]) -> None:
        with self._lock:
            self._db.executemany(
                "UPDATE artifacts SET local_present=0 WHERE id=?", [(a,) for a in artifact_ids]
            )

    def session_counts(self, session_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT state, COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS b FROM artifacts"
                " WHERE session_id=? AND kind='frame' GROUP BY state",
                (session_id,),
            ).fetchall()
        counts = {"held": 0, "ready": 0, "dropped": 0, "bytes": 0}
        for r in rows:
            counts[r["state"]] = int(r["n"])
            if r["state"] != "dropped":
                counts["bytes"] += int(r["b"])
        return counts

    def finished_without_local(self) -> list[tuple[str, str]]:
        """Finalized sessions whose files have all left the phone, with a queue that is empty."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, dir FROM sessions WHERE state='finalized'"
                " AND EXISTS (SELECT 1 FROM artifacts a WHERE a.session_id=sessions.id AND a.state='ready')"
                " AND NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.session_id=sessions.id AND ("
                "  (a.local_present=1 AND a.state!='dropped') OR EXISTS ("
                "   SELECT 1 FROM deliveries d WHERE d.artifact_id=a.id AND d.state!='done')))"
            ).fetchall()
        return [(r["id"], r["dir"]) for r in rows]

    def prune_finished(self) -> int:
        """Forget finalized sessions that have nothing left to deliver or keep."""
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM sessions WHERE state='finalized' AND NOT EXISTS ("
                " SELECT 1 FROM artifacts a WHERE a.session_id=sessions.id AND ("
                "  a.local_present=1 OR EXISTS ("
                "   SELECT 1 FROM deliveries d WHERE d.artifact_id=a.id AND d.state!='done')))"
            )
            return cursor.rowcount
