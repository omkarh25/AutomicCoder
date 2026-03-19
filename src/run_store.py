"""
RunStore — Cline-style flat-file storage for AutomicCoder runs.

Each run gets its own directory under runs/{run_id}/ with four artifacts:
  run_manifest.json  — authoritative zone/atom state (mirrors SQLite for queries)
  atom_log.json      — append-only event stream (atom_start, thinking, gate, etc.)
  llm_history.json   — raw LLM turn-by-turn messages for resume without re-calling LLM
  focus_chain.md     — human-editable checklist (like Cline's focus_chain task file)

Storage contract:
  - JSON files are the ground truth for replay and recreate
  - SQLite holds a lightweight mirror for fast list/search/filter queries
  - atom_log.json is append-only (never overwrite past entries)
  - run_manifest.json is always rewritten on save (small enough to be safe)

Directory layout:
  runs/
    run_8f3a91c/
      run_manifest.json
      atom_log.json
      llm_history.json
      focus_chain.md
  archive/
    runs/
      run_8f3a91c_20260319_091700/   ← timestamped on archive
        ...
"""

import json
import logging
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.schemas import (
    RunManifest,
    AtomLogEntry,
    AtomRunRecord,
    LLMTurn,
    Zone,
    RunStatus,
    ZoneHistory,
    InterruptRecord,
)

logger = logging.getLogger(__name__)


