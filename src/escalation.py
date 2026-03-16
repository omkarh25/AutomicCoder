"""
Escalation Ladder — Limit enforcement and TODO.md writeback.

The escalation ladder prevents runaway task explosion by enforcing
configurable limits at each refinement level:

  Level 1 (Plans):  max_plans_per_todo  — default 3
  Level 2 (Tasks):  max_tasks_per_plan  — default 3
  Level 3 (Atoms):  max_atoms_per_task  — default 20
  Fix cycles:       max_fix_depth       — default 2

When a limit is exceeded:
  1. The candidate artifact is marked as status: "escalated" (not saved as active)
  2. An escalation entry is written to TODO.md
  3. If DirectorAgent is enabled, a [DIRECTOR] meta-TODO is created
  4. The escalation event is logged to DB
  5. The current refinement branch STOPS — does not go deeper

Delegation flow:
  LLM planner tries within caps
    → If it can't keep work bounded → escalate "up" by writing to TODO.md
    → No silent runaway task explosion
"""

import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path

from src.config import AutomicConfig, RefinementLimitsConfig
from src.json_store import JSONStore
from src.schemas import (
    AtomicTask,
    AtomKind,
    GateAction,
    SystemAction,
    PlanStatus,
)

logger = logging.getLogger(__name__)


