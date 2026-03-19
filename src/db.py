"""
Async SQLite database layer for AutomicCoder.

Tracks TODOs, Plans, Tasks, AtomicTasks, and Sessions across runs.
Uses aiosqlite for non-blocking database operations.

DB = "what we actually did" — the crystallized history.
JSON = "what we intend to do" — the live working memory.
MD = "how to think" — the constitution.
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
    status TEXT DEFAULT 'pending' CHECK(status IN ('pending', 'in_progress', 'done', 'failed', 'escalated')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Plans table: Refinement Level 1 outputs (crystallized from plans/ JSON)
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,
    todo_id TEXT REFERENCES todos(id),
    from_todo_ref TEXT,
    from_todo_hash TEXT,
    title TEXT,
    refinement_level INTEGER DEFAULT 1,
    scope_summary TEXT,
    approach TEXT,
    estimated_atoms INTEGER DEFAULT 0,
    status TEXT DEFAULT 'active' CHECK(status IN ('active', 'completed', 'failed', 'escalated', 'archived')),
    direction_snapshot TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Tasks table: Refinement Level 2 outputs (crystallized from tasks/ JSON)
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    plan_id TEXT REFERENCES plans(id),
    refinement_level INTEGER DEFAULT 2,
    summary TEXT,
    status TEXT DEFAULT 'active' CHECK(status IN ('active', 'completed', 'failed', 'escalated', 'archived')),
    guidance_snapshot TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Atomic Tasks table: individual triplet-schema work units
CREATE TABLE IF NOT EXISTS atomic_tasks (
    id TEXT PRIMARY KEY,
    todo_id TEXT REFERENCES todos(id),
    task_id TEXT REFERENCES tasks(id),
    plan_id TEXT REFERENCES plans(id),
    session_id TEXT,
    order_idx INTEGER NOT NULL,
    kind TEXT DEFAULT 'llm' CHECK(kind IN ('llm', 'system', 'gate')),
    file_target TEXT,
    ast_node_id TEXT,
    node_type TEXT,
    task_type TEXT CHECK(task_type IN ('spec', 'refactor', 'bug_fix', NULL)),
    description TEXT,
    expected_behaviour TEXT,
    system_action TEXT,
    gate_type TEXT,
    diff TEXT,
    verdict TEXT DEFAULT 'pending' CHECK(verdict IN ('pass', 'fail', 'pending', 'skipped')),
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
    mode TEXT NOT NULL CHECK(mode IN ('manual', 'cicd', 'web')),
    provider TEXT,
    model TEXT,
    plan_id TEXT REFERENCES plans(id),
    task_id TEXT REFERENCES tasks(id),
    atomic_file_id TEXT,
    run_id TEXT,                            -- RunManifest run_id (flat-file mirror)
    atoms_passed INTEGER DEFAULT 0,
    atoms_failed INTEGER DEFAULT 0,
    atoms_skipped INTEGER DEFAULT 0,
    commit_sha TEXT,
    log_path TEXT,
    status TEXT CHECK(status IN ('success', 'partial', 'failed', 'in_progress', 'escalated', 'archived')),
    starred INTEGER DEFAULT 0,             -- 1 = starred, 0 = not (for training data selection)
    created_at TEXT NOT NULL
);

-- Escalation events table: tracks when limits are hit
CREATE TABLE IF NOT EXISTS escalations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    refinement_level INTEGER NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT,
    reason TEXT NOT NULL,
    todo_ref TEXT,
    resolved INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


class AutomicDB:
    """
    Async database manager for AutomicCoder.

    Provides CRUD operations for TODOs, Plans, Tasks, AtomicTasks,
    Sessions, and Escalation events. Uses aiosqlite for non-blocking I/O.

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

        Creates parent directories if needed. Runs additive migrations for
        any new columns added since the DB was first created (ALTER TABLE IF
        NOT EXISTS equivalent via try/except).
        """
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("Initializing database at %s", self.db_path)

        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()

        # Additive migrations — safe to run on existing databases
        await self._apply_migrations()

        logger.info("Database initialized successfully")

    async def _apply_migrations(self) -> None:
        """
        Apply additive schema migrations for columns added after initial creation.

        SQLite does not support IF NOT EXISTS for ALTER TABLE, so we attempt
        each migration and silently ignore 'duplicate column' errors.

        Migrations added:
          - sessions.starred   (for training data selection and UI star feature)
          - sessions.run_id    (RunManifest flat-file mirror key)
          - sessions.mode='web' (web mode allowed alongside manual/cicd)
        """
        migrations = [
            "ALTER TABLE sessions ADD COLUMN starred INTEGER DEFAULT 0",
            "ALTER TABLE sessions ADD COLUMN run_id TEXT",
        ]
        for sql in migrations:
            try:
                await self._conn.execute(sql)
                await self._conn.commit()
                logger.debug("DB migration applied: %s", sql[:60])
            except Exception as exc:
                # SQLite raises "duplicate column name" — that's fine
                if "duplicate column" not in str(exc).lower():
                    logger.warning("DB migration skipped (%s): %s", sql[:40], exc)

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
            status: New status ('pending', 'in_progress', 'done', 'failed', 'escalated').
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

    # ─── Plan Operations ────────────────────────────────────────────────

    async def insert_plan(
        self,
        plan_id: str,
        todo_id: str | None,
        from_todo_ref: str,
        from_todo_hash: str,
        title: str,
        scope_summary: str,
        approach: str,
        estimated_atoms: int,
        direction_snapshot: str,
    ) -> None:
        """
        Insert a crystallized plan record.

        Args:
            plan_id: Unique plan identifier.
            todo_id: Parent TODO FK.
            from_todo_ref: Original TODO text.
            from_todo_hash: Hash of the TODO text.
            title: Plan title.
            scope_summary: Scope summary.
            approach: Approach description.
            estimated_atoms: Estimated atom count.
            direction_snapshot: Hash of Direction.md at creation.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT OR REPLACE INTO plans
            (id, todo_id, from_todo_ref, from_todo_hash, title,
             scope_summary, approach, estimated_atoms, direction_snapshot,
             status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
            (plan_id, todo_id, from_todo_ref, from_todo_hash, title,
             scope_summary, approach, estimated_atoms, direction_snapshot,
             now, now),
        )
        await self.conn.commit()
        logger.debug("Inserted plan: %s — %s", plan_id, title)

    async def update_plan_status(self, plan_id: str, status: str) -> None:
        """Update the status of a plan."""
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "UPDATE plans SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, plan_id),
        )
        await self.conn.commit()
        logger.debug("Updated plan %s status to %s", plan_id, status)

    async def get_all_plans(self) -> list[dict]:
        """Retrieve all plans ordered by creation date."""
        cursor = await self.conn.execute(
            "SELECT * FROM plans ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    # ─── Task Operations ────────────────────────────────────────────────

    async def insert_task(
        self,
        task_id: str,
        plan_id: str,
        summary: str,
        guidance_snapshot: str,
    ) -> None:
        """
        Insert a crystallized task record.

        Args:
            task_id: Unique task identifier.
            plan_id: Parent plan FK.
            summary: Task summary.
            guidance_snapshot: Hash of DevelopmentGuidance.md.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT OR REPLACE INTO tasks
            (id, plan_id, summary, guidance_snapshot, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'active', ?, ?)""",
            (task_id, plan_id, summary, guidance_snapshot, now, now),
        )
        await self.conn.commit()
        logger.debug("Inserted task: %s — %s", task_id, summary)

    async def update_task_status(self, task_id: str, status: str) -> None:
        """Update the status of a task."""
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (status, now, task_id),
        )
        await self.conn.commit()
        logger.debug("Updated task %s status to %s", task_id, status)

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
        kind: str = "llm",
        plan_id: str | None = None,
        parent_task_id: str | None = None,
        system_action: str | None = None,
        gate_type: str | None = None,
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
            kind: Atom kind ('llm', 'system', 'gate').
            plan_id: Parent plan FK.
            parent_task_id: Parent task FK.
            system_action: System action name (for kind='system').
            gate_type: Gate type (for kind='gate').
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT OR REPLACE INTO atomic_tasks
            (id, todo_id, task_id, plan_id, session_id, order_idx, kind,
             file_target, ast_node_id, node_type, task_type,
             description, expected_behaviour, system_action, gate_type,
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (task_id, todo_id, parent_task_id, plan_id, session_id, order_idx, kind,
             file_target, ast_node_id, node_type, task_type,
             description, expected_behaviour, system_action, gate_type,
             now, now),
        )
        await self.conn.commit()
        logger.debug("Inserted atomic task: %s (order=%d, kind=%s)", task_id, order_idx, kind)

    async def update_atom_verdict(
        self, task_id: str, verdict: str, reason: str | None = None
    ) -> None:
        """
        Update the verdict for an atomic task.

        Args:
            task_id: The task to update.
            verdict: 'pass', 'fail', 'pending', or 'skipped'.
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
        plan_id: str | None = None,
        task_id: str | None = None,
        atomic_file_id: str | None = None,
    ) -> None:
        """
        Insert a new coding session.

        Args:
            session_id: Unique session identifier.
            mode: 'manual' or 'cicd'.
            provider: LLM provider name.
            model: Model name used.
            log_path: Path to session log file.
            plan_id: Associated plan ID.
            task_id: Associated task ID.
            atomic_file_id: Associated atomic file ID.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT INTO sessions
            (id, mode, provider, model, log_path, plan_id, task_id,
             atomic_file_id, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_progress', ?)""",
            (session_id, mode, provider, model, log_path,
             plan_id, task_id, atomic_file_id, now),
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
        atoms_skipped: int = 0,
        commit_sha: str | None = None,
    ) -> None:
        """
        Update session with final results.

        Args:
            session_id: The session to update.
            status: 'success', 'partial', 'failed', or 'escalated'.
            atoms_passed: Count of passed atoms.
            atoms_failed: Count of failed atoms.
            atoms_skipped: Count of skipped atoms.
            commit_sha: Git commit SHA if committed.
        """
        await self.conn.execute(
            """UPDATE sessions
            SET status = ?, atoms_passed = ?, atoms_failed = ?,
                atoms_skipped = ?, commit_sha = ?
            WHERE id = ?""",
            (status, atoms_passed, atoms_failed, atoms_skipped, commit_sha, session_id),
        )
        await self.conn.commit()
        logger.info("Session %s completed: status=%s, passed=%d, failed=%d, skipped=%d",
                     session_id, status, atoms_passed, atoms_failed, atoms_skipped)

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

    # ─── Escalation Operations ──────────────────────────────────────────

    async def insert_escalation(
        self,
        refinement_level: int,
        source_type: str,
        source_id: str,
        reason: str,
        todo_ref: str = "",
    ) -> None:
        """
        Record an escalation event.

        Args:
            refinement_level: Which tier triggered (1=plan, 2=task, 3=atom).
            source_type: Type of source ('plan', 'task', 'atomic', 'fix').
            source_id: ID of the source artifact.
            reason: Why escalation happened.
            todo_ref: Original TODO text.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self.conn.execute(
            """INSERT INTO escalations
            (refinement_level, source_type, source_id, reason, todo_ref, created_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (refinement_level, source_type, source_id, reason, todo_ref, now),
        )
        await self.conn.commit()
        logger.info("Recorded escalation: level=%d, source=%s/%s",
                     refinement_level, source_type, source_id)

    async def get_unresolved_escalations(self) -> list[dict]:
        """Retrieve all unresolved escalation events."""
        cursor = await self.conn.execute(
            "SELECT * FROM escalations WHERE resolved = 0 ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def resolve_escalation(self, escalation_id: int) -> None:
        """Mark an escalation event as resolved."""
        await self.conn.execute(
            "UPDATE escalations SET resolved = 1 WHERE id = ?",
            (escalation_id,),
        )
        await self.conn.commit()
        logger.debug("Resolved escalation %d", escalation_id)
