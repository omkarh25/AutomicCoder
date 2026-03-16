"""
Async SQLite database layer for AutomicCoder.

Tracks TODOs, AtomicTasks, and Sessions across runs.
Uses aiosqlite for non-blocking database operations.
"""

import logging
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

# SQL schema for initial table creation
SCHEMA_SQL = """
-- TODOs table: top-level work items parsed from TODO.md
CREATE TABLE IF NOT EXISTS todos (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source_file TEXT,
    status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'in_progress', 'done', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Atomic Tasks table: individual triplet-schema work units
CREATE TABLE IF NOT EXISTS atomic_tasks (
    id TEXT PRIMARY KEY,
    todo_id TEXT NOT NULL REFERENCES todos(id),
    session_id TEXT,
    order_idx INTEGER NOT NULL,
    file_target TEXT,
    ast_node_id TEXT,
    node_type TEXT,
    task_type TEXT NOT NULL CHECK(task_type IN ('spec', 'refactor', 'bug_fix')),
    description TEXT,
    expected_behaviour TEXT,
    diff TEXT,
    verdict TEXT DEFAULT 'pending' CHECK(verdict IN ('pass', 'fail', 'pending')),
    verdict_reason TEXT,
    resolved_ast_node_id TEXT,
    resolution_confidence REAL DEFAULT 1.0,
    resolution_strategy TEXT DEFAULT 'exact',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Sessions table: tracks each coding run
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK(mode IN ('manual', 'cicd')),
    provider TEXT,
    model TEXT,
    atoms_passed INTEGER DEFAULT 0,
    atoms_failed INTEGER DEFAULT 0,
    commit_sha TEXT,
    log_path TEXT,
    status TEXT CHECK(status IN ('success', 'partial', 'failed', 'in_progress')),
    created_at TEXT NOT NULL
);
"""


