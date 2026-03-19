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

Run / Session Storage (Cline-style flat-file per run):
  - RunManifest: run_manifest.json — zone, status, atom list, interrupts, zone history
  - AtomLogEntry: atom_log.json   — streaming event log (start/complete/thinking/gate/zone)
  - LLMTurn: llm_history.json    — raw LLM turn-by-turn messages for resume

Project Registry (~/.automicoder/projects.json):
  - ProjectEntry: one registered project (cwd, git, tools, last commit)
  - ProjectSnapshot: injected into every LLM atom call (environmentDetails equivalent)
  - DirtyFile: a file edited by user after LLM last read it
"""

from pydantic import BaseModel, Field
from typing import Literal, Any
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


# ═══════════════════════════════════════════════════════════════════════
# RUN STORAGE MODELS  (Cline-style flat-file per run)
# ═══════════════════════════════════════════════════════════════════════

class Zone(str, Enum):
    """
    The 3-zone execution model.

    blue  = Scope   — TODO → structured plan (R1)
    green = Expand  — Plan → atom sequence  (R2)
    red   = Atomize — Execute atoms         (R3 + executor)
    """
    blue = "blue"
    green = "green"
    red = "red"


class RunStatus(str, Enum):
    """Top-level lifecycle status for a run."""
    running = "running"
    paused_at_gate = "paused_at_gate"
    paused_at_interrupt = "paused_at_interrupt"
    completed = "completed"
    failed = "failed"
    archived = "archived"


class ZoneHistory(BaseModel):
    """
    Records a single zone entry/exit event.

    A run accumulates one ZoneHistory entry each time it enters a new zone.
    Zone re-entries (e.g. interrupt → back to blue) create new entries.
    """
    zone: Zone = Field(..., description="Which zone was entered")
    entered_at: float = Field(..., description="Unix timestamp (ms) when zone was entered")
    exited_at: float | None = Field(default=None, description="Unix timestamp (ms) when zone was exited")
    exit_reason: str | None = Field(
        default=None,
        description="Why zone was exited: user_approved_plan | user_approved_atoms | "
                    "execution_complete | interrupt | gate_failed"
    )


class InterruptRecord(BaseModel):
    """
    Records a single user interrupt event during a run.

    severity determines which zone is re-entered:
      patch_atom   → stay in red, patch current atom and continue
      replan_atoms → re-enter green, re-expand affected plan items
      replan_scope → re-enter blue, full re-scope with history as context
    """
    id: str = Field(default_factory=lambda: f"int_{uuid.uuid4().hex[:8]}")
    ts: float = Field(..., description="Unix timestamp (ms) of interrupt")
    triggered_at_atom: str | None = Field(default=None, description="Atom ID that was running when interrupted")
    message: str = Field(..., description="User's interrupt message")
    severity: Literal["patch_atom", "replan_atoms", "replan_scope"] = Field(
        ..., description="How deep the interrupt re-enters the zone pipeline"
    )
    re_entered_zone: Zone | None = Field(default=None, description="Zone re-entered due to this interrupt")
    resolved_at: float | None = Field(default=None, description="Unix timestamp (ms) when interrupt was resolved")


class AtomRunRecord(BaseModel):
    """
    Per-atom execution record stored inside RunManifest.

    Tracks status, decision, timing, and checkpoint hash for each atom.
    This is the run-level view; the AtomicFile still holds the full AtomicTask.
    """
    id: str = Field(..., description="Atom ID (matches AtomicTask.id)")
    order: int = Field(..., description="Execution order")
    kind: AtomKind = Field(..., description="llm | system | gate")
    name: str = Field(default="", description="Human-readable atom name/description")
    status: Literal["pending", "running", "approved", "rejected", "skipped", "failed"] = Field(
        default="pending"
    )
    decision: Literal["approve", "reject", "escalate"] | None = Field(
        default=None, description="Gate decision (gate atoms only)"
    )
    decision_note: str | None = Field(default=None, description="Optional note attached to gate decision")
    decided_by: Literal["user", "auto", "cicd"] | None = Field(default=None)
    started_at: float | None = Field(default=None, description="Unix timestamp (ms)")
    completed_at: float | None = Field(default=None, description="Unix timestamp (ms)")
    checkpoint_hash: str | None = Field(
        default=None,
        description="Git commit hash after this atom completed (for replay/recreate)"
    )


class RunManifest(BaseModel):
    """
    Top-level run state — written to runs/{run_id}/run_manifest.json.

    The RunManifest is the authoritative source for:
      - Which zone the run is currently in
      - All atom statuses and decisions
      - Zone traversal history
      - All interrupts (with re-entry info)
      - Starred / archived flags

    SQLite also stores a lightweight mirror of this for fast list queries.
    The JSON file is the ground truth for replay and recreate.
    """
    run_id: str = Field(default_factory=lambda: f"run_{uuid.uuid4().hex[:8]}")
    session_id: str = Field(..., description="Parent SQLite session ID")
    project_id: str | None = Field(default=None, description="Registered project this run belongs to")
    todo_text: str = Field(default="", description="The original TODO / task description")

    # ─── Zone state ─────────────────────────────────────────────────
    current_zone: Zone = Field(default=Zone.blue)
    status: RunStatus = Field(default=RunStatus.running)
    zone_history: list[ZoneHistory] = Field(default_factory=list)
    interrupts: list[InterruptRecord] = Field(default_factory=list)

    # ─── Atom sequence ───────────────────────────────────────────────
    atoms: list[AtomRunRecord] = Field(default_factory=list)
    total_atoms: int = Field(default=0)
    completed_atoms: int = Field(default=0)
    paused_at_atom: str | None = Field(default=None, description="Atom ID where run is paused")

    # ─── Linked artifacts ────────────────────────────────────────────
    plan_id: str | None = Field(default=None, description="PlanFile ID (R1)")
    task_id: str | None = Field(default=None, description="TaskFile ID (R2)")
    atomic_file_id: str | None = Field(default=None, description="AtomicFile ID (R3)")

    # ─── Metrics ────────────────────────────────────────────────────
    model: str = Field(default="", description="LLM model used")
    provider: str = Field(default="", description="LLM provider used")
    cost_usd: float = Field(default=0.0)
    tokens_in: int = Field(default=0)
    tokens_out: int = Field(default=0)
    workspace_snapshot: str | None = Field(
        default=None, description="Git hash at run start (for checkout-based recreate)"
    )

    # ─── Bookmarking ─────────────────────────────────────────────────
    starred: bool = Field(default=False, description="User-starred run (floats to top in history)")
    notes: str = Field(default="", description="User notes attached to this run")

    # ─── Timestamps ─────────────────────────────────────────────────
    created_at: float = Field(default_factory=lambda: __import__("time").time() * 1000)
    updated_at: float = Field(default_factory=lambda: __import__("time").time() * 1000)


class AtomLogEntry(BaseModel):
    """
    A single event in the streaming atom log — written to runs/{run_id}/atom_log.json.

    Each entry is appended (never overwritten) as the run progresses.
    The web SSE stream reads these entries in order to render the center panel.

    Event types mirror Cline's ui_messages.json but are typed for our atom model:
      atom_start      — atom began executing
      atom_complete   — atom finished (includes verdict)
      thinking        — LLM reasoning trace (partial or final)
      log             — general info/warn/error log line
      tool_call       — system atom executing a registered action
      tool_result     — result of a system atom
      file_edit       — LLM atom generated a diff for a file
      gate_raised     — gate atom needs decision
      gate_decision   — user/auto decision recorded
      zone_transition — run moved to a new zone
      interrupt       — user interrupt received
    """
    ts: float = Field(default_factory=lambda: __import__("time").time() * 1000)
    event_type: Literal[
        "atom_start", "atom_complete", "thinking", "log",
        "tool_call", "tool_result", "file_edit",
        "gate_raised", "gate_decision",
        "zone_transition", "interrupt",
    ] = Field(..., description="Event type — drives HTML rendering in the center panel")
    atom_id: str | None = Field(default=None, description="Atom this event belongs to")
    atom_kind: AtomKind | None = Field(default=None)

    # ─── Type-specific payloads ──────────────────────────────────────
    text: str | None = Field(default=None, description="Log text / thinking trace / tool output")
    level: Literal["info", "warn", "error", "success"] | None = Field(default=None)
    partial: bool = Field(default=False, description="True for streaming thinking chunks")
    result_summary: str | None = Field(default=None, description="atom_complete: short result summary")
    checkpoint_hash: str | None = Field(default=None, description="atom_complete: git hash after atom")
    file_path: str | None = Field(default=None, description="file_edit: which file was edited")
    diff_lines_added: int | None = Field(default=None, description="file_edit: +N lines")
    diff_preview: str | None = Field(default=None, description="file_edit: first ~10 lines of diff")
    gate_options: list[str] | None = Field(default=None, description="gate_raised: available decisions")
    gate_context: str | None = Field(default=None, description="gate_raised: context for decision")
    decision: str | None = Field(default=None, description="gate_decision: the decision taken")
    decided_by: str | None = Field(default=None, description="gate_decision: user|auto|cicd")
    zone: Zone | None = Field(default=None, description="zone_transition: the new zone")
    zone_reason: str | None = Field(default=None, description="zone_transition: why we moved")
    interrupt_severity: str | None = Field(default=None, description="interrupt: patch|replan_atoms|replan_scope")
    command: str | None = Field(default=None, description="tool_call: the command/action being run")
    name: str | None = Field(default=None, description="atom name for atom_start/complete")


class LLMTurn(BaseModel):
    """
    A single LLM conversation turn — stored in runs/{run_id}/llm_history.json.

    Mirrors Cline's api_conversation_history.json exactly.
    Used for resuming a run without re-calling the LLM for completed atoms.
    """
    role: Literal["user", "assistant"] = Field(..., description="Turn role")
    atom_id: str | None = Field(default=None, description="Which atom generated this turn")
    content: Any = Field(..., description="Message content (str or list of content blocks)")
    ts: float = Field(default_factory=lambda: __import__("time").time() * 1000)


# ═══════════════════════════════════════════════════════════════════════
# PROJECT REGISTRY MODELS  (~/.automicoder/projects.json)
# ═══════════════════════════════════════════════════════════════════════

class DirtyFile(BaseModel):
    """
    A file that was edited by the user after the LLM last read it.

    The executor checks this before every LLM atom: if any target file is dirty,
    it re-reads it first so the LLM never works from a stale cached version.

    This is the equivalent of Cline's recordState: 'stale'.
    """
    path: str = Field(..., description="Relative path from project cwd")
    state: Literal["active", "stale"] = Field(default="active")
    last_read_by_llm: float | None = Field(
        default=None, description="Unix timestamp (ms) when LLM last read this file"
    )
    last_edited_by_coder: float | None = Field(
        default=None, description="Unix timestamp (ms) when AutomicCoder last wrote this file"
    )
    last_edited_by_user: float | None = Field(
        default=None, description="Unix timestamp (ms) when user last edited this file"
    )


class ProjectEntry(BaseModel):
    """
    A registered project in ~/.automicoder/projects.json.

    Each project is uniquely identified by its cwd path.
    Re-registering a project updates its metadata (commit, tools) in place.
    """
    project_id: str = Field(
        default_factory=lambda: f"proj_{uuid.uuid4().hex[:8]}",
        description="Stable ID — never changes after first registration"
    )
    name: str = Field(..., description="Display name (usually the directory basename)")
    cwd: str = Field(..., description="Absolute path to project root")
    git_remote: str | None = Field(default=None, description="Primary git remote URL")
    primary_branch: str = Field(default="main", description="Main git branch")
    tech_stack: list[str] = Field(
        default_factory=list,
        description="Detected tech stack (nextjs, python, fastapi, etc.)"
    )
    detected_tools: list[str] = Field(
        default_factory=list,
        description="CLI tools detected in the project environment"
    )
    last_seen_commit: str | None = Field(
        default=None, description="git rev-parse HEAD at last project switch"
    )
    last_opened: float = Field(
        default_factory=lambda: __import__("time").time() * 1000,
        description="Unix timestamp (ms) of last project switch"
    )
    env_file: str | None = Field(default=None, description="Primary env file (.env, .env.local, etc.)")
    run_count: int = Field(default=0, description="Total runs executed against this project")


class ProjectSnapshot(BaseModel):
    """
    A point-in-time snapshot of a project — injected into every LLM atom call.

    This is the AutomicCoder equivalent of Cline's environmentDetails block.
    It ensures the LLM always has accurate context about the current workspace state.

    Injected as a system-level prefix before every LLM atom prompt:
      - file_tree: full recursive file list (respecting .gitignore)
      - dirty_files: files the user edited since LLM last read them
      - git_commit_current: HEAD at time of injection (may differ from run_start)
    """
    project_id: str = Field(..., description="Parent ProjectEntry ID")
    cwd: str = Field(..., description="Absolute project root path")
    git_commit_at_run_start: str | None = Field(
        default=None, description="git HEAD when the run started"
    )
    git_commit_current: str | None = Field(
        default=None, description="git HEAD at time of this snapshot"
    )
    branch: str | None = Field(default=None, description="Current git branch")
    file_tree: list[str] = Field(
        default_factory=list,
        description="Recursive flat file list relative to cwd (gitignore-aware)"
    )
    open_files: list[str] = Field(
        default_factory=list,
        description="Files currently open in the editor (best-effort)"
    )
    dirty_files: list[DirtyFile] = Field(
        default_factory=list,
        description="Files edited by user after LLM last read them — must be re-read"
    )
    detected_tools: list[str] = Field(default_factory=list)
    snapshotted_at: float = Field(
        default_factory=lambda: __import__("time").time() * 1000
    )
