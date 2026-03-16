"""
Planner module for AutomicCoder — 2-Phase Refinement.

Phase 1 (SCOPE): Reads TODO.md + Direction.md → LLM produces a high-level
  scoped plan (what files, what approach, what order). Presented to user
  for approval, like Cline's plan mode.

Phase 2 (ATOMIZE): Takes the approved scoped plan + DevelopmentGuidance.md
  → LLM produces a detailed list of AtomicTasks in triplet schema.
"""

import json
import logging
import re
import uuid
from pathlib import Path

from src.providers.base import LLMProvider
from src.schemas import AtomicTask, ASTTarget, TaskIntent, TaskType, TaskPlan

logger = logging.getLogger(__name__)


# ─── Phase 1: Scope Plan System Prompt ──────────────────────────────────

SCOPE_SYSTEM_PROMPT = """You are AutomicCoder's scoping engine. Your job is to read raw TODO items (which may contain features, refactors, bug entries, or even random thoughts) and produce a HIGH-LEVEL scoped plan relative to the project.

## What you receive:
- TODO.md: raw task entries (may be messy, unstructured, contain random ideas)
- Direction.md: the project's vision and design principles

## What you produce:
A clear, structured scoped plan as a JSON object:

```json
{
  "title": "Short title for this batch of work",
  "scope_summary": "2-3 sentence summary of what this batch accomplishes",
  "approach": "High-level approach — what strategy to use",
  "files_affected": ["list/of/files.py", "to/be/created/or/modified.py"],
  "risks": ["Any risks or concerns"],
  "estimated_atoms": 8,
  "items": [
    {
      "todo_ref": "Which TODO item this addresses",
      "scope": "What exactly we'll build for this item",
      "approach": "How we'll approach this specific item",
      "priority": "high|medium|low"
    }
  ]
}
```

## Rules:
1. Filter out ideas that don't fit the project direction — flag them as "out_of_scope"
2. Group related TODOs together
3. Order by dependency (foundations first)
4. Be specific about files to create/modify
5. Return ONLY valid JSON, no markdown wrapping
"""


# ─── Phase 2: Atomize Plan System Prompt ────────────────────────────────

ATOMIZE_SYSTEM_PROMPT = """You are AutomicCoder's atomic task decomposition engine. You receive an approved scoped plan and produce detailed atomic tasks using the triplet schema.

## What you receive:
- An approved scoped plan (from Phase 1)
- DevelopmentGuidance.md: current project state, patterns, coding standards

## Triplet Schema
Each atomic task has:
- **order** (WHEN): execution sequence (1, 2, 3...)
- **targets** (WHO/WHOM): list of {file, ast_node_id, node_type}
- **intent** (WHAT/WHY): {type, description, expected_behaviour}

## Rules
1. Each atom should be the SMALLEST meaningful code change
2. File paths are relative to the project root
3. ast_node_id format: "NodeType::module.Class.method(args)" or "Module::filename" for new files
4. node_type: one of "Module", "ClassDef", "FunctionDef", "AsyncFunctionDef"
5. intent.type: one of "spec" (new code), "refactor", "bug_fix"
6. Order atoms so dependencies come first
7. For files with multiple functions, create separate atoms for the module and each function

## Output Format
Return ONLY a valid JSON array of atomic tasks:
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


# ─── File Reading Helpers ───────────────────────────────────────────────

def _read_file_safe(path: str) -> str:
    """Read a file, returning empty string if it doesn't exist."""
    p = Path(path)
    if p.exists():
        content = p.read_text(encoding="utf-8")
        logger.debug("Read %d chars from %s", len(content), path)
        return content
    logger.warning("File not found: %s", path)
    return ""


# ─── JSON Extraction Helpers ────────────────────────────────────────────

def _extract_json_array(text: str) -> list[dict]:
    """Extract a JSON array from LLM response text."""
    text = text.strip()
    if text.startswith("["):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    json_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1).strip())
        except json.JSONDecodeError:
            pass

    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not extract JSON array from LLM response: {text[:200]}...")


def _extract_json_object(text: str) -> dict:
    """Extract a JSON object from LLM response text."""
    text = text.strip()
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    json_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1).strip())
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not extract JSON object from response: {text[:200]}...")


# ─── Phase 1: SCOPE ────────────────────────────────────────────────────

async def scope_plan(
    provider: LLMProvider,
    todo_path: str,
    direction_path: str | None = None,
) -> dict:
    """
    Refinement 1: Scope the TODO items against the project direction.

    Reads raw TODO.md (features, refactors, bugs, random thoughts) and
    Direction.md, then produces a high-level scoped plan for user approval.

    Args:
        provider: LLM provider.
        todo_path: Path to TODO.md.
        direction_path: Path to Direction.md.

    Returns:
        Scoped plan as a dict (title, scope_summary, items, files_affected, etc.).
    """
    logger.info("=== REFINEMENT 1: SCOPE ===")
    logger.info("Scoping TODO items from %s", todo_path)

    todo_content = _read_file_safe(todo_path)
    if not todo_content.strip():
        logger.error("TODO.md is empty — nothing to scope")
        return {}

    context_parts = [f"## TODO.md\n{todo_content}"]

    if direction_path:
        direction_content = _read_file_safe(direction_path)
        if direction_content:
            context_parts.append(f"## Direction.md\n{direction_content}")

    context = "\n\n---\n\n".join(context_parts)

    messages = [
        {"role": "system", "content": SCOPE_SYSTEM_PROMPT},
        {"role": "user", "content": f"Scope the following TODO items for this project:\n\n{context}"},
    ]

    logger.info("Sending scope request to LLM...")
    response = await provider.chat(messages, temperature=0.3)

    if response.thinking:
        logger.debug("Scope thinking trace:\n%s", response.thinking)

    try:
        scoped = _extract_json_object(response.content)
        logger.info("Scope complete: title='%s', items=%d, est_atoms=%d",
                     scoped.get("title", "?"),
                     len(scoped.get("items", [])),
                     scoped.get("estimated_atoms", 0))
        return scoped
    except ValueError as e:
        logger.error("Failed to parse scope response: %s", e)
        logger.error("Raw response: %s", response.content[:500])
        return {}


