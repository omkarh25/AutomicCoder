"""
JSON Store — CRUD for the 3-tier refinement ladder files.

Manages plan/task/atomic JSON files on disk. Each file is self-contained
with explicit ID links (from_todo_ref, from_plan_id, from_task_id) so
they can be moved between executors or machines.

Directory layout:
  plans/plan_{name}.json       — Refinement Level 1 (scoped plans)
  tasks/task_{name}.json       — Refinement Level 2 (concrete tasks)
  atoms/atomic_{name}.json     — Refinement Level 3 (execution-ready atoms)
  archive/{plans,tasks,atoms}/ — Completed/archived files

Invariant:
  MD  = "how to think" (Direction, Guidance, Template)
  JSON = "what we intend to do this cycle" (plans, tasks, atoms)
  DB  = "what we actually did" (crystallized history)
"""

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar, Type

from pydantic import BaseModel

from src.schemas import PlanFile, TaskFile, AtomicFile, PlanStatus

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class JSONStore:
    """
    File-based store for plan, task, and atomic JSON files.

    Provides CRUD operations, listing, filtering, and archival.
    Each JSON file is a self-contained Pydantic model serialized to disk.

    Usage:
        store = JSONStore(plans_dir="plans", tasks_dir="tasks",
                          atoms_dir="atoms", archive_dir="archive")
        plan = PlanFile(from_todo_ref="Create calc.py", title="Calculator")
        store.save_plan(plan)
        loaded = store.load_plan(plan.id)
        all_plans = store.list_plans()
    """

    def __init__(
        self,
        plans_dir: str = "plans",
        tasks_dir: str = "tasks",
        atoms_dir: str = "atoms",
        archive_dir: str = "archive",
    ) -> None:
        """
        Initialize the JSON store with directory paths.

        Args:
            plans_dir: Directory for plan JSON files.
            tasks_dir: Directory for task JSON files.
            atoms_dir: Directory for atomic JSON files.
            archive_dir: Directory for archived JSON files.
        """
        self.plans_dir = Path(plans_dir)
        self.tasks_dir = Path(tasks_dir)
        self.atoms_dir = Path(atoms_dir)
        self.archive_dir = Path(archive_dir)

        # Ensure all directories exist
        for d in [self.plans_dir, self.tasks_dir, self.atoms_dir,
                  self.archive_dir / "plans",
                  self.archive_dir / "tasks",
                  self.archive_dir / "atoms"]:
            d.mkdir(parents=True, exist_ok=True)

        logger.info(
            "JSONStore initialized: plans=%s, tasks=%s, atoms=%s, archive=%s",
            plans_dir, tasks_dir, atoms_dir, archive_dir,
        )

    # ─── Generic Helpers ────────────────────────────────────────────

    def _save(self, directory: Path, file_id: str, model: BaseModel) -> Path:
        """
        Save a Pydantic model as a JSON file.

        Args:
            directory: Target directory.
            file_id: File ID (used as filename stem).
            model: Pydantic model to serialize.

        Returns:
            Path to the written file.
        """
        file_path = directory / f"{file_id}.json"
        data = model.model_dump(mode="json")
        file_path.write_text(
            json.dumps(data, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        logger.debug("Saved %s to %s", file_id, file_path)
        return file_path

    def _load(self, directory: Path, file_id: str, model_class: Type[T]) -> T | None:
        """
        Load a Pydantic model from a JSON file.

        Args:
            directory: Source directory.
            file_id: File ID (filename stem).
            model_class: Pydantic model class to deserialize into.

        Returns:
            Deserialized model, or None if file not found.
        """
        file_path = directory / f"{file_id}.json"
        if not file_path.exists():
            logger.warning("File not found: %s", file_path)
            return None

        data = json.loads(file_path.read_text(encoding="utf-8"))
        model = model_class.model_validate(data)
        logger.debug("Loaded %s from %s", file_id, file_path)
        return model

    def _list_all(self, directory: Path, model_class: Type[T]) -> list[T]:
        """
        List all JSON files in a directory and deserialize them.

        Args:
            directory: Source directory.
            model_class: Pydantic model class.

        Returns:
            List of deserialized models.
        """
        results = []
        for file_path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
                model = model_class.model_validate(data)
                results.append(model)
            except Exception as e:
                logger.error("Failed to load %s: %s", file_path, e)
        return results

    def _delete(self, directory: Path, file_id: str) -> bool:
        """
        Delete a JSON file.

        Args:
            directory: Source directory.
            file_id: File ID to delete.

        Returns:
            True if deleted, False if not found.
        """
        file_path = directory / f"{file_id}.json"
        if file_path.exists():
            file_path.unlink()
            logger.info("Deleted %s", file_path)
            return True
        return False

    def _archive(self, source_dir: Path, archive_subdir: str, file_id: str) -> Path | None:
        """
        Move a JSON file to the archive directory.

        Args:
            source_dir: Current directory of the file.
            archive_subdir: Subdirectory in archive (plans/tasks/atoms).
            file_id: File ID to archive.

        Returns:
            New path in archive, or None if source not found.
        """
        source = source_dir / f"{file_id}.json"
        if not source.exists():
            logger.warning("Cannot archive — file not found: %s", source)
            return None

        dest_dir = self.archive_dir / archive_subdir
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Add timestamp to prevent collisions
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        dest = dest_dir / f"{file_id}_{timestamp}.json"

        shutil.move(str(source), str(dest))
        logger.info("Archived %s → %s", source, dest)
        return dest

    # ─── Plan Operations ────────────────────────────────────────────

    def save_plan(self, plan: PlanFile) -> Path:
        """
        Save a plan JSON file to the plans directory.

        Sets created_at/updated_at timestamps automatically.

        Args:
            plan: The PlanFile to save.

        Returns:
            Path to the written file.
        """
        now = datetime.now(timezone.utc).isoformat()
        if not plan.created_at:
            plan.created_at = now
        plan.updated_at = now
        return self._save(self.plans_dir, plan.id, plan)

    def load_plan(self, plan_id: str) -> PlanFile | None:
        """Load a plan by ID."""
        return self._load(self.plans_dir, plan_id, PlanFile)

    def list_plans(self, status: PlanStatus | None = None) -> list[PlanFile]:
        """
        List all plans, optionally filtered by status.

        Args:
            status: If provided, only return plans with this status.

        Returns:
            List of PlanFile objects.
        """
        plans = self._list_all(self.plans_dir, PlanFile)
        if status:
            plans = [p for p in plans if p.status == status]
        return plans

    def count_plans_for_todo(self, todo_hash: str) -> int:
        """
        Count how many plans exist for a given TODO item.

        Used by the escalation ladder to check limits.

        Args:
            todo_hash: SHA256 hash of the TODO text.

        Returns:
            Number of existing plans for this TODO.
        """
        plans = self.list_plans()
        return sum(1 for p in plans if p.from_todo_hash == todo_hash)

    def archive_plan(self, plan_id: str) -> Path | None:
        """Move a plan to archive/plans/."""
        return self._archive(self.plans_dir, "plans", plan_id)

    def delete_plan(self, plan_id: str) -> bool:
        """Delete a plan file."""
        return self._delete(self.plans_dir, plan_id)

    # ─── Task Operations ────────────────────────────────────────────

    def save_task(self, task: TaskFile) -> Path:
        """
        Save a task JSON file to the tasks directory.

        Args:
            task: The TaskFile to save.

        Returns:
            Path to the written file.
        """
        now = datetime.now(timezone.utc).isoformat()
        if not task.created_at:
            task.created_at = now
        task.updated_at = now
        return self._save(self.tasks_dir, task.id, task)

    def load_task(self, task_id: str) -> TaskFile | None:
        """Load a task by ID."""
        return self._load(self.tasks_dir, task_id, TaskFile)

    def list_tasks(self, status: PlanStatus | None = None) -> list[TaskFile]:
        """List all tasks, optionally filtered by status."""
        tasks = self._list_all(self.tasks_dir, TaskFile)
        if status:
            tasks = [t for t in tasks if t.status == status]
        return tasks

    def count_tasks_for_plan(self, plan_id: str) -> int:
        """
        Count how many tasks exist for a given plan.

        Used by the escalation ladder to check limits.

        Args:
            plan_id: Parent plan ID.

        Returns:
            Number of existing tasks for this plan.
        """
        tasks = self.list_tasks()
        return sum(1 for t in tasks if t.from_plan_id == plan_id)

    def archive_task(self, task_id: str) -> Path | None:
        """Move a task to archive/tasks/."""
        return self._archive(self.tasks_dir, "tasks", task_id)

    def delete_task(self, task_id: str) -> bool:
        """Delete a task file."""
        return self._delete(self.tasks_dir, task_id)

    # ─── Atomic Operations ──────────────────────────────────────────

    def save_atomic(self, atomic: AtomicFile) -> Path:
        """
        Save an atomic JSON file to the atoms directory.

        Args:
            atomic: The AtomicFile to save.

        Returns:
            Path to the written file.
        """
        now = datetime.now(timezone.utc).isoformat()
        if not atomic.created_at:
            atomic.created_at = now
        atomic.updated_at = now
        return self._save(self.atoms_dir, atomic.id, atomic)

    def load_atomic(self, atomic_id: str) -> AtomicFile | None:
        """Load an atomic file by ID."""
        return self._load(self.atoms_dir, atomic_id, AtomicFile)

    def list_atomics(self, status: PlanStatus | None = None) -> list[AtomicFile]:
        """List all atomic files, optionally filtered by status."""
        atomics = self._list_all(self.atoms_dir, AtomicFile)
        if status:
            atomics = [a for a in atomics if a.status == status]
        return atomics

    def count_atoms_in_task(self, task_id: str) -> int:
        """
        Count total LLM atoms across all atomic files for a given task.

        Args:
            task_id: Parent task ID.

        Returns:
            Total number of LLM atoms.
        """
        atomics = self.list_atomics()
        count = 0
        for af in atomics:
            if af.from_task_id == task_id:
                count += sum(1 for a in af.atoms if a.kind.value == "llm")
        return count

    def archive_atomic(self, atomic_id: str) -> Path | None:
        """Move an atomic file to archive/atoms/."""
        return self._archive(self.atoms_dir, "atoms", atomic_id)

    def delete_atomic(self, atomic_id: str) -> bool:
        """Delete an atomic file."""
        return self._delete(self.atoms_dir, atomic_id)

    # ─── Update Helpers ─────────────────────────────────────────────

    def update_plan_status(self, plan_id: str, status: PlanStatus) -> bool:
        """
        Update the status of a plan and re-save.

        Args:
            plan_id: Plan to update.
            status: New status.

        Returns:
            True if updated, False if plan not found.
        """
        plan = self.load_plan(plan_id)
        if not plan:
            return False
        plan.status = status
        self.save_plan(plan)
        logger.info("Updated plan %s status to %s", plan_id, status.value)
        return True

    def update_task_status(self, task_id: str, status: PlanStatus) -> bool:
        """Update the status of a task and re-save."""
        task = self.load_task(task_id)
        if not task:
            return False
        task.status = status
        self.save_task(task)
        logger.info("Updated task %s status to %s", task_id, status.value)
        return True

    def update_atomic_status(self, atomic_id: str, status: PlanStatus) -> bool:
        """Update the status of an atomic file and re-save."""
        atomic = self.load_atomic(atomic_id)
        if not atomic:
            return False
        atomic.status = status
        self.save_atomic(atomic)
        logger.info("Updated atomic %s status to %s", atomic_id, status.value)
        return True

    def update_atom_verdict(
        self, atomic_id: str, atom_id: str, verdict: str, reason: str | None = None
    ) -> bool:
        """
        Update the verdict of a specific atom within an atomic file.

        Args:
            atomic_id: Parent atomic file ID.
            atom_id: The atom to update.
            verdict: New verdict (pass/fail/pending/skipped).
            reason: Optional reason for the verdict.

        Returns:
            True if updated, False if not found.
        """
        atomic = self.load_atomic(atomic_id)
        if not atomic:
            return False

        for atom in atomic.atoms:
            if atom.id == atom_id:
                atom.verdict = verdict
                atom.verdict_reason = reason
                self.save_atomic(atomic)
                logger.debug(
                    "Updated atom %s verdict to %s in %s", atom_id, verdict, atomic_id
                )
                return True

        logger.warning("Atom %s not found in %s", atom_id, atomic_id)
        return False
