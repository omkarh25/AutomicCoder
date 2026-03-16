"""
Core Pydantic schemas for AutomicCoder.

Built on the triplet system: When (order) / Who-Whom (targets) / What-Why (intent) / Verdict.

Atom Taxonomy:
  - LLM atoms: Require LLM call (code gen, refactor, fix). Trust: LOW — must be verified.
  - System atoms: Deterministic Python (git, file ops). Trust: HIGH — your code.
  - Gate atoms: Decision points (approval, smoke test, review, escalation). Trust: CONDITIONAL.

3-Tier JSON Refinement Ladder:
  - PlanFile (R1): TODO.md + Direction.md → scoped plan
  - TaskFile (R2): Plan + DevelopmentGuidance.md → concrete tasks
  - AtomicFile (R3): Task + AutomicTaskTemplate.md → execution-ready atoms
"""

from pydantic import BaseModel, Field
from typing import Literal
from enum import Enum
import uuid


# ─── Enums ──────────────────────────────────────────────────────────────

class TaskType(str, Enum):
    """Classification of atomic task intent."""
    spec = "spec"
    refactor = "refactor"
    bug_fix = "bug_fix"


class AtomKind(str, Enum):
    """
    Which executor handles this atom.

    - llm: LLM provider generates code/diff. Must be verified.
    - system: Deterministic Python function. No LLM involved.
    - gate: Control flow decision point (approval, test, review, escalation).
    """
    llm = "llm"
    system = "system"
    gate = "gate"


class RefinementLevel(int, Enum):
    """Which tier of the refinement ladder produced this artifact."""
    plan = 1
    task = 2
    atomic = 3


class PlanStatus(str, Enum):
    """Lifecycle status for plans, tasks, and atomic files."""
    active = "active"
    completed = "completed"
    failed = "failed"
    escalated = "escalated"
    archived = "archived"


# ─── Triplet Schema Components ─────────────────────────────────────────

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

    Only used for kind='llm' atoms.
    """
    type: TaskType = Field(..., description="Task classification: spec, refactor, or bug_fix")
    description: str = Field(..., description="What needs to be changed and why")
    expected_behaviour: str = Field(..., description="What the code should do after this change")


# ─── System & Gate Action Models ────────────────────────────────────────

class SystemAction(BaseModel):
    """
    Deterministic action executed by Python code. No LLM involved.

    The `action` field must match a registered handler in SystemAtomRegistry.
    If it doesn't match, execution fails hard — never falls back to LLM.

    Registered actions:
      git_commit, git_push, git_branch_create, git_branch_cleanup,
      update_md, update_todo_status, run_smoke_tests, archive_json,
      crystallize_to_db, escalate_to_todo
    """
    action: str = Field(..., description="Registry key, e.g. 'git_commit'")
    params: dict = Field(default_factory=dict, description="Action-specific parameters")


class GateAction(BaseModel):
    """
    Control flow decision point. May pause for human input or auto-resolve.

    Gate types:
      - approval: Pause for human Y/N (CI/CD: auto-approve)
      - smoke_test: Run tests, pass/fail gates next atom
      - review: LLM code review (hybrid: LLM + gate)
      - escalation: Check if limits exceeded, escalate if so
    """
    gate_type: str = Field(..., description="One of: approval, smoke_test, review, escalation")
    params: dict = Field(default_factory=dict, description="Gate-specific configuration")


# ─── The Atomic Task — Building Block of Everything ─────────────────────

class AtomicTask(BaseModel):
    """
    The fundamental unit of work in AutomicCoder.

    Three kinds, one schema:
      - kind='llm': Uses targets + intent. LLM generates diff.
      - kind='system': Uses system_action. Deterministic Python.
      - kind='gate': Uses gate_action. Decision point.

    Triplet schema (for LLM atoms):
      - WHEN: order (sequence index in the plan)
      - WHO/WHOM: targets (AST-anchored file + node references)
      - WHAT/WHY: intent (description + expected behaviour)
      - VERDICT: pass/fail/pending/skipped with optional reason

    Order convention:
      1–49:  LLM coding atoms
      50–59: Fix atoms (from review cycle)
      90–99: Gate atoms (smoke test, review, approval)
      100+:  System atoms (commit, push, crystallize, cleanup)
    """
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), description="Unique task identifier")
    order: int = Field(..., description="WHEN — execution sequence index")
    kind: AtomKind = Field(default=AtomKind.llm, description="Which executor handles this atom")

    # ─── WHO/WHOM — only for kind='llm' ────────────────────────────
    targets: list[ASTTarget] = Field(
        default_factory=list,
        description="WHO/WHOM — files and AST nodes to modify (LLM atoms only)"
    )

    # ─── WHAT/WHY — only for kind='llm' ────────────────────────────
    intent: TaskIntent | None = Field(
        default=None,
        description="WHAT/WHY — task purpose and expected outcome (LLM atoms only)"
    )

    # ─── System action — only for kind='system' ────────────────────
    system_action: SystemAction | None = Field(
        default=None,
        description="Deterministic action to execute (system atoms only)"
    )

    # ─── Gate action — only for kind='gate' ─────────────────────────
    gate_action: GateAction | None = Field(
        default=None,
        description="Decision point configuration (gate atoms only)"
    )

    # ─── Results (all kinds) ────────────────────────────────────────
    diff: str | None = Field(default=None, description="Generated unified diff or code content")
    verdict: Literal["pass", "fail", "pending", "skipped"] = Field(
        default="pending",
        description="Task outcome: pass, fail, pending, or skipped"
    )
    verdict_reason: str | None = Field(
        default=None,
        description="Explanation for the verdict (especially on failure)"
    )

    # ─── Lineage — traceability through the refinement ladder ──────
    from_plan_id: str | None = Field(
        default=None, description="Plan JSON that spawned this atom"
    )
    from_task_id: str | None = Field(
        default=None, description="Task JSON that spawned this atom"
    )
    parent_todo_ref: str | None = Field(
        default=None, description="Original TODO text reference"
    )

    # ─── AST resolution healing fields ──────────────────────────────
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


# ─── 3-Tier JSON File Models ───────────────────────────────────────────

class PlanItem(BaseModel):
    """A single scoped item within a plan."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kind: str = Field(default="feature", description="feature, refactor, bug_fix, meta")
    summary: str = Field(..., description="What this item covers")
    files: list[str] = Field(default_factory=list, description="Files affected")
    priority: str = Field(default="medium", description="high, medium, low")
    scope: str = Field(default="", description="Detailed scope description")
    todo_ref: str = Field(default="", description="Original TODO text this addresses")


