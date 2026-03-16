"""
Gate Atom Handler — Control flow decision points in the atom chain.

Gates are atoms that pause, check, or branch the execution flow.
They sit between LLM atoms and system atoms in the execution order.

Gate types:
  approval    — Pause for human Y/N (CI/CD: auto-approve)
  smoke_test  — Run tests, pass/fail gates next atom
  review      — LLM code review (hybrid: LLM + gate)
  escalation  — Check if limits exceeded, escalate if so

Order convention: Gates occupy order range 90–99.
"""

import logging
from typing import Literal

from src.schemas import AtomicTask, AtomKind, GateAction

logger = logging.getLogger(__name__)


class GateHandler:
    """
    Handles gate atoms — decision points in the atom execution chain.

    Gates determine whether execution continues, pauses for approval,
    or escalates. Each gate type has a dedicated handler method.

    Usage:
        handler = GateHandler(config, provider, is_cicd=False)
        atom = AtomicTask(kind="gate", gate_action=GateAction(gate_type="approval"))
        result = await handler.execute(atom, context)
    """

    def __init__(self, config, provider=None, is_cicd: bool = False) -> None:
        """
        Initialize the gate handler.

        Args:
            config: AutomicConfig instance.
            provider: LLM provider (needed for 'review' gate type).
            is_cicd: Whether we're in CI/CD mode (affects approval behavior).
        """
        self.config = config
        self.provider = provider
        self.is_cicd = is_cicd

        self._handlers = {
            "approval": self._handle_approval,
            "smoke_test": self._handle_smoke_test,
            "review": self._handle_review,
            "escalation": self._handle_escalation,
        }

        logger.info(
            "GateHandler initialized: is_cicd=%s, gate_types=%s",
            is_cicd,
            list(self._handlers.keys()),
        )

    async def execute(
        self,
        atom: AtomicTask,
        context: dict | None = None,
    ) -> AtomicTask:
        """
        Execute a gate atom by dispatching to its handler.

        Args:
            atom: AtomicTask with kind='gate' and a valid gate_action.
            context: Optional execution context (file paths, previous atoms, etc.).

        Returns:
            Updated AtomicTask with verdict set.
        """
        if not atom.gate_action:
            atom.verdict = "fail"
            atom.verdict_reason = "Gate atom has no gate_action defined"
            logger.error("Gate atom %s has no gate_action", atom.id)
            return atom

        gate_type = atom.gate_action.gate_type
        handler = self._handlers.get(gate_type)

        if handler is None:
            atom.verdict = "fail"
            atom.verdict_reason = (
                f"Unknown gate type '{gate_type}'. "
                f"Registered: {list(self._handlers.keys())}"
            )
            logger.error("Unknown gate type: %s", gate_type)
            return atom

        logger.info(
            "Executing gate atom: type=%s, params=%s",
            gate_type,
            atom.gate_action.params,
        )

        try:
            atom = await handler(atom, context or {})
        except Exception as e:
            atom.verdict = "fail"
            atom.verdict_reason = f"Gate exception: {e}"
            logger.exception("Gate atom %s (%s) raised exception", atom.id[:12], gate_type)

        return atom

    # ─── Gate Handlers ──────────────────────────────────────────────

    async def _handle_approval(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Approval gate — pause for human Y/N or auto-approve in CI/CD.

        In CI/CD mode: auto-approves (pass).
        In manual mode: prompts user via Rich console.

        Params:
            message: Custom approval message.
            auto_approve: Override CI/CD auto-approve.
        """
        auto_approve = atom.gate_action.params.get("auto_approve", self.is_cicd)
        message = atom.gate_action.params.get(
            "message",
            "Approve execution to continue?",
        )

        if auto_approve:
            atom.verdict = "pass"
            atom.verdict_reason = "Auto-approved (CI/CD mode)"
            logger.info("Gate: approval auto-approved (CI/CD mode)")
            return atom

        # Manual approval via Rich prompt
        from src.display.prompts import confirm_action
        from src.display.panels import show_info

        show_info(f"🚦 Gate: {message}")
        approved = confirm_action(message)

        atom.verdict = "pass" if approved else "fail"
        atom.verdict_reason = "User approved" if approved else "User rejected"
        logger.info("Gate: approval %s by user", atom.verdict)
        return atom

    async def _handle_smoke_test(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Smoke test gate — run tests and pass/fail based on results.

        Uses the smoke test runner from src.smoke. If tests pass,
        the gate passes and execution continues. If tests fail,
        the gate fails and subsequent atoms may be skipped.

        Params:
            command: Override test command (default: from config).
            timeout: Override timeout (default: from config).
            file_paths: Specific files to verify (Python syntax check).
        """
        from src.smoke import run_smoke_tests, run_python_verify
        from src.display.panels import show_success, show_error

        file_paths = context.get("file_paths", [])
        command = atom.gate_action.params.get("command", "")
        timeout = atom.gate_action.params.get(
            "timeout",
            self.config.smoke_tests.timeout_seconds,
        )

        all_passed = True
        messages = []

        # Quick Python syntax verification for generated files
        if file_paths:
            for fp in file_paths:
                result = await run_python_verify(fp)
                if result.passed:
                    show_success(f"Syntax OK: {fp}")
                    messages.append(f"✓ {fp}")
                else:
                    show_error(f"Syntax FAIL: {fp} — {result.output[:100]}")
                    messages.append(f"✗ {fp}: {result.output[:100]}")
                    all_passed = False

        # Run configured smoke test command if enabled
        if command or (self.config.smoke_tests.enabled and not file_paths):
            cmd = command or self.config.smoke_tests.command
            result = await run_smoke_tests(cmd, timeout_seconds=timeout)
            if result.passed:
                show_success("Smoke tests passed")
                messages.append("✓ smoke tests")
            else:
                show_error(f"Smoke tests failed: {result.output[:100]}")
                messages.append(f"✗ smoke tests: {result.output[:100]}")
                all_passed = False

        atom.verdict = "pass" if all_passed else "fail"
        atom.verdict_reason = "; ".join(messages) if messages else "No tests configured"
        logger.info("Gate: smoke_test %s — %s", atom.verdict, atom.verdict_reason[:200])
        return atom

    async def _handle_review(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Code review gate — LLM reviews generated code.

        This is a hybrid gate: it calls the LLM for review (like a coding atom)
        but acts as a gate (pass/fail decision). If critical issues are found,
        fix atoms are generated and inserted before the next system atoms.

        Params:
            fix_severities: Which severities to generate fixes for.
            max_fix_cycles: Maximum fix iterations.

        Context:
            file_paths: List of generated file paths to review.
            coded_atoms: List of atoms that produced code.
        """
        from src.reviewer import review_code
        from src.display.panels import show_info, show_warning, show_success

        if not self.provider:
            atom.verdict = "skipped"
            atom.verdict_reason = "No LLM provider for review gate"
            logger.warning("Review gate skipped — no provider")
            return atom

        file_paths = context.get("file_paths", [])
        coded_atoms = context.get("coded_atoms", [])

        if not file_paths:
            atom.verdict = "pass"
            atom.verdict_reason = "No files to review"
            return atom

        fix_severities = atom.gate_action.params.get(
            "fix_severities",
            self.config.code_review.fix_severities,
        )

        show_info("🔍 Code review gate — reviewing generated code...")

        review_result, fix_atoms = await review_code(
            provider=self.provider,
            file_paths=file_paths,
            atoms=coded_atoms,
            fix_severities=fix_severities,
        )

        quality = review_result.get("overall_quality", "unknown")
        issues_count = len(review_result.get("issues", []))

        if quality == "good" or not fix_atoms:
            atom.verdict = "pass"
            atom.verdict_reason = f"Review passed: quality={quality}, issues={issues_count}"
            show_success(f"Code review passed — quality: {quality}")
        else:
            atom.verdict = "fail"
            atom.verdict_reason = (
                f"Review found {len(fix_atoms)} fixable issues "
                f"(quality={quality})"
            )
            # Store fix atoms in context for the executor to pick up
            context["fix_atoms"] = fix_atoms
            show_warning(
                f"Review found {len(fix_atoms)} issues to fix "
                f"(quality: {quality})"
            )

        logger.info(
            "Gate: review %s — quality=%s, issues=%d, fix_atoms=%d",
            atom.verdict,
            quality,
            issues_count,
            len(fix_atoms),
        )
        return atom

    async def _handle_escalation(
        self,
        atom: AtomicTask,
        context: dict,
    ) -> AtomicTask:
        """
        Escalation gate — check if refinement limits are exceeded.

        If limits are exceeded, this gate fails and triggers the escalation
        system atom to write back to TODO.md.

        Params:
            check_type: What to check ('plans', 'tasks', 'atoms', 'fixes').
            current_count: Current count of the thing being checked.
            limit: Maximum allowed (from config).
            todo_ref: Original TODO text for escalation message.
        """
        check_type = atom.gate_action.params.get("check_type", "unknown")
        current_count = atom.gate_action.params.get("current_count", 0)
        limit = atom.gate_action.params.get("limit", 999)
        todo_ref = atom.gate_action.params.get("todo_ref", "")

        if current_count >= limit:
            atom.verdict = "fail"
            atom.verdict_reason = (
                f"Escalation: {check_type} count ({current_count}) "
                f">= limit ({limit}). Escalating to TODO.md."
            )
            # Set escalation context for downstream system atom
            context["escalation_needed"] = True
            context["escalation_reason"] = atom.verdict_reason
            context["escalation_todo_ref"] = todo_ref
            logger.warning(
                "Gate: escalation TRIGGERED — %s count %d >= limit %d",
                check_type,
                current_count,
                limit,
            )
        else:
            atom.verdict = "pass"
            atom.verdict_reason = (
                f"{check_type} count ({current_count}) "
                f"within limit ({limit})"
            )
            logger.info(
                "Gate: escalation OK — %s count %d < limit %d",
                check_type,
                current_count,
                limit,
            )

        return atom