class EscalationLadder:
    """
    Enforces refinement limits and manages escalation flow.

    Checks counts at each refinement level before allowing deeper
    decomposition. When limits are exceeded, produces escalation
    atoms that write back to TODO.md.

    Usage:
        ladder = EscalationLadder(config, store)
        can_proceed, reason = ladder.check_plan_limit(todo_hash)
        if not can_proceed:
            escalation_atoms = ladder.create_escalation_atoms(reason, todo_ref)
    """

    def __init__(self, config: AutomicConfig, store: JSONStore) -> None:
        """
        Initialize the escalation ladder.

        Args:
            config: AutomicConfig with refinement_limits.
            store: JSONStore for counting existing artifacts.
        """
        self.config = config
        self.limits = config.refinement_limits
        self.store = store
        self.director_enabled = config.director.enabled

        logger.info(
            "EscalationLadder initialized: max_plans=%d, max_tasks=%d, "
            "max_atoms=%d, max_fix_depth=%d, director=%s",
            self.limits.max_plans_per_todo,
            self.limits.max_tasks_per_plan,
            self.limits.max_atoms_per_task,
            self.limits.max_fix_depth,
            self.director_enabled,
        )

    # ─── Limit Checks ──────────────────────────────────────────────

    def check_plan_limit(self, todo_hash: str) -> tuple[bool, str]:
        """
        Check if we can create another plan for this TODO.

        Args:
            todo_hash: SHA256 hash of the TODO text.

        Returns:
            Tuple of (can_proceed: bool, reason: str).
        """
        current = self.store.count_plans_for_todo(todo_hash)
        limit = self.limits.max_plans_per_todo

        if current >= limit:
            reason = (
                f"Plan limit exceeded: {current} plans already exist "
                f"for this TODO (max={limit}). "
                f"TODO is too broad or has conflicting constraints. "
                f"Suggested: Split into smaller TODO items."
            )
            logger.warning("Escalation: %s", reason)
            return False, reason

        logger.debug(
            "Plan limit OK: %d/%d plans for todo_hash=%s",
            current, limit, todo_hash[:16],
        )
        return True, f"Within plan limit ({current}/{limit})"

    def check_task_limit(self, plan_id: str) -> tuple[bool, str]:
        """
        Check if we can create another task for this plan.

        Args:
            plan_id: Parent plan ID.

        Returns:
            Tuple of (can_proceed: bool, reason: str).
        """
        current = self.store.count_tasks_for_plan(plan_id)
        limit = self.limits.max_tasks_per_plan

        if current >= limit:
            reason = (
                f"Task limit exceeded: {current} tasks already exist "
                f"for plan {plan_id} (max={limit}). "
                f"Plan scope may be too large. "
                f"Suggested: Decompose the plan into smaller plans."
            )
            logger.warning("Escalation: %s", reason)
            return False, reason

        logger.debug(
            "Task limit OK: %d/%d tasks for plan=%s",
            current, limit, plan_id,
        )
        return True, f"Within task limit ({current}/{limit})"

    def check_atom_limit(self, task_id: str) -> tuple[bool, str]:
        """
        Check if we can create more atoms for this task.

        Args:
            task_id: Parent task ID.

        Returns:
            Tuple of (can_proceed: bool, reason: str).
        """
        current = self.store.count_atoms_in_task(task_id)
        limit = self.limits.max_atoms_per_task

        if current >= limit:
            reason = (
                f"Atom limit exceeded: {current} LLM atoms already exist "
                f"for task {task_id} (max={limit}). "
                f"Task scope may be too complex. "
                f"Suggested: Break the task into smaller tasks."
            )
            logger.warning("Escalation: %s", reason)
            return False, reason

        logger.debug(
            "Atom limit OK: %d/%d atoms for task=%s",
            current, limit, task_id,
        )
        return True, f"Within atom limit ({current}/{limit})"

    def check_fix_limit(self, current_depth: int) -> tuple[bool, str]:
        """
        Check if we've exceeded the maximum fix cycle depth.

        Args:
            current_depth: Current fix cycle iteration (0-indexed).

        Returns:
            Tuple of (can_proceed: bool, reason: str).
        """
        limit = self.limits.max_fix_depth

        if current_depth >= limit:
            reason = (
                f"Fix depth exceeded: {current_depth} fix cycles "
                f"already attempted (max={limit}). "
                f"Code may need fundamental rethinking. "
                f"Suggested: Review approach in the plan."
            )
            logger.warning("Escalation: %s", reason)
            return False, reason

        logger.debug("Fix limit OK: %d/%d cycles", current_depth, limit)
        return True, f"Within fix limit ({current_depth}/{limit})"

    # ─── Escalation Atom Generators ─────────────────────────────────

    def create_escalation_atoms(
        self,
        reason: str,
        todo_ref: str,
        source_json_path: str = "",
        plan_id: str | None = None,
        task_id: str | None = None,
    ) -> list[AtomicTask]:
        """
        Create the escalation atom chain that writes back to TODO.md.

        Generates:
          1. An escalation gate atom (checks and records the event)
          2. A system atom that writes to TODO.md
          3. Optionally, a system atom that creates a [DIRECTOR] meta-TODO

        Args:
            reason: Why escalation is happening.
            todo_ref: Original TODO text.
            source_json_path: Which JSON file triggered this.
            plan_id: Parent plan ID (for lineage).
            task_id: Parent task ID (for lineage).

        Returns:
            List of escalation AtomicTasks.
        """
        atoms = []

        # Escalation gate atom (order 95 — within gate range)
        gate_atom = AtomicTask(
            order=95,
            kind=AtomKind.gate,
            gate_action=GateAction(
                gate_type="escalation",
                params={
                    "check_type": "escalation_triggered",
                    "current_count": 1,
                    "limit": 0,  # Will always trigger
                    "todo_ref": todo_ref,
                },
            ),
            from_plan_id=plan_id,
            from_task_id=task_id,
            parent_todo_ref=todo_ref,
        )
        atoms.append(gate_atom)

        # System atom: write escalation to TODO.md (order 105)
        escalate_atom = AtomicTask(
            order=105,
            kind=AtomKind.system,
            system_action=SystemAction(
                action="escalate_to_todo",
                params={
                    "reason": reason,
                    "source_json_path": source_json_path,
                    "suggested_action": self._suggest_action(reason),
                    "create_director_todo": self.director_enabled,
                },
            ),
            from_plan_id=plan_id,
            from_task_id=task_id,
            parent_todo_ref=todo_ref,
        )
        atoms.append(escalate_atom)

        logger.info(
            "Created %d escalation atoms for: %s",
            len(atoms),
            reason[:100],
        )
        return atoms

    def _suggest_action(self, reason: str) -> str:
        """
        Generate a human-readable suggested action based on the escalation reason.

        Args:
            reason: The escalation reason string.

        Returns:
            Suggested action string.
        """
        reason_lower = reason.lower()
        if "plan limit" in reason_lower:
            return "Split this TODO into smaller, more focused TODO items"
        elif "task limit" in reason_lower:
            return "Decompose the plan into multiple smaller plans"
        elif "atom limit" in reason_lower:
            return "Break the task into smaller tasks with fewer atoms each"
        elif "fix depth" in reason_lower:
            return "Review the approach — the current strategy may need rethinking"
        return "Review and restructure the work item"

    # ─── Utility ────────────────────────────────────────────────────

    @staticmethod
    def hash_todo(todo_text: str) -> str:
        """
        Compute a stable hash for a TODO item text.

        Used to deduplicate plans for the same TODO across runs.

        Args:
            todo_text: Raw TODO item text.

        Returns:
            SHA256 hex digest (first 16 chars for readability).
        """
        normalized = todo_text.strip().lower()
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
