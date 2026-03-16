"""
Coder module for AutomicCoder.

Takes AtomicTasks and generates code using the LLM.
For POC v0.1: generates complete file content and writes directly.
Future: libcst-based surgical AST edits with unified diffs.
"""

import json
import logging
import re
from pathlib import Path

from src.providers.base import LLMProvider
from src.schemas import AtomicTask

logger = logging.getLogger(__name__)


# ─── System Prompt for Coding ───────────────────────────────────────────

CODER_SYSTEM_PROMPT = """You are AutomicCoder's code generation engine. You receive atomic tasks and produce Python code.

## Rules
1. Generate ONLY the code content for the specified file/function
2. Include proper docstrings and type hints
3. Follow PEP 8 style
4. Use logging (not print) for any output
5. Include all necessary imports at the top of the file

## Output Format
Return the COMPLETE file content wrapped in a code block. Do not include explanations outside the code block.

Example for a new module:
```python
\"\"\"Calculator module.\"\"\"


def add(a: float, b: float) -> float:
    \"\"\"Return the sum of a and b.\"\"\"
    return a + b
```

If updating an existing file, return the ENTIRE updated file content, not just the changed part.
"""


def _extract_code_block(text: str) -> str:
    """
    Extract Python code from LLM response.

    Handles markdown code blocks and plain code.

    Args:
        text: Raw LLM response.

    Returns:
        Extracted Python code string.
    """
    # Try markdown code block first
    code_match = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.DOTALL)
    if code_match:
        return code_match.group(1).strip()

    # If it looks like raw Python code (starts with import, def, class, #, or """)
    stripped = text.strip()
    if stripped and any(stripped.startswith(kw) for kw in
                        ("import ", "from ", "def ", "class ", "#", '"""', "'''")):
        return stripped

    # Last resort: return everything after removing obvious non-code
    return stripped


def _build_existing_context(file_path: str) -> str:
    """
    Read existing file content for context if it exists.

    Args:
        file_path: Path to the target file.

    Returns:
        Existing file content or empty string.
    """
    p = Path(file_path)
    if p.exists():
        content = p.read_text(encoding="utf-8")
        return f"\n\n## Existing file content ({file_path}):\n```python\n{content}\n```"
    return ""


async def code_atom(
    provider: LLMProvider,
    atom: AtomicTask,
    all_atoms: list[AtomicTask] | None = None,
) -> tuple[str, str]:
    """
    Generate code for a single atomic task.

    Calls the LLM with the atom's intent and target information,
    extracts the code, and writes it to the target file.

    Args:
        provider: The LLM provider to use.
        atom: The atomic task to code.
        all_atoms: Optional full list of atoms for context.

    Returns:
        Tuple of (file_path, generated_code).

    Raises:
        RuntimeError: If code generation or file writing fails.
    """
    file_path = atom.targets[0].file if atom.targets else "output/unknown.py"
    ast_node = atom.targets[0].ast_node_id if atom.targets else "Module::unknown"

    logger.info("Coding atom #%d: %s → %s", atom.order, atom.intent.description, file_path)

    # Build context for the LLM
    context_parts = [
        f"## Atomic Task #{atom.order}",
        f"**File:** {file_path}",
        f"**AST Target:** {ast_node}",
        f"**Type:** {atom.intent.type.value}",
        f"**Description:** {atom.intent.description}",
        f"**Expected Behaviour:** {atom.intent.expected_behaviour}",
    ]

    # Add existing file context if updating
    existing = _build_existing_context(file_path)
    if existing:
        context_parts.append(existing)

    # Add context from other atoms that target the same file (for coherence)
    if all_atoms:
        same_file_atoms = [
            a for a in all_atoms
            if a.targets and a.targets[0].file == file_path
            and a.order < atom.order
            and a.verdict == "pass"
        ]
        if same_file_atoms:
            context_parts.append("\n## Previously completed atoms for this file:")
            for prev in same_file_atoms:
                context_parts.append(f"- Atom #{prev.order}: {prev.intent.description}")

    user_message = "\n".join(context_parts)

    messages = [
        {"role": "system", "content": CODER_SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    logger.info("Sending coding request to LLM for atom #%d...", atom.order)
    response = await provider.chat(messages, temperature=0.2)

    # Log thinking if available
    if response.thinking:
        logger.debug("Coding thinking trace for atom #%d:\n%s", atom.order, response.thinking)

    # Extract code
    code = _extract_code_block(response.content)
    if not code:
        raise RuntimeError(f"LLM returned empty code for atom #{atom.order}")

    logger.info("Generated %d chars of code for %s", len(code), file_path)

    # Write to file
    write_code_to_file(file_path, code)

    return file_path, code


def write_code_to_file(file_path: str, code: str) -> None:
    """
    Write generated code to the target file.

    Creates parent directories if needed.

    Args:
        file_path: Relative path for the output file.
        code: Python code content to write.
    """
    p = Path(file_path)
    p.parent.mkdir(parents=True, exist_ok=True)

    p.write_text(code + "\n", encoding="utf-8")
    logger.info("Wrote %d chars to %s", len(code), file_path)


async def code_all_atoms(
    provider: LLMProvider,
    atoms: list[AtomicTask],
    verbose: bool = False,
) -> list[AtomicTask]:
    """
    Code all atoms in order, updating verdicts as we go.

    Args:
        provider: The LLM provider.
        atoms: Ordered list of AtomicTasks to code.
        verbose: Whether to display thinking traces.

    Returns:
        Updated list of AtomicTasks with verdicts set.
    """
    from src.display.panels import show_code, show_thinking, show_success, show_error

    for atom in sorted(atoms, key=lambda a: a.order):
        logger.info("=" * 60)
        logger.info("Starting atom #%d: %s", atom.order, atom.intent.description)

        try:
            file_path, code = await code_atom(provider, atom, all_atoms=atoms)

            # Show generated code
            show_code(code, file_path)

            # Show thinking trace if verbose
            if verbose and hasattr(atom, "_thinking") and atom._thinking:
                show_thinking(atom._thinking)

            atom.diff = code  # Store generated code as "diff" for now
            atom.verdict = "pass"
            show_success(f"Atom #{atom.order}: {atom.intent.description}")

        except Exception as e:
            logger.error("Atom #%d failed: %s", atom.order, e)
            atom.verdict = "fail"
            atom.verdict_reason = str(e)
            show_error(f"Atom #{atom.order} failed: {e}")

    return atoms