class PlanFile(BaseModel):
    """
    Refinement Level 1 output: Scoped plan from TODO.md + Direction.md.

    Written to plans/plan_{name}.json immediately after R1 approval.
    Max `max_plans_per_todo` plans per TODO item (configurable).
    """
    id: str = Field(default_factory=lambda: f"plan_{uuid.uuid4().hex[:12]}")
    from_todo_ref: str = Field(..., description="Original TODO text")
    from_todo_hash: str = Field(default="", description="SHA256 of TODO text for dedup")
    title: str = Field(..., description="Short title for this plan")
    refinement_level: int = Field(default=1, description="Always 1 for plans")
    direction_snapshot: str = Field(default="", description="Hash of Direction.md at creation time")
    scope_summary: str = Field(default="", description="2-3 sentence summary")
    approach: str = Field(default="", description="High-level approach")
    files_affected: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    estimated_atoms: int = Field(default=0)
    items: list[PlanItem] = Field(default_factory=list)
    status: PlanStatus = Field(default=PlanStatus.active)
    child_task_ids: list[str] = Field(default_factory=list, description="Task JSONs spawned from this plan")
    escalation_count: int = Field(default=0, description="How many times refinement was attempted")
    created_at: str = Field(default="")
    updated_at: str = Field(default="")


class TaskEntry(BaseModel):
    """A single concrete task within a task file."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    summary: str = Field(..., description="What this task does")
    files: list[str] = Field(default_factory=list, description="Files involved")
    notes: str = Field(default="", description="Implementation notes")
    ast_targets: list[ASTTarget] = Field(default_factory=list, description="Pre-identified AST targets")


class TaskFile(BaseModel):
    """
    Refinement Level 2 output: Concrete tasks from Plan + DevelopmentGuidance.md.

    Written to tasks/task_{name}.json immediately after R2 approval.
    Max `max_tasks_per_plan` task files per plan (configurable).
    """
    id: str = Field(default_factory=lambda: f"task_{uuid.uuid4().hex[:12]}")
    from_plan_id: str = Field(..., description="Parent plan ID")
    from_plan_item_id: str = Field(default="", description="Specific plan item this addresses")
    refinement_level: int = Field(default=2, description="Always 2 for tasks")
    guidance_snapshot: str = Field(default="", description="Hash of DevelopmentGuidance.md at creation time")
    summary: str = Field(default="", description="Overall task summary")
    tasks: list[TaskEntry] = Field(default_factory=list)
    status: PlanStatus = Field(default=PlanStatus.active)
    child_atomic_ids: list[str] = Field(default_factory=list, description="Atomic JSONs spawned from this task")
    escalation_count: int = Field(default=0)
    created_at: str = Field(default="")
    updated_at: str = Field(default="")


class AtomicFile(BaseModel):
    """
    Refinement Level 3 output: Execution-ready atoms from Task + AutomicTaskTemplate.md.

    Written to atoms/atomic_{name}.json immediately after R3 generation.
    Contains LLM atoms + auto-injected system/gate tail atoms.
    """
    id: str = Field(default_factory=lambda: f"atomic_{uuid.uuid4().hex[:12]}")
    from_task_id: str = Field(..., description="Parent task ID")
    refinement_level: int = Field(default=3, description="Always 3 for atomic files")
    template_snapshot: str = Field(default="", description="Hash of AutomicTaskTemplate.md at creation time")
    atoms: list[AtomicTask] = Field(default_factory=list)
    status: PlanStatus = Field(default=PlanStatus.active)
    created_at: str = Field(default="")
    updated_at: str = Field(default="")


# ─── Legacy Compatibility Models ────────────────────────────────────────

class TaskPlan(BaseModel):
    """
    A complete plan consisting of ordered atomic tasks for a single TODO item.

    Legacy model preserved for backward compatibility with existing planner/coder.
    New code should use PlanFile → TaskFile → AtomicFile pipeline.
    """
    session_id: str = Field(..., description="Session that generated this plan")
    todo_id: str = Field(..., description="The TODO item this plan addresses")
    atoms: list[AtomicTask] = Field(
        default_factory=list,
        description="Ordered list of atomic tasks to execute"
    )


class SessionResult(BaseModel):
    """Summary of a coding session's outcome."""
    session_id: str = Field(..., description="Unique session identifier")
    status: Literal["success", "partial", "failed"] = Field(
        ...,
        description="Overall session outcome"
    )
    atoms_passed: int = Field(default=0, description="Number of atoms with verdict=pass")
    atoms_failed: int = Field(default=0, description="Number of atoms with verdict=fail")
    commit_sha: str | None = Field(default=None, description="Git commit SHA if committed")
    log_path: str = Field(..., description="Path to the session log file")
