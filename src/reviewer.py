"""
Code reviewer for AutomicCoder.

LLM-based code review that reads generated code, identifies issues,
and generates fix atoms for the coder to apply.
Part of Refinement 3 (Code + Review cycle).
"""

import json
import logging
import re
from pathlib import Path

from src.providers.base import LLMProvider
from src.schemas import AtomicTask, ASTTarget, TaskIntent, TaskType

logger = logging.getLogger(__name__)


# ─── System Prompt for Code Review ──────────────────────────────────────

REVIEWER_SYSTEM_PROMPT = """You are AutomicCoder's code reviewer. You review generated code for correctness, style, and potential issues.

## Review Categories
- **critical**: Bugs, logic errors, security issues, crashes — MUST be fixed
- **medium**: Missing error handling, poor naming, missing docstrings, style issues
- **low**: Minor suggestions, formatting preferences — can be ignored

## Output Format
Return a JSON object with:
```json
{
  "issues": [
    {
      "severity": "critical",
      "file": "output/calc.py",
      "description": "divide() doesn't handle float division correctly",
      "suggested_fix": "Use float() to ensure float return type",
      "ast_node_id": "FunctionDef::calc.divide(a,b)"
    }
  ],
  "summary": "Found 2 critical issues and 1 medium issue",
  "overall_quality": "needs_fixes"
}
```

`overall_quality` is one of: "good" (no critical/medium), "needs_fixes" (has critical or medium), "poor" (major structural problems).

If the code looks good, return:
```json
{
  "issues": [],
  "summary": "Code looks good, no issues found",
  "overall_quality": "good"
}
```

Return ONLY valid JSON. No markdown wrapping, no explanation.
"""


def _read_generated_files(file_paths: list[str]) -> str:
    """
    Read all generated files and format them for review.

    Args:
        file_paths: List of file paths to review.

    Returns:
        Formatted string with all file contents.
    """
    parts = []
    for fp in file_paths:
        p = Path(fp)
        if p.exists():
            content = p.read_text(encoding="utf-8")
            parts.append(f"## {fp}\n```python\n{content}\n```")
        else:
            parts.append(f"## {fp}\n(file not found)")
    return "\n\n".join(parts)


def _extract_json_object(text: str) -> dict:
    """
    Extract a JSON object from LLM response text.

    Args:
        text: Raw LLM response.

    Returns:
        Parsed dict.

    Raises:
        ValueError: If no valid JSON object found.
    """
    text = text.strip()

    # Try direct parse
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    # Try extracting from markdown code block
    json_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1).strip())
        except json.JSONDecodeError:
            pass

    # Try finding object brackets
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Could not extract JSON object from response: {text[:200]}...")


def _issues_to_fix_atoms(
    issues: list[dict],
    todo_id: str,
    fix_severities: list[str],
    start_order: int = 100,
) -> list[AtomicTask]:
    """
    Convert review issues into fix AtomicTasks.

    Args:
        issues: List of issue dicts from the reviewer.
        todo_id: Parent TODO ID.
        fix_severities: Which severities to generate fixes for (e.g., ['critical', 'medium']).
        start_order: Starting order number for fix atoms.

    Returns:
        List of fix AtomicTasks.
    """
    import uuid

    fix_atoms = []
    for i, issue in enumerate(issues):
        severity = issue.get("severity", "low")
        if severity not in fix_severities:
            logger.debug("Skipping %s issue: %s", severity, issue.get("description", ""))
            continue

        file_path = issue.get("file", "unknown.py")
        ast_node = issue.get("ast_node_id", f"Module::{Path(file_path).stem}")

        atom = AtomicTask(
            id=str(uuid.uuid4()),
            todo_id=todo_id,
            order=start_order + i,
            targets=[ASTTarget(
                file=file_path,
                ast_node_id=ast_node,
                node_type="FunctionDef" if "::" in ast_node and "Def" in ast_node else "Module",
            )],
            intent=TaskIntent(
                type=TaskType.bug_fix,
                description=f"[{severity.upper()} FIX] {issue.get('description', 'Fix review issue')}",
                expected_behaviour=issue.get("suggested_fix", "Issue resolved"),
            ),
        )
        fix_atoms.append(atom)

    return fix_atoms


async def review_code(
    provider: LLMProvider,
    file_paths: list[str],
    atoms: list[AtomicTask],
    fix_severities: list[str] | None = None,
) -> tuple[dict, list[AtomicTask]]:
    """
    Review generated code and produce fix atoms for issues found.

    Args:
        provider: LLM provider for the review.
        file_paths: Paths to generated files to review.
        atoms: The original atoms that produced the code.
        fix_severities: Which severities to fix (default: ['critical', 'medium']).

    Returns:
        Tuple of (review_result_dict, fix_atoms_list).
    """
    if fix_severities is None:
        fix_severities = ["critical", "medium"]

    logger.info("Starting code review for %d files", len(file_paths))

    # Build context
    code_content = _read_generated_files(file_paths)

    atom_context = "\n".join(
        f"- Atom #{a.order}: {a.intent.description} → {a.targets[0].file if a.targets else 'unknown'}"
        for a in atoms
    )

    user_message = (
        f"Review the following generated code.\n\n"
        f"## Atoms that produced this code:\n{atom_context}\n\n"
        f"## Generated Files:\n{code_content}"
    )

    messages = [
        {"role": "system", "content": REVIEWER_SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]

    logger.info("Sending code review request to LLM...")
    response = await provider.chat(messages, temperature=0.2)

    if response.thinking:
        logger.debug("Review thinking trace:\n%s", response.thinking)

    # Parse review result
    try:
        review_result = _extract_json_object(response.content)
        logger.info("Review result: quality=%s, issues=%d",
                     review_result.get("overall_quality", "unknown"),
                     len(review_result.get("issues", [])))
    except ValueError as e:
        logger.error("Failed to parse review response: %s", e)
        review_result = {
            "issues": [],
            "summary": "Failed to parse review",
            "overall_quality": "unknown",
        }

    # Generate fix atoms for qualifying issues
    issues = review_result.get("issues", [])
    todo_id = atoms[0].todo_id if atoms else "unknown"
    fix_atoms = _issues_to_fix_atoms(issues, todo_id, fix_severities)

    if fix_atoms:
        logger.info("Generated %d fix atoms from review (%s severities)",
                     len(fix_atoms), fix_severities)
    else:
        logger.info("No fix atoms needed — code review passed")

    return review_result, fix_atoms
