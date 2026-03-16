"""
Atom Executor — Dispatches atoms to the correct handler based on kind.

The executor is the runtime engine that processes an AtomicFile's atom list
in order. For each atom, it routes to the appropriate handler:

  kind='llm'    → LLM provider (coder.py)
  kind='system'  → SystemAtomRegistry (system_atoms.py)
  kind='gate'    → GateHandler (gate_atoms.py)

Execution rules:
  - Atoms execute in order (sorted by atom.order)
  - If a gate atom fails, subsequent atoms may be skipped (configurable)
  - If an LLM atom fails, execution continues (verdict recorded)
  - If a system atom fails, execution stops (system failures are hard errors)
  - Fix atoms from review gates are dynamically inserted at order 50–59
"""

import logging
from typing import Literal

from src.config import AutomicConfig
from src.schemas import (
    AtomicTask,
    AtomicFile,
    AtomKind,
    PlanStatus,
)
from src.providers.base import LLMProvider
from src.system_atoms import SystemAtomRegistry
from src.gate_atoms import GateHandler
from src.json_store import JSONStore

logger = logging.getLogger(__name__)


class AtomExecutor:
    """
    Dispatches atoms to the correct handler based on kind.

    Processes an AtomicFile's atom list sequentially, routing each atom
    to its appropriate handler (LLM, system, or gate). Maintains execution
    context that flows between atoms (e.g., file paths from LLM atoms
    are passed to smoke test gates).

    Usage:
        executor = AtomExecutor(provider, config, store, is_cicd=False)
        result = await executor.execute_atomic_file(atomic_file)
    """

    def __init__(
        self,
        provider: LLMProvider,
        config: AutomicConfig,
        store: JSONStore,
        is_cicd: bool = False,
    ) -> None:
        """
        Initialize the executor with all three handlers.

        Args:
            provider: LLM provider for coding atoms and review gates.
            config: AutomicConfig for all settings.
            store: JSONStore for updating atom verdicts.
            is_cicd: Whether to run in CI/CD mode (affects gate behavior).
        """
        self.provider = provider
        self.config = config
        self.store = store
        self.is_cicd = is_cicd

        self.system_registry = SystemAtomRegistry(config)
        self.gate_handler = GateHandler(config, provider, is_cicd)

        logger.info(
            "AtomExecutor initialized: provider=%s, is_cicd=%s",
            provider.get_provider_name(),
            is_cicd,
        )

    async def execute_atomic_file(
        self,
        atomic_file: AtomicFile,
        skip_on_gate_fail: bool = True,
    ) -> AtomicFile:
        """
        Execute all atoms in an AtomicFile in order.

        Processes each atom sequentially, maintaining a shared context
        dict that flows between atoms. LLM atoms populate file_paths,
        gates check those files, system atoms commit/push them.

        Args:
            atomic_file: The AtomicFile containing atoms to execute.
            skip_on_gate_fail: If True, skip remaining LLM/gate atoms
                               when a gate fails (system atoms still run).

        Returns:
            Updated AtomicFile with all verdicts set.
        """
        logger.info(
            "═" * 60 + "\n"
            "Executing AtomicFile: %s (%d atoms)\n" + "═" * 60,
            atomic_file.id,
            len(atomic_file.atoms),
        )

        # Shared context that flows between atoms
        context: dict = {
            "file_paths": [],       # Populated by LLM atoms
            "coded_atoms": [],      # LLM atoms that produced code
            "fix_atoms": [],        # Fix atoms from review gate
            "escalation_needed": False,
            "gate_failed": False,   # Set when a gate fails
            "atomic_file_id": atomic_file.id,
            "from_task_id": atomic_file.from_task_id,
        }

        # Sort atoms by order
        sorted_atoms = sorted(atomic_file.atoms, key=lambda a: a.order)

        for atom in sorted_atoms:
            # Check if we should skip due to gate failure
            if context["gate_failed"] and skip_on_gate_fail:
                if atom.kind in (AtomKind.llm, AtomKind.gate):
                    atom.verdict = "skipped"
                    atom.verdict_reason = "Skipped due to prior gate failure"
                    logger.info(
                        "Skipping atom #%d (%s) — gate failed upstream",
                        atom.order,
                        atom.kind.value,
                    )
                    continue
                # System atoms still run even after gate failure
                # (e.g., escalation, cleanup)

            logger.info(
                "─── Atom #%d [%s] ───────────────────────────────",
                atom.order,
                atom.kind.value,
            )

            # Dispatch to correct handler
            atom = await self._dispatch(atom, context)

            # Post-execution bookkeeping
            self._update_context(atom, context)

            # Handle dynamic fix atom insertion from review gate
            if context.get("fix_atoms") and atom.kind == AtomKind.gate:
                await self._execute_fix_atoms(context, sorted_atoms)

        # Determine overall status
        atomic_file = self._compute_file_status(atomic_file)

        # Save updated atomic file
        self.store.save_atomic(atomic_file)

        logger.info(
            "AtomicFile %s execution complete: status=%s",
            atomic_file.id,
            atomic_file.status.value,
        )
        return atomic_file

    async def _dispatch(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Route an atom to its handler based on kind.

        Args:
            atom: The atom to execute.
            context: Shared execution context.

        Returns:
            Updated atom with verdict set.
        """
        match atom.kind:
            case AtomKind.llm:
                return await self._execute_llm_atom(atom, context)
            case AtomKind.system:
                return await self.system_registry.execute(atom)
            case AtomKind.gate:
                return await self.gate_handler.execute(atom, context)
            case _:
                atom.verdict = "fail"
                atom.verdict_reason = f"Unknown atom kind: {atom.kind}"
                logger.error("Unknown atom kind: %s", atom.kind)
                return atom

    async def _execute_llm_atom(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Execute an LLM coding atom using the coder module.

        Args:
            atom: AtomicTask with kind='llm', targets, and intent.
            context: Shared execution context.

        Returns:
            Updated atom with verdict and diff set.
        """
        from src.coder import code_atom
        from src.display.panels import show_code, show_success, show_error

        if not atom.intent:
            atom.verdict = "fail"
            atom.verdict_reason = "LLM atom has no intent defined"
            logger.error("LLM atom %s has no intent", atom.id)
            return atom

        logger.info(
            "LLM atom #%d: %s → %s",
            atom.order,
            atom.intent.description,
            atom.targets[0].file if atom.targets else "unknown",
        )

        try:
            # Get all atoms for context (previously passed atoms)
            all_atoms = context.get("coded_atoms", [])

            file_path, code = await code_atom(
                provider=self.provider,
                atom=atom,
                all_atoms=all_atoms,
            )

            show_code(code, file_path)

            atom.diff = code
            atom.verdict = "pass"
            show_success(f"Atom #{atom.order}: {atom.intent.description}")

        except Exception as e:
            atom.verdict = "fail"
            atom.verdict_reason = str(e)
            show_error(f"Atom #{atom.order} failed: {e}")
            logger.error("LLM atom #%d failed: %s", atom.order, e)

        return atom

    def _update_context(self, atom: AtomicTask, context: dict) -> None:
        """
        Update shared context after an atom executes.

        Populates file_paths from LLM atoms, tracks gate failures, etc.

        Args:
            atom: The just-executed atom.
            context: Shared execution context to update.
        """
        if atom.kind == AtomKind.llm and atom.verdict == "pass":
            # Collect file paths for smoke test and review gates
            for target in atom.targets:
                if target.file not in context["file_paths"]:
                    context["file_paths"].append(target.file)
            context["coded_atoms"].append(atom)

        if atom.kind == AtomKind.gate and atom.verdict == "fail":
            context["gate_failed"] = True
            logger.warning(
                "Gate atom #%d failed — downstream atoms may be skipped",
                atom.order,
            )

    async def _execute_fix_atoms(
        self,
        context: dict,
        existing_atoms: list[AtomicTask],
    ) -> None:
        """
        Execute dynamically generated fix atoms from a review gate.

        Fix atoms are inserted at order 50–59 and coded immediately.

        Args:
            context: Shared context containing fix_atoms from review gate.
            existing_atoms: The original atom list (for reference).
        """
        fix_atoms = context.pop("fix_atoms", [])
        if not fix_atoms:
            return

        from src.display.panels import show_info, show_warning

        show_warning(f"Executing {len(fix_atoms)} fix atoms from review...")
        logger.info("Executing %d fix atoms from review gate", len(fix_atoms))

        for i, fix_atom in enumerate(fix_atoms):
            fix_atom.order = 50 + i
            fix_atom.kind = AtomKind.llm

            fix_atom = await self._execute_llm_atom(fix_atom, context)
            self._update_context(fix_atom, context)

        show_info(
            f"Fix atoms complete: "
            f"{sum(1 for a in fix_atoms if a.verdict == 'pass')} passed, "
            f"{sum(1 for a in fix_atoms if a.verdict == 'fail')} failed"
        )

    def _compute_file_status(self, atomic_file: AtomicFile) -> AtomicFile:
        """
        Compute the overall status of an AtomicFile from its atom verdicts.

        Status rules:
          - All atoms pass → completed
          - Some pass, some fail → failed (partial success not tracked at file level)
          - All fail → failed
          - Any escalation → escalated

        Args:
            atomic_file: The AtomicFile to compute status for.

        Returns:
            Updated AtomicFile with status set.
        """
        verdicts = [a.verdict for a in atomic_file.atoms]

        # Check for escalation
        has_escalation = any(
            a.kind == AtomKind.gate
            and a.gate_action
            and a.gate_action.gate_type == "escalation"
            and a.verdict == "fail"
            for a in atomic_file.atoms
        )

        if has_escalation:
            atomic_file.status = PlanStatus.escalated
        elif all(v in ("pass", "skipped") for v in verdicts):
            atomic_file.status = PlanStatus.completed
        else:
            atomic_file.status = PlanStatus.failed

        passed = sum(1 for v in verdicts if v == "pass")
        failed = sum(1 for v in verdicts if v == "fail")
        skipped = sum(1 for v in verdicts if v == "skipped")

        logger.info(
            "AtomicFile %s status: %s (passed=%d, failed=%d, skipped=%d)",
            atomic_file.id,
            atomic_file.status.value,
            passed,
            failed,
            skipped,
        )

        return atomic_file
