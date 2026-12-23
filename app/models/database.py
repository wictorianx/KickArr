import sqlite3
import os
import logging
import json
from typing import List, Optional, Any, Dict

logger = logging.getLogger(__name__)

class KickDB:
    """Handles SQLite database interactions for KickArr."""

    def __init__(self, db_path: str = "data/kickarr.db") -> None:
        """Initializes the database connection and ensures the schema exists."""
        db_path = os.path.expanduser(db_path)
        try:
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            # Add timeout to prevent locking errors with threaded scheduler
            self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
            self.conn.row_factory = sqlite3.Row
            # WAL mode allows concurrent readers + one writer, reducing lock contention
            self.conn.execute("PRAGMA journal_mode=WAL")
            self._bootstrap()
        except OSError as e:
            logger.error("Failed to create database directory: %s", e)
            raise
        except sqlite3.Error as e:
            logger.error("Failed to connect to database: %s", e)
            raise

    def _bootstrap(self) -> None:
        """Creates the necessary tables if they do not exist."""
        try:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS vods (
                    id TEXT PRIMARY KEY,
                    streamer TEXT,
                    title TEXT,
                    url TEXT,
                    status TEXT DEFAULT 'pending',
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            columns = {row[1] for row in self.conn.execute("PRAGMA table_info(vods)")}
            if "local_path" not in columns:
                self.conn.execute("ALTER TABLE vods ADD COLUMN local_path TEXT")
            if "attempts" not in columns:
                self.conn.execute("ALTER TABLE vods ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            if "last_error" not in columns:
                self.conn.execute("ALTER TABLE vods ADD COLUMN last_error TEXT")
            if "audio_path" not in columns:
                self.conn.execute("ALTER TABLE vods ADD COLUMN audio_path TEXT")
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS vod_archive_segments (
                    vod_id TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'main',
                    segment_index INTEGER NOT NULL,
                    remote_id TEXT,
                    message_id TEXT,
                    chat_id TEXT,
                    message_url TEXT,
                    metadata TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (vod_id, backend, kind, segment_index),
                    FOREIGN KEY (vod_id) REFERENCES vods(id)
                )
            """)
            # Migrate existing tables that predate the ``kind`` column.
            columns = {row[1] for row in self.conn.execute("PRAGMA table_info(vod_archive_segments)")}
            if "kind" not in columns:
                self.conn.execute("ALTER TABLE vod_archive_segments RENAME TO vod_archive_segments_old")
                self.conn.execute("""
                    CREATE TABLE vod_archive_segments (
                        vod_id TEXT NOT NULL,
                        backend TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'main',
                        segment_index INTEGER NOT NULL,
                        remote_id TEXT,
                        message_id TEXT,
                        chat_id TEXT,
                        message_url TEXT,
                        metadata TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (vod_id, backend, kind, segment_index),
                        FOREIGN KEY (vod_id) REFERENCES vods(id)
                    )
                """)
                self.conn.execute("""
                    INSERT INTO vod_archive_segments
                        (vod_id, backend, kind, segment_index, remote_id, message_id, chat_id, message_url, metadata, created_at)
                    SELECT vod_id, backend, 'main', segment_index, remote_id, message_id, chat_id, message_url, metadata, created_at
                    FROM vod_archive_segments_old
                """)
                self.conn.execute("DROP TABLE vod_archive_segments_old")

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS vod_archives (
                    vod_id TEXT NOT NULL,
                    backend TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'main',
                    remote_id TEXT,
                    message_id TEXT,
                    chat_id TEXT,
                    message_url TEXT,
                    metadata TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (vod_id, backend, kind),
                    FOREIGN KEY (vod_id) REFERENCES vods(id)
                )
            """)
            columns = {row[1] for row in self.conn.execute("PRAGMA table_info(vod_archives)")}
            if "kind" not in columns:
                self.conn.execute("ALTER TABLE vod_archives RENAME TO vod_archives_old")
                self.conn.execute("""
                    CREATE TABLE vod_archives (
                        vod_id TEXT NOT NULL,
                        backend TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'main',
                        remote_id TEXT,
                        message_id TEXT,
                        chat_id TEXT,
                        message_url TEXT,
                        metadata TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (vod_id, backend, kind),
                        FOREIGN KEY (vod_id) REFERENCES vods(id)
                    )
                """)
                self.conn.execute("""
                    INSERT INTO vod_archives
                        (vod_id, backend, kind, remote_id, message_id, chat_id, message_url, metadata, created_at)
                    SELECT vod_id, backend, 'main', remote_id, message_id, chat_id, message_url, metadata, created_at
                    FROM vod_archives_old
                """)
                self.conn.execute("DROP TABLE vod_archives_old")
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error("Database bootstrap failed: %s", e)
            raise

    def add_vod(self, v_id: str, streamer: str, title: str, url: str) -> None:
        """Adds a new VOD to the database. Ignores duplicates."""
        try:
            self.conn.execute("""
                INSERT OR IGNORE INTO vods (id, streamer, title, url) 
                VALUES (?, ?, ?, ?)
            """, (v_id, streamer, title, url))
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error("Failed to add VOD %s: %s", v_id, e)

    def get_pending_vods(self) -> List[sqlite3.Row]:
        """Retrieves all VODs with 'pending' status."""
        try:
            cursor = self.conn.execute("SELECT * FROM vods WHERE status = 'pending'")
            return cursor.fetchall()
        except sqlite3.Error as e:
            logger.error("Failed to fetch pending VODs: %s", e)
            return []

    def claim_next_task(self, streamer_slugs: Optional[List[str]] = None) -> Optional[sqlite3.Row]:
        """Atomically claims and returns the next pending VOD task.

        Tasks are claimed in streamer priority order (matching the order of
        ``streamer_slugs`` from config), then by ``created_at`` (FIFO) within
        each streamer. If ``streamer_slugs`` is omitted, falls back to pure FIFO.

        Uses UPDATE ... RETURNING so concurrent scheduler instances cannot
        both pick up the same task. The claimed task is set to 'downloading';
        recover_interrupted() resets any stale 'downloading' tasks on restart.
        """
        try:
            if streamer_slugs:
                # Build a CASE expression that maps each streamer to its priority index.
                case_parts = []
                params: List[Any] = []
                for idx, slug in enumerate(streamer_slugs):
                    case_parts.append("WHEN streamer = ? THEN ?")
                    params.extend([slug, idx])
                case_expr = "CASE " + " ".join(case_parts) + " ELSE 9999 END"
                sql = (
                    "UPDATE vods SET status = 'downloading' WHERE id = ("
                    "SELECT id FROM vods WHERE status = 'pending' "
                    "ORDER BY " + case_expr + ", created_at ASC LIMIT 1"
                    ") RETURNING *"
                )
                cursor = self.conn.execute(sql, params)
            else:
                cursor = self.conn.execute(
                    "UPDATE vods SET status = 'downloading' WHERE id = ("
                    "SELECT id FROM vods WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
                    ") RETURNING *"
                )
            row = cursor.fetchone()
            if row:
                self.conn.commit()
                return row
            self.conn.commit()
            return None
        except sqlite3.Error as e:
            self.conn.rollback()
            logger.error("Failed to claim next task: %s", e)
            return None

    def get_next_task(self) -> Optional[sqlite3.Row]:
        """Retrieves the next VOD task (FIFO). Prefers pending, falls back to failed.

        Kept for backward compatibility; claim_next_task() is preferred for
        concurrent queue processing.
        """
        try:
            cursor = self.conn.execute(
                "SELECT * FROM vods WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
            )
            row = cursor.fetchone()
            if row:
                return row
            # No pending tasks; retry failed ones so they get another chance.
            cursor = self.conn.execute(
                "SELECT * FROM vods WHERE status = 'failed' ORDER BY created_at ASC LIMIT 1"
            )
            return cursor.fetchone()
        except sqlite3.Error as e:
            logger.error("Failed to fetch next task: %s", e)
            return None

    def record_failure(self, v_id: str, error: str, max_attempts: int) -> str:
        """Record an attempt and leave retryable failures queued for the next poll."""
        try:
            row = self.conn.execute("SELECT attempts FROM vods WHERE id = ?", (v_id,)).fetchone()
            attempts = int(row["attempts"] or 0) if row else 0
            status = "failed" if attempts >= max_attempts else "pending"
            self.conn.execute(
                "UPDATE vods SET status = ?, last_error = ? WHERE id = ?",
                (status, error[:4000], v_id),
            )
            self.conn.commit()
            return status
        except sqlite3.Error as e:
            logger.error("Failed to record error for %s: %s", v_id, e)
            return "failed"

    def requeue_failed(self, v_id: str) -> bool:
        """Allow an operator to manually retry a task after its retry budget is exhausted."""
        try:
            cursor = self.conn.execute(
                "UPDATE vods SET status = 'pending', attempts = 0, last_error = NULL WHERE id = ? AND status = 'failed'",
                (v_id,),
            )
            self.conn.commit()
            return cursor.rowcount == 1
        except sqlite3.Error as e:
            logger.error("Failed to requeue VOD %s: %s", v_id, e)
            return False

    def increment_attempts(self, v_id: str) -> int:
        try:
            self.conn.execute("UPDATE vods SET attempts = attempts + 1 WHERE id = ?", (v_id,))
            self.conn.commit()
            row = self.conn.execute("SELECT attempts FROM vods WHERE id = ?", (v_id,)).fetchone()
            return int(row["attempts"]) if row else 1
        except sqlite3.Error as e:
            logger.error("Failed to increment attempts for %s: %s", v_id, e)
            return 1

    def recover_interrupted(self) -> int:
        """Requeue work left in an in-progress state by an unclean shutdown."""
        try:
            cursor = self.conn.execute(
                "UPDATE vods SET status = 'pending', attempts = 0, last_error = NULL "
                "WHERE status IN ('downloading', 'uploading', 'streaming', 'failed')"
            )
            self.conn.commit()
            return cursor.rowcount
        except sqlite3.Error as e:
            logger.error("Failed to recover interrupted VODs: %s", e)
            return 0

    def update_status(self, v_id: str, status: str) -> None:
        """Updates the status of a VOD."""
        try:
            self.conn.execute(
                "UPDATE vods SET status = ?, last_error = CASE WHEN ? = 'completed' THEN NULL ELSE last_error END WHERE id = ?",
                (status, status, v_id)
            )
            self.conn.commit()
            logger.info("VOD %s updated to %s", v_id, status)
        except sqlite3.Error as e:
            logger.error("Failed to update status for %s: %s", v_id, e)

    def update_local_path(self, v_id: str, local_path: Optional[str]) -> None:
        try:
            self.conn.execute("UPDATE vods SET local_path = ? WHERE id = ?", (local_path, v_id))
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error("Failed to save local path for %s: %s", v_id, e)

    def update_audio_path(self, v_id: str, audio_path: Optional[str]) -> None:
        try:
            self.conn.execute("UPDATE vods SET audio_path = ? WHERE id = ?", (audio_path, v_id))
            self.conn.commit()
        except sqlite3.Error as e:
            logger.error("Failed to save audio path for %s: %s", v_id, e)

    def save_archive_segment(self, v_id: str, backend: str, segment_index: int, result: Any, kind: str = "main") -> None:
        """Checkpoint one Telegram document so a restarted long upload can resume."""
        try:
            self.conn.execute("""
                INSERT OR REPLACE INTO vod_archive_segments
                    (vod_id, backend, kind, segment_index, remote_id, message_id, chat_id, message_url, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                v_id,
                backend,
                kind,
                segment_index,
                result.remote_id,
                result.message_id,
                result.chat_id,
                result.message_url,
                json.dumps(result.metadata or {}),
            ))
            self.conn.commit()
        except (sqlite3.Error, TypeError, ValueError) as e:
            logger.error("Failed to checkpoint archive segment %s for %s: %s", segment_index, v_id, e)
            raise

    def get_archive_segments(self, v_id: str, backend: str, kind: str = "main") -> List[sqlite3.Row]:
        try:
            return self.conn.execute(
                "SELECT * FROM vod_archive_segments WHERE vod_id = ? AND backend = ? AND kind = ? ORDER BY segment_index",
                (v_id, backend, kind),
            ).fetchall()
        except sqlite3.Error as e:
            logger.error("Failed to fetch archive segments for %s: %s", v_id, e)
            return []

    def save_archive_result(self, v_id: str, result: Any, kind: str = "main") -> None:
        """Persist a backend reference so archived files can be monitored/restored."""
        try:
            self.conn.execute("""
                INSERT OR REPLACE INTO vod_archives
                    (vod_id, backend, kind, remote_id, message_id, chat_id, message_url, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                v_id,
                result.backend,
                kind,
                result.remote_id,
                result.message_id,
                result.chat_id,
                result.message_url,
                json.dumps(result.metadata or {}),
            ))
            self.conn.commit()
        except (sqlite3.Error, TypeError, ValueError) as e:
            logger.error("Failed to save archive reference for %s: %s", v_id, e)
            raise

    def get_archives(self, v_id: str) -> List[sqlite3.Row]:
        try:
            return self.conn.execute(
                "SELECT * FROM vod_archives WHERE vod_id = ? ORDER BY created_at", (v_id,)
            ).fetchall()
        except sqlite3.Error as e:
            logger.error("Failed to fetch archive references for %s: %s", v_id, e)
            return []

    def get_history(self, limit: int = 50) -> List[sqlite3.Row]:
        """Retrieves the most recent VODs for the UI."""
        try:
            cursor = self.conn.execute(
                "SELECT * FROM vods ORDER BY created_at DESC LIMIT ?", (limit,)
            )
            return cursor.fetchall()
        except sqlite3.Error as e:
            logger.error("Failed to fetch history: %s", e)
            return []


    def cleanup_old_failed(self, days: int = 30) -> int:
        """Delete failed VOD tasks and their archive records older than N days."""
        try:
            self.conn.execute(
                "DELETE FROM vod_archive_segments WHERE vod_id IN "
                "(SELECT id FROM vods WHERE status = 'failed' "
                "AND created_at < datetime('now', ? || ' days'))",
                (f'-{days}',),
            )
            self.conn.execute(
                "DELETE FROM vod_archives WHERE vod_id IN "
                "(SELECT id FROM vods WHERE status = 'failed' "
                "AND created_at < datetime('now', ? || ' days'))",
                (f'-{days}',),
            )
            cursor = self.conn.execute(
                "DELETE FROM vods WHERE status = 'failed' "
                "AND created_at < datetime('now', ? || ' days')",
                (f'-{days}',),
            )
            self.conn.commit()
            return cursor.rowcount
        except sqlite3.Error as e:
            logger.error("Failed to cleanup old failed VODs: %s", e)
            return 0

    def close(self) -> None:
        """Closes the database connection."""
        if self.conn:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()