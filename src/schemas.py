"""
Core Pydantic schemas for AutomicCoder.

Built on the triplet system: When (order) / Who-Whom (targets) / What-Why (intent) / Verdict.
These schemas define the atomic task contract that the entire harness executes against.
"""

from pydantic import BaseModel, Field
from typing import Literal
from enum import Enum
import uuid


class TaskType(str, Enum):
    """Classification of atomic task intent."""
    spec = "spec"
    refactor = "refactor"
    bug_fix = "bug_fix"


class ASTTarget(BaseModel):
    """
    WHO/WHOM — Identifies the exact AST node to be modified.

    Uses AST-anchored scope for surgical precision:
    e.g. "FunctionDef::lexer.Tokenizer._handle_indent(self,line)"
    """
    file: str = Field(..., description="Relative file path, e.g. 'src/parser/lexer.py'")
    ast_node_id: str = Field(
        ...,
        description="Stable AST node identifier, e.g. 'FunctionDef::lexer.Tokenizer._handle_indent(self,line)'"
    )
    node_type: str = Field(..., description="AST node type: 'FunctionDef', 'ClassDef', 'Module', etc.")


class ASTFingerprint(BaseModel):
    """
    Semantic fingerprint for fuzzy AST node resolution.

    Stable across variable renames and minor rewrites — used when exact
    node ID resolution fails (e.g. after refactoring).
    """
    body_shape: list[str] = Field(
        default_factory=list,
        description="Sorted set of AST node types in the function/class body"
    )
    calls: list[str] = Field(
        default_factory=list,
        description="Sorted set of called attribute names"
    )
    returns: str | None = Field(
        default=None,
        description="Return type annotation string, if present"
    )
    arg_count: int = Field(default=0, description="Number of arguments (for functions)")


class TaskIntent(BaseModel):
    """
    WHAT/WHY — Describes the purpose and expected outcome of the atomic task.
    """
    type: TaskType = Field(..., description="Task classification: spec, refactor, or bug_fix")
    description: str = Field(..., description="What needs to be changed and why")
    expected_behaviour: str = Field(..., description="What the code should do after this change")


class AtomicTask(BaseModel):
    """
    The fundamental unit of work in AutomicCoder.

    Triplet schema:
    - WHEN: order (sequence index in the plan)
    - WHO/WHOM: targets (AST-anchored file + node references)
    - WHAT/WHY: intent (description + expected behaviour)
    - VERDICT: pass/fail/pending with optional reason
    """
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), description="Unique task identifier")
    todo_id: str = Field(..., description="Foreign key to parent TODO item")
    order: int = Field(..., description="WHEN — execution sequence index")
    targets: list[ASTTarget] = Field(..., description="WHO/WHOM — files and AST nodes to modify")
    intent: TaskIntent = Field(..., description="WHAT/WHY — task purpose and expected outcome")
    diff: str | None = Field(default=None, description="Generated unified diff string")
    verdict: Literal["pass", "fail", "pending"] = Field(
        default="pending",
        description="Task outcome: pass, fail, or pending"
    )
    verdict_reason: str | None = Field(
        default=None,
        description="Explanation for the verdict (especially on failure)"
    )
    # AST resolution healing fields
    resolved_ast_node_id: str | None = Field(
        default=None,
        description="Healed AST node ID after fuzzy resolution"
    )
    resolution_confidence: float = Field(
        default=1.0,
        description="Confidence score from AST node resolution (1.0 = exact match)"
    )
    resolution_strategy: str = Field(
        default="exact",
        description="Resolution method used: 'exact', 'fuzzy_sig', 'fuzzy_semantic', 'failed'"
    )


class TaskPlan(BaseModel):
    """
    A complete plan consisting of ordered atomic tasks for a single TODO item.
    """
    session_id: str = Field(..., description="Session that generated this plan")
    todo_id: str = Field(..., description="The TODO item this plan addresses")
    atoms: list[AtomicTask] = Field(
        default_factory=list,
        description="Ordered list of atomic tasks to execute"
    )


class SessionResult(BaseModel):
    """
    Summary of a coding session's outcome.
    """
    session_id: str = Field(..., description="Unique session identifier")
    status: Literal["success", "partial", "failed"] = Field(
        ...,
        description="Overall session outcome"
    )
    atoms_passed: int = Field(default=0, description="Number of atoms with verdict=pass")
    atoms_failed: int = Field(default=0, description="Number of atoms with verdict=fail")
    commit_sha: str | None = Field(default=None, description="Git commit SHA if committed")
    log_path: str = Field(..., description="Path to the session log file")