class AutomicDB:
    """
    Async database manager for AutomicCoder.

    Provides CRUD operations for TODOs, AtomicTasks, and Sessions.
    Uses aiosqlite for non-blocking I/O.

    Usage:
        db = AutomicDB("db/tasks.db")
        await db.initialize()
        # ... operations ...
        await db.close()
    """

    def __init__(self, db_path: str) -> None:
        """
        Initialize database manager.

        Args:
            db_path: Path to the SQLite database file.
        """
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        """
        Initialize database connection and create tables if they don't exist.

        Creates parent directories if needed.
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("Initializing database at %s", self.db_path)

        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

        logger.info("Database initialized successfully")

    async def close(self) -> None:
        """Close the database connection."""
        if self._conn:
            await self._conn.close()
            self._conn = None
            logger.info("Database connection closed")

    @property
    def conn(self) -> aiosqlite.Connection:
        """Get the active connection, raising if not initialized."""
        if self._conn is None:
            raise RuntimeError("Database not initialized. Call initialize() first.")
        return self._conn

    # ─── TODO Operations ────────────────────────────────────────────────

    async def insert_todo(self, todo_id: str, title: str, source_file: str) -> None:
        """
        Insert a new TODO item.

        Args:
            todo_id: Unique identifier for the TODO.
            title: Human-readable title.
            source_file: File the TODO was parsed from.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "INSERT OR REPLACE INTO todos (id, title, source_file, status, created_at, updated_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (todo_id, title, source_file, now, now),
        )
        await self.conn.commit()
        logger.debug("Inserted TODO: %s — %s", todo_id, title)

    async def update_todo_status(self, todo_id: str, status: str) -> None:
        """
        Update the status of a TODO item.

        Args:
            todo_id: The TODO to update.
            status: New status ('pending', 'in_progress', 'done', 'failed').
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "UPDATE todos SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, todo_id),
        )
        await self.conn.commit()
        logger.debug("Updated TODO %s status to %s", todo_id, status)

    async def get_all_todos(self) -> list[dict]:
        """Retrieve all TODOs ordered by creation date."""
        cursor = await self.conn.execute(
            "SELECT * FROM todos ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_todo(self, todo_id: str) -> dict | None:
        """Retrieve a single TODO by ID."""
        cursor = await self.conn.execute(
            "SELECT * FROM todos WHERE id = ?", (todo_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    # ─── Atomic Task Operations ─────────────────────────────────────────

    async def insert_atomic_task(
        self,
        task_id: str,
        todo_id: str,
        session_id: str,
        order_idx: int,
        file_target: str,
        ast_node_id: str,
        node_type: str,
        task_type: str,
        description: str,
        expected_behaviour: str,
    ) -> None:
        """
        Insert a new atomic task.

        Args:
            task_id: Unique task identifier.
            todo_id: Parent TODO FK.
            session_id: Session that created this task.
            order_idx: Execution order (WHEN).
            file_target: Target file path (WHO).
            ast_node_id: AST node identifier (WHO).
            node_type: AST node type.
            task_type: spec/refactor/bug_fix (WHAT).
            description: What needs to change.
            expected_behaviour: Expected outcome.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT OR REPLACE INTO atomic_tasks 
            (id, todo_id, session_id, order_idx, file_target, ast_node_id, 
             node_type, task_type, description, expected_behaviour, 
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (task_id, todo_id, session_id, order_idx, file_target, ast_node_id,
             node_type, task_type, description, expected_behaviour, now, now),
        )
        await self.conn.commit()
        logger.debug("Inserted atomic task: %s (order=%d)", task_id, order_idx)

    async def update_atom_verdict(
        self, task_id: str, verdict: str, reason: str | None = None
    ) -> None:
        """
        Update the verdict for an atomic task.

        Args:
            task_id: The task to update.
            verdict: 'pass', 'fail', or 'pending'.
            reason: Optional explanation for the verdict.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "UPDATE atomic_tasks SET verdict = ?, verdict_reason = ?, updated_at = ? WHERE id = ?",
            (verdict, reason, now, task_id),
        )
        await self.conn.commit()
        logger.debug("Updated atom %s verdict to %s", task_id, verdict)

    async def update_atom_diff(self, task_id: str, diff: str) -> None:
        """
        Store the generated diff for an atomic task.

        Args:
            task_id: The task to update.
            diff: Unified diff string.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "UPDATE atomic_tasks SET diff = ?, updated_at = ? WHERE id = ?",
            (diff, now, task_id),
        )
        await self.conn.commit()
        logger.debug("Stored diff for atom %s", task_id)

    async def update_atom_resolution(
        self,
        task_id: str,
        resolved_id: str,
        confidence: float,
        strategy: str,
    ) -> None:
        """
        Update AST resolution healing data for an atomic task.

        Args:
            task_id: The task to update.
            resolved_id: The healed AST node ID.
            confidence: Resolution confidence score (0.0–1.0).
            strategy: Resolution method ('exact', 'fuzzy_sig', 'fuzzy_semantic', 'failed').
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """UPDATE atomic_tasks 
            SET resolved_ast_node_id = ?, resolution_confidence = ?, 
                resolution_strategy = ?, updated_at = ? 
            WHERE id = ?""",
            (resolved_id, confidence, strategy, now, task_id),
        )
        await self.conn.commit()
        logger.debug("Updated atom %s resolution: strategy=%s, confidence=%.2f",
                      task_id, strategy, confidence)

    async def get_atoms_for_todo(self, todo_id: str) -> list[dict]:
        """Retrieve all atomic tasks for a given TODO, ordered by execution order."""
        cursor = await self.conn.execute(
            "SELECT * FROM atomic_tasks WHERE todo_id = ? ORDER BY order_idx",
            (todo_id,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_atoms_for_session(self, session_id: str) -> list[dict]:
        """Retrieve all atomic tasks for a given session."""
        cursor = await self.conn.execute(
            "SELECT * FROM atomic_tasks WHERE session_id = ? ORDER BY order_idx",
            (session_id,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_failed_atoms(self, session_id: str) -> list[dict]:
        """Retrieve all failed atomic tasks for a session (for --fix reruns)."""
        cursor = await self.conn.execute(
            "SELECT * FROM atomic_tasks WHERE session_id = ? AND verdict = 'fail' ORDER BY order_idx",
            (session_id,),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ─── Session Operations ─────────────────────────────────────────────

    async def insert_session(
        self,
        session_id: str,
        mode: str,
        provider: str,
        model: str,
        log_path: str,
    ) -> None:
        """
        Insert a new coding session.

        Args:
            session_id: Unique session identifier.
            mode: 'manual' or 'cicd'.
            provider: LLM provider name.
            model: Model name used.
            log_path: Path to session log file.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT INTO sessions 
            (id, mode, provider, model, log_path, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'in_progress', ?)""",
            (session_id, mode, provider, model, log_path, now),
        )
        await self.conn.commit()
        logger.info("Created session: %s (mode=%s, provider=%s, model=%s)",
                     session_id, mode, provider, model)

    async def update_session_result(
        self,
        session_id: str,
        status: str,
        atoms_passed: int,
        atoms_failed: int,
        commit_sha: str | None = None,
    ) -> None:
        """
        Update session with final results.

        Args:
            session_id: The session to update.
            status: 'success', 'partial', or 'failed'.
            atoms_passed: Count of passed atoms.
            atoms_failed: Count of failed atoms.
            commit_sha: Git commit SHA if committed.
        """
        await self.conn.execute(
            """UPDATE sessions 
            SET status = ?, atoms_passed = ?, atoms_failed = ?, commit_sha = ?
            WHERE id = ?""",
            (status, atoms_passed, atoms_failed, commit_sha, session_id),
        )
        await self.conn.commit()
        logger.info("Session %s completed: status=%s, passed=%d, failed=%d",
                     session_id, status, atoms_passed, atoms_failed)

    async def get_all_sessions(self) -> list[dict]:
        """Retrieve all sessions ordered by creation date (newest first)."""
        cursor = await self.conn.execute(
            "SELECT * FROM sessions ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_session(self, session_id: str) -> dict | None:
        """Retrieve a single session by ID."""
        cursor = await self.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None
