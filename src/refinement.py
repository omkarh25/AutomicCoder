"""
3-Tier Refinement Engine — MD → JSON pipeline.

Orchestrates the three refinement levels that transform raw TODO items
into execution-ready atomic task files:

  R1 (SCOPE):   TODO.md + Direction.md     → PlanFile JSON   (plans/)
  R2 (EXPAND):  Plan + DevelopmentGuidance  → TaskFile JSON   (tasks/)
  R3 (ATOMIZE): Task + AutomicTaskTemplate  → AtomicFile JSON (atoms/)

Each level writes its JSON immediately after generation/approval.
Escalation checks happen before each refinement step.

The atom tail (smoke test, review, git commit, crystallize, etc.) is
auto-injected at R3 based on config.atom_tail settings.
"""

import hashlib
import json
import logging
import uuid
from pathlib import Path

from src.config import AutomicConfig
from src.escalation import EscalationLadder
from src.json_store import JSONStore
from src.planner import scope_plan, _extract_json_array, _read_file_safe
from src.providers.base import LLMProvider
from src.schemas import (
    AtomicFile,
    AtomicTask,
    AtomKind,
    ASTTarget,
    GateAction,
    PlanFile,
    PlanItem,
    PlanStatus,
    SystemAction,
    TaskEntry,
    TaskFile,
    TaskIntent,
    TaskType,
)

logger = logging.getLogger(__name__)