class RunStore:
    """
    CRUD interface for the runs/ flat-file directory.

    Manages creation, reading, updating, and archiving of run artifacts.
    The SQLite session mirror is NOT managed here — callers are responsible
    for keeping SQLite in sync when they save/update manifests.

    Usage:
        store = RunStore(runs_dir="runs", archive_dir="archive")
        manifest = store.create_run(session_id="ses_abc", todo_text="Add auth")
        store.append_log(manifest.run_id, AtomLogEntry(event_type="thinking", text="..."))
        store.save_manifest(manifest)
    """

    def __init__(
        self,
        runs_dir: str = "runs",
        archive_dir: str = "archive",
    ) -> None:
        """
        Initialize the RunStore with directory paths.

        Args:
            runs_dir: Base directory for all run subdirectories.
            archive_dir: Base directory for archived runs.
        """
        self.runs_dir = Path(runs_dir)
        self.archive_dir = Path(archive_dir) / "runs"

        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

        logger.info(
            "RunStore initialized: runs=%s, archive=%s",
            self.runs_dir,
            self.archive_dir,
        )

    # ─── Run Directory Helpers ──────────────────────────────────────

    def _run_dir(self, run_id: str) -> Path:
        """Return the directory path for a given run_id."""
        return self.runs_dir / run_id

    def _manifest_path(self, run_id: str) -> Path:
        """Return the run_manifest.json path for a given run_id."""
        return self._run_dir(run_id) / "run_manifest.json"

    def _log_path(self, run_id: str) -> Path:
        """Return the atom_log.json path for a given run_id."""
        return self._run_dir(run_id) / "atom_log.json"

    def _llm_history_path(self, run_id: str) -> Path:
        """Return the llm_history.json path for a given run_id."""
        return self._run_dir(run_id) / "llm_history.json"

    def _focus_chain_path(self, run_id: str) -> Path:
        """Return the focus_chain.md path for a given run_id."""
        return self._run_dir(run_id) / "focus_chain.md"

    # ─── Create ─────────────────────────────────────────────────────

    def create_run(
        self,
        session_id: str,
        todo_text: str = "",
        project_id: Optional[str] = None,
        model: str = "",
        provider: str = "",
        workspace_snapshot: Optional[str] = None,
    ) -> RunManifest:
        """
        Create a new run directory and initialize all four artifacts.

        Creates:
          - runs/{run_id}/run_manifest.json  (RunManifest, starting in blue zone)
          - runs/{run_id}/atom_log.json       (empty list [])
          - runs/{run_id}/llm_history.json    (empty list [])
          - runs/{run_id}/focus_chain.md      (starter markdown checklist)

        Args:
            session_id: The SQLite session ID this run mirrors.
            todo_text: The original TODO/task text that triggered this run.
            project_id: Optional project ID from the project registry.
            model: LLM model name.
            provider: LLM provider name.
            workspace_snapshot: Git HEAD at run start (for recreate).

        Returns:
            The newly created RunManifest.
        """
        manifest = RunManifest(
            session_id=session_id,
            todo_text=todo_text,
            project_id=project_id,
            model=model,
            provider=provider,
            workspace_snapshot=workspace_snapshot,
            current_zone=Zone.blue,
            status=RunStatus.running,
            zone_history=[
                ZoneHistory(
                    zone=Zone.blue,
                    entered_at=time.time() * 1000,
                )
            ],
        )

        run_dir = self._run_dir(manifest.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)

        # Write manifest
        self.save_manifest(manifest)

        # Initialize empty log files
        self._log_path(manifest.run_id).write_text("[]", encoding="utf-8")
        self._llm_history_path(manifest.run_id).write_text("[]", encoding="utf-8")

        # Write focus_chain.md starter
        focus_chain_content = (
            f"# Focus Chain — {manifest.run_id}\n\n"
            f"**Task:** {todo_text or 'No task text'}\n\n"
            f"**Started:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
            "## Progress\n\n"
            "- [ ] 🔵 Blue Zone — Scope plan\n"
            "- [ ] 🟢 Green Zone — Expand to atoms\n"
            "- [ ] 🔴 Red Zone — Execute atoms\n\n"
            "## Notes\n\n"
            "_Add notes here during the run..._\n"
        )
        self._focus_chain_path(manifest.run_id).write_text(focus_chain_content, encoding="utf-8")

        logger.info(
            "RunStore: created run %s (session=%s, project=%s)",
            manifest.run_id,
            session_id,
            project_id,
        )
        return manifest

    # ─── Read ────────────────────────────────────────────────────────

    def load_manifest(self, run_id: str) -> Optional[RunManifest]:
        """
        Load a run's manifest from disk.

        Args:
            run_id: The run ID to load.

        Returns:
            RunManifest if found, None if not found.
        """
        path = self._manifest_path(run_id)
        if not path.exists():
            logger.warning("RunStore: manifest not found for run %s", run_id)
            return None

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            manifest = RunManifest.model_validate(data)
            logger.debug("RunStore: loaded manifest for run %s", run_id)
            return manifest
        except Exception as exc:
            logger.error("RunStore: failed to load manifest for %s: %s", run_id, exc)
            return None

    def load_log(self, run_id: str) -> list[AtomLogEntry]:
        """
        Load all atom log entries for a run.

        Returns the full event history from atom_log.json.
        Used for replay (past run view) and SSE backfill on new connections.

        Args:
            run_id: The run to load.

        Returns:
            List of AtomLogEntry in chronological order.
        """
        path = self._log_path(run_id)
        if not path.exists():
            return []

        try:
            entries_raw = json.loads(path.read_text(encoding="utf-8"))
            return [AtomLogEntry.model_validate(e) for e in entries_raw]
        except Exception as exc:
            logger.error("RunStore: failed to load atom_log for %s: %s", run_id, exc)
            return []

    def load_llm_history(self, run_id: str) -> list[LLMTurn]:
        """
        Load LLM conversation history for a run.

        Args:
            run_id: The run to load.

        Returns:
            List of LLMTurn in chronological order.
        """
        path = self._llm_history_path(run_id)
        if not path.exists():
            return []

        try:
            turns_raw = json.loads(path.read_text(encoding="utf-8"))
            return [LLMTurn.model_validate(t) for t in turns_raw]
        except Exception as exc:
            logger.error("RunStore: failed to load llm_history for %s: %s", run_id, exc)
            return []

    def load_focus_chain(self, run_id: str) -> str:
        """
        Load the focus_chain.md content for a run.

        Args:
            run_id: The run to load.

        Returns:
            Markdown string, or empty string if not found.
        """
        path = self._focus_chain_path(run_id)
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    def list_runs(
        self,
        starred_first: bool = True,
        limit: int = 50,
        search: Optional[str] = None,
    ) -> list[RunManifest]:
        """
        List all runs, sorted by created_at descending (newest first).

        Args:
            starred_first: If True, starred runs float to the top.
            limit: Maximum number of runs to return.
            search: Optional text filter applied to todo_text.

        Returns:
            List of RunManifest objects sorted by recency, starred first.
        """
        manifests: list[RunManifest] = []

        for run_dir in sorted(
            self.runs_dir.iterdir(),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ):
            if not run_dir.is_dir():
                continue
            manifest = self.load_manifest(run_dir.name)
            if manifest is None:
                continue
            if manifest.status == RunStatus.archived:
                continue

            # Apply search filter
            if search and search.lower() not in manifest.todo_text.lower():
                continue

            manifests.append(manifest)
            if len(manifests) >= limit * 3:  # overfetch for sorting
                break

        if starred_first:
            manifests.sort(key=lambda m: (not m.starred, -m.created_at))
        else:
            manifests.sort(key=lambda m: -m.created_at)

        logger.debug("RunStore: listed %d runs (limit=%d)", len(manifests[:limit]), limit)
        return manifests[:limit]

    # ─── Write ───────────────────────────────────────────────────────

    def save_manifest(self, manifest: RunManifest) -> Path:
        """
        Save (overwrite) a run's manifest to disk.

        Updates the updated_at timestamp automatically.

        Args:
            manifest: The RunManifest to save.

        Returns:
            Path to the written file.
        """
        manifest.updated_at = time.time() * 1000

        run_dir = self._run_dir(manifest.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)

        path = self._manifest_path(manifest.run_id)
        data = manifest.model_dump(mode="json")
        path.write_text(
            json.dumps(data, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        logger.debug("RunStore: saved manifest for run %s", manifest.run_id)
        return path

    def append_log(self, run_id: str, entry: AtomLogEntry) -> None:
        """
        Append a single event to atom_log.json.

        atom_log.json is append-only — we never overwrite past entries.
        This is critical for the replay feature: the log is the history.

        Args:
            run_id: The run to append to.
            entry: The AtomLogEntry to append.
        """
        path = self._log_path(run_id)

        # Load existing entries
        if path.exists():
            try:
                entries = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                entries = []
        else:
            entries = []

        # Append new entry
        entries.append(entry.model_dump(mode="json"))

        path.write_text(
            json.dumps(entries, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        logger.debug(
            "RunStore: appended %s event to run %s log",
            entry.event_type,
            run_id,
        )

    def append_llm_turn(self, run_id: str, turn: LLMTurn) -> None:
        """
        Append a single LLM turn to llm_history.json.

        Args:
            run_id: The run to append to.
            turn: The LLMTurn to append.
        """
        path = self._llm_history_path(run_id)

        if path.exists():
            try:
                turns = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                turns = []
        else:
            turns = []

        turns.append(turn.model_dump(mode="json"))
        path.write_text(
            json.dumps(turns, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        logger.debug("RunStore: appended LLM turn (%s) to run %s", turn.role, run_id)

    def save_focus_chain(self, run_id: str, content: str) -> None:
        """
        Save updated focus_chain.md content.

        Args:
            run_id: The run to update.
            content: New markdown content.
        """
        path = self._focus_chain_path(run_id)
        path.write_text(content, encoding="utf-8")
        logger.debug("RunStore: saved focus_chain for run %s", run_id)

    # ─── Atom Record Updates ─────────────────────────────────────────

    def update_atom_record(
        self,
        run_id: str,
        atom_id: str,
        **kwargs,
    ) -> bool:
        """
        Update fields on a specific AtomRunRecord within the manifest.

        Loads manifest, finds the atom by ID, applies kwargs as field updates,
        then saves the manifest back.

        Args:
            run_id: The run containing the atom.
            atom_id: The atom to update.
            **kwargs: Field updates to apply (e.g., status="running", checkpoint_hash="abc123").

        Returns:
            True if atom was found and updated, False otherwise.
        """
        manifest = self.load_manifest(run_id)
        if not manifest:
            return False

        for atom in manifest.atoms:
            if atom.id == atom_id:
                for field, value in kwargs.items():
                    if hasattr(atom, field):
                        setattr(atom, field, value)
                    else:
                        logger.warning(
                            "RunStore: AtomRunRecord has no field '%s'", field
                        )
                self.save_manifest(manifest)
                logger.debug(
                    "RunStore: updated atom %s in run %s: %s",
                    atom_id,
                    run_id,
                    kwargs,
                )
                return True

        logger.warning("RunStore: atom %s not found in run %s", atom_id, run_id)
        return False

    # ─── Zone Transitions ────────────────────────────────────────────

    def transition_zone(
        self,
        run_id: str,
        new_zone: Zone,
        exit_reason: str,
    ) -> Optional[RunManifest]:
        """
        Record a zone transition in the manifest.

        Closes the current zone's ZoneHistory entry and opens a new one.

        Args:
            run_id: The run to transition.
            new_zone: The zone being entered.
            exit_reason: Why the current zone was exited.

        Returns:
            Updated RunManifest, or None if run not found.
        """
        manifest = self.load_manifest(run_id)
        if not manifest:
            return None

        now = time.time() * 1000

        # Close the current open zone history entry
        for zone_hist in reversed(manifest.zone_history):
            if zone_hist.exited_at is None:
                zone_hist.exited_at = now
                zone_hist.exit_reason = exit_reason
                break

        # Open new zone history entry
        manifest.zone_history.append(
            ZoneHistory(zone=new_zone, entered_at=now)
        )
        manifest.current_zone = new_zone

        self.save_manifest(manifest)
        logger.info(
            "RunStore: run %s transitioned %s → %s (reason: %s)",
            run_id,
            exit_reason,
            new_zone.value,
            exit_reason,
        )
        return manifest

    # ─── Star / Delete / Archive ─────────────────────────────────────

    def star_run(self, run_id: str, starred: bool = True) -> bool:
        """
        Toggle the starred flag on a run.

        Starred runs float to the top of the history list.
        The starred flag is persisted in both run_manifest.json and SQLite.

        Args:
            run_id: The run to star/unstar.
            starred: True to star, False to unstar.

        Returns:
            True if successful, False if run not found.
        """
        manifest = self.load_manifest(run_id)
        if not manifest:
            return False

        manifest.starred = starred
        self.save_manifest(manifest)
        logger.info(
            "RunStore: run %s %s",
            run_id,
            "starred ⭐" if starred else "unstarred",
        )
        return True

    def delete_run(self, run_id: str) -> bool:
        """
        Soft-delete a run by archiving its directory.

        Moves runs/{run_id}/ → archive/runs/{run_id}_{timestamp}/
        Also marks status as archived in the manifest before moving.

        Args:
            run_id: The run to delete.

        Returns:
            True if archived successfully, False if run not found.
        """
        run_dir = self._run_dir(run_id)
        if not run_dir.exists():
            logger.warning("RunStore: run directory not found for %s", run_id)
            return False

        # Update manifest status before archiving
        manifest = self.load_manifest(run_id)
        if manifest:
            manifest.status = RunStatus.archived
            self.save_manifest(manifest)

        # Move to archive with timestamp
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        archive_dest = self.archive_dir / f"{run_id}_{timestamp}"
        shutil.move(str(run_dir), str(archive_dest))

        logger.info(
            "RunStore: archived run %s → %s",
            run_id,
            archive_dest,
        )
        return True

    # ─── Recreate ────────────────────────────────────────────────────

    def clone_run(
        self,
        source_run_id: str,
        new_session_id: str,
        from_atom_id: Optional[str] = None,
    ) -> Optional[RunManifest]:
        """
        Clone a past run's configuration into a new run.

        If from_atom_id is provided, only atoms up to (not including) that atom
        are pre-populated as 'skipped' in the new manifest — the run resumes
        from that atom forward.

        This is the AutomicCoder equivalent of Cline's "Recreate Run" which
        checks out the git hash and replays api_conversation_history up to a
        given conversationHistoryIndex.

        Args:
            source_run_id: The run to clone.
            new_session_id: SQLite session ID for the new run.
            from_atom_id: If set, resume from this atom (skip earlier atoms).

        Returns:
            New RunManifest, or None if source not found.
        """
        source = self.load_manifest(source_run_id)
        if not source:
            logger.error("RunStore: source run %s not found for clone", source_run_id)
            return None

        # Create fresh run with same context
        new_manifest = self.create_run(
            session_id=new_session_id,
            todo_text=source.todo_text,
            project_id=source.project_id,
            model=source.model,
            provider=source.provider,
            workspace_snapshot=source.workspace_snapshot,
        )

        # Copy atom sequence (reset statuses)
        new_atoms: list[AtomRunRecord] = []
        resume_found = from_atom_id is None

        for atom in source.atoms:
            new_atom = AtomRunRecord(
                id=atom.id,
                order=atom.order,
                kind=atom.kind,
                name=atom.name,
                status="skipped" if not resume_found else "pending",
            )
            if atom.id == from_atom_id:
                resume_found = True
                new_atom.status = "pending"
            new_atoms.append(new_atom)

        new_manifest.atoms = new_atoms
        new_manifest.total_atoms = len(new_atoms)
        new_manifest.paused_at_atom = from_atom_id
        new_manifest.atomic_file_id = source.atomic_file_id
        new_manifest.plan_id = source.plan_id
        new_manifest.task_id = source.task_id

        self.save_manifest(new_manifest)

        # Copy focus_chain.md from source (user notes preserved)
        source_focus = self.load_focus_chain(source_run_id)
        if source_focus:
            header = (
                f"# Focus Chain — {new_manifest.run_id} "
                f"(recreated from {source_run_id})\n\n"
            )
            self.save_focus_chain(new_manifest.run_id, header + source_focus)

        logger.info(
            "RunStore: cloned run %s → %s (from_atom=%s)",
            source_run_id,
            new_manifest.run_id,
            from_atom_id,
        )
        return new_manifest