# ─── Phase 2: ATOMIZE ──────────────────────────────────────────────────

async def atomize_plan(
    provider: LLMProvider,
    scoped_plan: dict,
    guidance_path: str | None = None,
    todo_id: str | None = None,
    session_id: str | None = None,
) -> TaskPlan:
    """
    Refinement 2: Decompose an approved scoped plan into atomic tasks.

    Takes the user-approved scoped plan and DevelopmentGuidance.md to
    produce detailed AtomicTasks in the triplet schema.

    Args:
        provider: LLM provider.
        scoped_plan: The approved scoped plan dict from Phase 1.
        guidance_path: Path to DevelopmentGuidance.md.
        todo_id: Parent TODO identifier.
        session_id: Session identifier.

    Returns:
        TaskPlan with ordered AtomicTasks.
    """
    tid = todo_id or str(uuid.uuid4())
    sid = session_id or str(uuid.uuid4())

    logger.info("=== REFINEMENT 2: ATOMIZE ===")
    logger.info("Atomizing scoped plan: '%s'", scoped_plan.get("title", "untitled"))

    # Build context
    context_parts = [
        f"## Approved Scoped Plan\n```json\n{json.dumps(scoped_plan, indent=2)}\n```"
    ]

    if guidance_path:
        guidance_content = _read_file_safe(guidance_path)
        if guidance_content:
            context_parts.append(f"## DevelopmentGuidance.md\n{guidance_content}")

    context = "\n\n---\n\n".join(context_parts)

    messages = [
        {"role": "system", "content": ATOMIZE_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Decompose this approved scoped plan into atomic tasks.\n"
            f"Use the development guidance for context on existing code and patterns.\n\n"
            f"{context}"
        )},
    ]

    logger.info("Sending atomize request to LLM...")
    response = await provider.chat(messages, temperature=0.3)

    if response.thinking:
        logger.debug("Atomize thinking trace:\n%s", response.thinking)

    # Parse response into atoms
    try:
        raw_atoms = _extract_json_array(response.content)
        logger.info("LLM returned %d raw atoms", len(raw_atoms))
    except ValueError as e:
        logger.error("Failed to parse atomize response: %s", e)
        logger.error("Raw response: %s", response.content[:500])
        return TaskPlan(session_id=sid, todo_id=tid, atoms=[])

    atoms = _parse_atoms_from_response(raw_atoms, tid)
    logger.info("Successfully parsed %d atomic tasks", len(atoms))

    return TaskPlan(session_id=sid, todo_id=tid, atoms=atoms)


# ─── Legacy: Combined Plan (for run command) ────────────────────────────

async def create_plan(
    provider: LLMProvider,
    todo_path: str,
    direction_path: str | None = None,
    guidance_path: str | None = None,
    todo_id: str | None = None,
    session_id: str | None = None,
) -> TaskPlan:
    """
    Combined plan: scope + atomize in one call (for --run mode).

    Runs both refinements sequentially without user approval in between.
    Used by the `automic run` command for non-interactive execution.

    Args:
        provider: LLM provider.
        todo_path: Path to TODO.md.
        direction_path: Path to Direction.md.
        guidance_path: Path to DevelopmentGuidance.md.
        todo_id: Optional TODO item ID.
        session_id: Session identifier.

    Returns:
        TaskPlan with ordered AtomicTasks.
    """
    # Phase 1: Scope
    scoped = await scope_plan(provider, todo_path, direction_path)
    if not scoped:
        return TaskPlan(
            session_id=session_id or str(uuid.uuid4()),
            todo_id=todo_id or str(uuid.uuid4()),
            atoms=[],
        )

    # Phase 2: Atomize
    return await atomize_plan(
        provider, scoped, guidance_path, todo_id, session_id
    )


# ─── Atom Parsing Helper ───────────────────────────────────────────────

def _parse_atoms_from_response(
    raw_atoms: list[dict],
    todo_id: str,
) -> list[AtomicTask]:
    """Parse raw LLM JSON output into validated AtomicTask objects."""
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
                id=str(uuid.uuid4()),
                todo_id=todo_id,
                order=raw.get("order", i + 1),
                targets=targets,
                intent=intent,
            )
            atoms.append(atom)

        except Exception as e:
            logger.error("Failed to parse atom %d: %s — raw: %s", i, e, raw)
            continue

    return atoms