class RefinementEngine:
    """
    Orchestrates the 3-tier refinement pipeline: TODO → Plan → Task → Atoms.

    Each refinement level:
      1. Checks escalation limits before proceeding
      2. Calls the LLM to generate the next level's output
      3. Writes the JSON file immediately to disk
      4. Returns the artifact for the next level

    Usage:
        engine = RefinementEngine(provider, config, store, ladder)
        plan = await engine.refine_to_plan(todo_text)
        task = await engine.refine_to_task(plan)
        atomic = await engine.refine_to_atomic(task)
    """

    def __init__(
        self,
        provider: LLMProvider,
        config: AutomicConfig,
        store: JSONStore,
        ladder: EscalationLadder,
    ) -> None:
        """
        Initialize the refinement engine.

        Args:
            provider: LLM provider for all refinement calls.
            config: AutomicConfig for file paths and settings.
            store: JSONStore for persisting JSON artifacts.
            ladder: EscalationLadder for limit checks.
        """
        self.provider = provider
        self.config = config
        self.store = store
        self.ladder = ladder

        logger.info("RefinementEngine initialized")

    # ─── R1: TODO → Plan ────────────────────────────────────────────

    async def refine_to_plan(self, todo_text: str) -> PlanFile | None:
        """
        Refinement 1: Scope TODO items into a PlanFile.

        Reads TODO.md + Direction.md → LLM → scoped plan.
        Checks plan limit before proceeding.
        Writes plan JSON immediately after generation.

        Args:
            todo_text: Raw TODO text to scope.

        Returns:
            PlanFile if successful, None if escalated or failed.
        """
        logger.info("═══ REFINEMENT 1: SCOPE ═══")
        todo_hash = EscalationLadder.hash_todo(todo_text)

        # ── Escalation check ────────────────────────────────────
        can_proceed, reason = self.ladder.check_plan_limit(todo_hash)
        if not can_proceed:
            logger.warning("R1 escalation: %s", reason)
            escalation_atoms = self.ladder.create_escalation_atoms(
                reason=reason,
                todo_ref=todo_text,
            )
            # Execute escalation atoms inline
            from src.system_atoms import SystemAtomRegistry
            registry = SystemAtomRegistry(self.config)
            for atom in escalation_atoms:
                if atom.kind == AtomKind.system:
                    await registry.execute(atom)
            return None

        # ── Call LLM for scoping ────────────────────────────────
        scoped = await scope_plan(
            provider=self.provider,
            todo_path=self.config.input_files.todo,
            direction_path=self.config.input_files.direction,
        )

        if not scoped:
            logger.error("R1 failed: scope_plan returned empty")
            return None

        # ── Build PlanFile ──────────────────────────────────────
        direction_hash = self._file_hash(self.config.input_files.direction)

        items = []
        for raw_item in scoped.get("items", []):
            items.append(PlanItem(
                kind=raw_item.get("kind", "feature"),
                summary=raw_item.get("scope", raw_item.get("summary", "")),
                files=raw_item.get("files_affected", []),
                priority=raw_item.get("priority", "medium"),
                scope=raw_item.get("scope", ""),
                todo_ref=raw_item.get("todo_ref", ""),
            ))

        plan = PlanFile(
            from_todo_ref=todo_text,
            from_todo_hash=todo_hash,
            title=scoped.get("title", "Untitled Plan"),
            direction_snapshot=direction_hash,
            scope_summary=scoped.get("scope_summary", ""),
            approach=scoped.get("approach", ""),
            files_affected=scoped.get("files_affected", []),
            risks=scoped.get("risks", []),
            estimated_atoms=scoped.get("estimated_atoms", 0),
            items=items,
        )

        # ── Write immediately to disk ───────────────────────────
        path = self.store.save_plan(plan)
        logger.info("R1 complete: plan=%s saved to %s", plan.id, path)

        return plan

    # ─── R2: Plan → Task ────────────────────────────────────────────

    async def refine_to_task(self, plan: PlanFile) -> TaskFile | None:
        """
        Refinement 2: Expand a plan into concrete tasks.

        Reads Plan + DevelopmentGuidance.md → LLM → task list.
        Checks task limit before proceeding.
        Writes task JSON immediately after generation.

        Args:
            plan: The PlanFile to expand.

        Returns:
            TaskFile if successful, None if escalated or failed.
        """
        logger.info("═══ REFINEMENT 2: EXPAND ═══")

        # ── Escalation check ────────────────────────────────────
        can_proceed, reason = self.ladder.check_task_limit(plan.id)
        if not can_proceed:
            logger.warning("R2 escalation: %s", reason)
            escalation_atoms = self.ladder.create_escalation_atoms(
                reason=reason,
                todo_ref=plan.from_todo_ref,
                source_json_path=f"plans/{plan.id}.json",
                plan_id=plan.id,
            )
            from src.system_atoms import SystemAtomRegistry
            registry = SystemAtomRegistry(self.config)
            for atom in escalation_atoms:
                if atom.kind == AtomKind.system:
                    await registry.execute(atom)
            self.store.update_plan_status(plan.id, PlanStatus.escalated)
            return None

        # ── Build LLM context ──────────────────────────────────
        guidance_content = _read_file_safe(self.config.input_files.guidance)
        guidance_hash = self._file_hash(self.config.input_files.guidance)

        plan_json = plan.model_dump_json(indent=2)
        context = (
            f"## Approved Plan\n```json\n{plan_json}\n```\n\n"
            f"## DevelopmentGuidance.md\n{guidance_content}"
        )

        messages = [
            {"role": "system", "content": R2_SYSTEM_PROMPT},
            {"role": "user", "content": f"Expand this plan into concrete tasks:\n\n{context}"},
        ]

        logger.info("Sending R2 (expand) request to LLM...")
        response = await self.provider.chat(messages, temperature=0.3)

        if response.thinking:
            logger.debug("R2 thinking trace:\n%s", response.thinking)

        # ── Parse tasks ─────────────────────────────────────────
        try:
            raw_tasks = _extract_json_array(response.content)
        except ValueError as e:
            logger.error("R2 failed to parse LLM response: %s", e)
            return None

        entries = []
        for raw in raw_tasks:
            ast_targets = []
            for t in raw.get("ast_targets", []):
                ast_targets.append(ASTTarget(
                    file=t.get("file", "unknown.py"),
                    ast_node_id=t.get("ast_node_id", "Module::unknown"),
                    node_type=t.get("node_type", "Module"),
                ))
            entries.append(TaskEntry(
                summary=raw.get("summary", ""),
                files=raw.get("files", []),
                notes=raw.get("notes", ""),
                ast_targets=ast_targets,
            ))

        # ── Build TaskFile ──────────────────────────────────────
        task = TaskFile(
            from_plan_id=plan.id,
            guidance_snapshot=guidance_hash,
            summary=f"Tasks for: {plan.title}",
            tasks=entries,
        )

        # Link back to plan
        plan.child_task_ids.append(task.id)
        self.store.save_plan(plan)

        # ── Write immediately to disk ───────────────────────────
        path = self.store.save_task(task)
        logger.info("R2 complete: task=%s saved to %s (%d entries)", task.id, path, len(entries))

        return task

    # ─── R3: Task → Atomic ──────────────────────────────────────────

    async def refine_to_atomic(self, task: TaskFile) -> AtomicFile | None:
        """
        Refinement 3: Decompose a task into execution-ready atoms.

        Reads Task + AutomicTaskTemplate.md → LLM → atom list.
        Auto-injects system/gate tail atoms based on config.
        Checks atom limit before proceeding.
        Writes atomic JSON immediately after generation.

        Args:
            task: The TaskFile to atomize.

        Returns:
            AtomicFile if successful, None if escalated or failed.
        """
        logger.info("═══ REFINEMENT 3: ATOMIZE ═══")

        # ── Escalation check ────────────────────────────────────
        can_proceed, reason = self.ladder.check_atom_limit(task.id)
        if not can_proceed:
            logger.warning("R3 escalation: %s", reason)
            escalation_atoms = self.ladder.create_escalation_atoms(
                reason=reason,
                todo_ref=task.summary,
                source_json_path=f"tasks/{task.id}.json",
                plan_id=task.from_plan_id,
                task_id=task.id,
            )
            from src.system_atoms import SystemAtomRegistry
            registry = SystemAtomRegistry(self.config)
            for atom in escalation_atoms:
                if atom.kind == AtomKind.system:
                    await registry.execute(atom)
            self.store.update_task_status(task.id, PlanStatus.escalated)
            return None

        # ── Build LLM context ──────────────────────────────────
        template_content = _read_file_safe(self.config.input_files.task_template)
        template_hash = self._file_hash(self.config.input_files.task_template)

        task_json = task.model_dump_json(indent=2)
        context = (
            f"## Task to Atomize\n```json\n{task_json}\n```\n\n"
            f"## AutomicTaskTemplate.md\n{template_content}"
        )

        messages = [
            {"role": "system", "content": R3_SYSTEM_PROMPT},
            {"role": "user", "content": f"Decompose this task into atomic tasks:\n\n{context}"},
        ]

        logger.info("Sending R3 (atomize) request to LLM...")
        response = await self.provider.chat(messages, temperature=0.3)

        if response.thinking:
            logger.debug("R3 thinking trace:\n%s", response.thinking)

        # ── Parse atoms ─────────────────────────────────────────
        try:
            raw_atoms = _extract_json_array(response.content)
        except ValueError as e:
            logger.error("R3 failed to parse LLM response: %s", e)
            return None

        llm_atoms = self._parse_llm_atoms(raw_atoms, task)

        # ── Inject tail atoms ───────────────────────────────────
        tail_atoms = self._build_tail_atoms(task)
        all_atoms = llm_atoms + tail_atoms

        # ── Build AtomicFile ────────────────────────────────────
        atomic = AtomicFile(
            from_task_id=task.id,
            template_snapshot=template_hash,
            atoms=all_atoms,
        )

        # Link back to task
        task.child_atomic_ids.append(atomic.id)
        self.store.save_task(task)

        # ── Write immediately to disk ───────────────────────────
        path = self.store.save_atomic(atomic)
        logger.info(
            "R3 complete: atomic=%s saved to %s (%d LLM + %d tail atoms)",
            atomic.id, path, len(llm_atoms), len(tail_atoms),
        )

        return atomic

    # ─── Full Pipeline ──────────────────────────────────────────────

    async def full_refinement(self, todo_text: str) -> AtomicFile | None:
        """
        Run the full R1 → R2 → R3 pipeline for a TODO item.

        Args:
            todo_text: Raw TODO text.

        Returns:
            AtomicFile ready for execution, or None if any step failed/escalated.
        """
        logger.info("Starting full refinement pipeline for TODO: %s", todo_text[:80])

        plan = await self.refine_to_plan(todo_text)
        if not plan:
            return None

        task = await self.refine_to_task(plan)
        if not task:
            return None

        atomic = await self.refine_to_atomic(task)
        return atomic

    # ─── Atom Parsing ───────────────────────────────────────────────

    def _parse_llm_atoms(
        self,
        raw_atoms: list[dict],
        task: TaskFile,
    ) -> list[AtomicTask]:
        """
        Parse raw LLM JSON output into AtomicTask objects (kind=llm).

        Args:
            raw_atoms: List of dicts from LLM response.
            task: Parent TaskFile for lineage.

        Returns:
            List of validated AtomicTask objects.
        """
        atoms = []
        for i, raw in enumerate(raw_atoms):
            try:
                targets = []
                for t in raw.get("targets", []):
                    targets.append(ASTTarget(
                        file=t.get("file", "unknown.py"),
                        ast_node_id=t.get("ast_node_id", f"Module::unknown_{i}"),
                        node_type=t.get("node_type", "Module"),
                    ))

                intent_raw = raw.get("intent", {})
                task_type_str = intent_raw.get("type", "spec")
                try:
                    task_type = TaskType(task_type_str)
                except ValueError:
                    task_type = TaskType.spec

                intent = TaskIntent(
                    type=task_type,
                    description=intent_raw.get("description", "No description"),
                    expected_behaviour=intent_raw.get("expected_behaviour", "Not specified"),
                )

                atom = AtomicTask(
                    order=raw.get("order", i + 1),
                    kind=AtomKind.llm,
                    targets=targets,
                    intent=intent,
                    from_plan_id=task.from_plan_id,
                    from_task_id=task.id,
                    parent_todo_ref=task.summary,
                )
                atoms.append(atom)
            except Exception as e:
                logger.error("Failed to parse atom %d: %s — raw: %s", i, e, raw)

        logger.info("Parsed %d LLM atoms from R3 response", len(atoms))
        return atoms

    # ─── Tail Atom Builder ──────────────────────────────────────────

    def _build_tail_atoms(self, task: TaskFile) -> list[AtomicTask]:
        """
        Build the auto-injected tail atoms based on config.atom_tail.

        These are always appended after the LLM atoms in every AtomicFile.
        Order convention:
          90–99: Gate atoms (smoke test, review, approval)
          100+:  System atoms (commit, push, crystallize, cleanup)

        Args:
            task: Parent TaskFile for lineage context.

        Returns:
            List of tail AtomicTasks (gates + system).
        """
        tail = self.config.atom_tail
        atoms = []
        gate_order = 90
        system_order = 100

        # ── Gate atoms (90–99) ──────────────────────────────────

        if tail.inject_smoke_test:
            atoms.append(AtomicTask(
                order=gate_order,
                kind=AtomKind.gate,
                gate_action=GateAction(gate_type="smoke_test"),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            gate_order += 1

        if tail.inject_review:
            atoms.append(AtomicTask(
                order=gate_order,
                kind=AtomKind.gate,
                gate_action=GateAction(
                    gate_type="review",
                    params={
                        "fix_severities": self.config.code_review.fix_severities,
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            gate_order += 1

        if tail.inject_approval:
            atoms.append(AtomicTask(
                order=gate_order,
                kind=AtomKind.gate,
                gate_action=GateAction(gate_type="approval"),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            gate_order += 1

        # ── System atoms (100+) ─────────────────────────────────

        if tail.inject_git_commit:
            atoms.append(AtomicTask(
                order=system_order,
                kind=AtomKind.system,
                system_action=SystemAction(
                    action="git_commit",
                    params={
                        "message_template": self.config.git.cicd_mode.commit_message_template,
                        "task_id": task.id,
                        "description": task.summary,
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            system_order += 1

        if tail.inject_git_push:
            atoms.append(AtomicTask(
                order=system_order,
                kind=AtomKind.system,
                system_action=SystemAction(
                    action="git_push",
                    params={
                        "remote": self.config.git.cicd_mode.push_remote,
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            system_order += 1

        if tail.inject_crystallize_to_db:
            atoms.append(AtomicTask(
                order=system_order,
                kind=AtomKind.system,
                system_action=SystemAction(
                    action="crystallize_to_db",
                    params={
                        "json_path": f"atoms/atomic_{task.id}.json",
                        "session_id": "current",
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            system_order += 1

        if tail.inject_update_todo_status:
            atoms.append(AtomicTask(
                order=system_order,
                kind=AtomKind.system,
                system_action=SystemAction(
                    action="update_todo_status",
                    params={
                        "todo_ref": task.summary,
                        "status": "done",
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            system_order += 1

        if tail.inject_archive_json:
            atoms.append(AtomicTask(
                order=system_order,
                kind=AtomKind.system,
                system_action=SystemAction(
                    action="archive_json",
                    params={
                        "json_path": f"atoms/atomic_{task.id}.json",
                        "archive_subdir": "atoms",
                    },
                ),
                from_plan_id=task.from_plan_id,
                from_task_id=task.id,
            ))
            system_order += 1

        logger.info("Built %d tail atoms (gates + system)", len(atoms))
        return atoms

    # ─── Utility ────────────────────────────────────────────────────

    @staticmethod
    def _file_hash(file_path: str) -> str:
        """Compute SHA256 hash of a file's content for snapshot tracking."""
        p = Path(file_path)
        if p.exists():
            content = p.read_text(encoding="utf-8")
            return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
        return ""


# ─── R2 System Prompt ──────────────────────────────────────────────────

R2_SYSTEM_PROMPT = """You are AutomicCoder's task expansion engine (Refinement 2).

You receive an approved scoped plan and expand it into concrete, implementable tasks.

## Input
- An approved PlanFile JSON (from Refinement 1)
- DevelopmentGuidance.md with current project state and patterns

## Output
Return a JSON array of task objects:
```json
[
  {
    "summary": "What this task does",
    "files": ["path/to/file.py"],
    "notes": "Implementation notes and approach",
    "ast_targets": [
      {
        "file": "path/to/file.py",
        "ast_node_id": "Module::filename",
        "node_type": "Module"
      }
    ]
  }
]
```

## Rules
1. Each task should be a coherent unit of work (1-5 atoms worth)
2. Tasks should be independent where possible
3. Include file paths relative to project root
4. Add implementation notes that help the atomizer
5. Return ONLY valid JSON, no markdown wrapping
"""


# ─── R3 System Prompt ──────────────────────────────────────────────────

R3_SYSTEM_PROMPT = """You are AutomicCoder's atomic task decomposition engine (Refinement 3).

You receive a TaskFile and produce execution-ready atomic tasks using the triplet schema.

## Triplet Schema
Each atomic task has:
- **order** (WHEN): execution sequence (1, 2, 3... up to 49)
- **targets** (WHO/WHOM): list of {file, ast_node_id, node_type}
- **intent** (WHAT/WHY): {type, description, expected_behaviour}

## Rules
1. Each atom = SMALLEST meaningful code change
2. Order range: 1–49 for coding atoms (50+ reserved for system)
3. File paths are relative to project root
4. ast_node_id format: "NodeType::module.Class.method(args)" or "Module::filename"
5. node_type: Module, ClassDef, FunctionDef, AsyncFunctionDef
6. intent.type: spec (new), refactor, bug_fix
7. Dependencies first (lower order numbers)
8. Separate atoms for module creation and each function

## Output
Return ONLY a valid JSON array:
```json
[
  {
    "order": 1,
    "targets": [{"file": "path/file.py", "ast_node_id": "Module::file", "node_type": "Module"}],
    "intent": {"type": "spec", "description": "Create module", "expected_behaviour": "Module exists"}
  }
]
```
"""
