# AutomicCoder — Development Guidance

## Current State (Updated: 2026-03-16)

### What's Been Built ✅

1. **Foundation Layer** (COMPLETE)
   - `src/schemas.py` — Pydantic models with 3-tier atom taxonomy (LLM/system/gate)
   - `src/db.py` — Async SQLite: TODOs, Plans, Tasks, AtomicTasks, Sessions, Escalations
   - `src/config.py` — Config loader with refinement_limits, atom_tail, director, json_store sections
   - `config.json` — Full configuration with all new sections

2. **3-Tier JSON Refinement Ladder** (NEW — COMPLETE)
   - `src/json_store.py` — CRUD for plan/task/atomic JSON files with archival
   - `src/refinement.py` — RefinementEngine: R1(Scope) → R2(Expand) → R3(Atomize)
   - `src/escalation.py` — EscalationLadder: limit enforcement + TODO.md writeback
   - `plans/` — Refinement Level 1 JSON outputs
   - `tasks/` — Refinement Level 2 JSON outputs
   - `atoms/` — Refinement Level 3 JSON outputs (execution-ready)
   - `archive/` — Completed/archived JSON files

3. **Atom Execution Engine** (NEW — COMPLETE)
   - `src/executor.py` — AtomExecutor: dispatches atoms by kind (LLM/system/gate)
   - `src/system_atoms.py` — SystemAtomRegistry: 10 deterministic actions (git, MD, DB)
   - `src/gate_atoms.py` — GateHandler: approval, smoke_test, review, escalation gates
   - Auto-injected tail atoms (configurable via atom_tail config)

4. **DirectorAgent** (NEW — COMPLETE)
   - `src/director.py` — Autonomous TODO.md manager (propose/apply modes)
   - `Director/DirectorAgent.md` — Long-term strategy document
   - CLI: `automic director propose` / `automic director apply`

5. **LLM Providers**
   - `src/providers/base.py` — LLMProvider ABC + LLMResponse
   - `src/providers/openai_compat.py` — MiniMax M2.5 provider
   - `src/planner.py` — TODO.md reader → LLM → scope/atomize
   - `src/coder.py` — Per-atom code generation + file writing
   - `src/reviewer.py` — LLM code review with severity filter
   - `src/smoke.py` — Smoke test runner + Python syntax verify

6. **Display & CLI**
   - `src/display/panels.py` — ASCII banner, Rich panels, tables
   - `src/display/prompts.py` — Interactive numbered menu system
   - `src/logger.py` — File + console logging with rotation
   - `src/main.py` — Typer CLI with 3-tier refinement menu + director commands

### Architecture Overview

```
MD (Brain / Constitution)
  ├── TODO.md                — Raw intent and backlog
  ├── Direction.md           — How to scope and prioritize
  ├── DevelopmentGuidance.md — How to refine and expand
  ├── AutomicTaskTemplate.md — Canonical atom schema + examples
  └── DirectorAgent.md       — Long-term strategy for CI/CD agent

JSON (Dynamic Working Memory)
  ├── plans/plan_{name}.json   — R1 output: scoped plans
  ├── tasks/task_{name}.json   — R2 output: concrete tasks
  └── atoms/atomic_{name}.json — R3 output: execution-ready atoms
                                  (LLM + gate + system tail atoms)

DB (Crystallized History)
  └── db/tasks.db — TODOs, Plans, Tasks, AtomicTasks, Sessions, Escalations

Invariant:
  MD  = "how to think"
  JSON = "what we intend to do this cycle"
  DB  = "what we actually did"
  JSON is always re-derivable from MD + DB
```

### Atom Taxonomy

| Kind | Executor | Trust | Order Range | Examples |
|------|----------|-------|-------------|----------|
| `llm` | coder.py via LLM provider | LOW — must verify | 1–49 | Code gen, refactor, fix |
| `gate` | gate_atoms.py | CONDITIONAL | 90–99 | smoke_test, review, approval, escalation |
| `system` | system_atoms.py | HIGH — your code | 100+ | git_commit, crystallize_to_db, update_todo |

Fix atoms from review gates: order 50–59.

### Escalation Ladder

```
R1 tries plan #4 → check max_plans_per_todo(3) → ESCALATE to TODO.md
R2 tries task #4 → check max_tasks_per_plan(3) → ESCALATE to plan level
R3 tries atom #21 → check max_atoms_per_task(20) → ESCALATE to task level
Fix cycle #3 → check max_fix_depth(2) → ESCALATE to TODO.md
```

### System Atom Registry

| Action | Description |
|--------|-------------|
| `git_commit` | Stage + commit with template message |
| `git_push` | Push to remote |
| `git_branch_create` | Create and checkout new branch |
| `git_branch_cleanup` | Delete working branch |
| `update_md` | Write/append to MD file |
| `update_todo_status` | Mark TODO done/failed in TODO.md |
| `run_smoke_tests` | Execute test command |
| `archive_json` | Move JSON to archive/ |
| `crystallize_to_db` | Write JSON data to DB |
| `escalate_to_todo` | Write escalation to TODO.md |

### What's Remaining 🔲

#### Iteration — Provider Expansion
- [ ] `src/providers/anthropic.py` — Anthropic SDK provider for Claude
- [ ] Streaming support for both providers
- [ ] Provider-specific thinking trace extraction

#### Iteration — Advanced Features
- [ ] libcst integration for surgical AST-based code edits
- [ ] AST Node Resolver (3-layer: exact → fuzzy structural → semantic fingerprint)
- [ ] Log cycling improvements
- [ ] DSPy prompt optimization

#### Iteration — Self-Bootstrap
- [ ] Use AutomicCoder to build its own remaining features
- [ ] Pydantic AI integration for finetuned model
- [ ] Dataset collection from sessions

## File Organization
- `src/` — All source code
- `Director/` — Planning documents (Direction, Guidance, References, Tasks, DirectorAgent)
- `plans/` — Refinement Level 1 JSON outputs
- `tasks/` — Refinement Level 2 JSON outputs
- `atoms/` — Refinement Level 3 JSON outputs
- `archive/` — Archived JSON files
- `output/` — Generated code output (for POC testing)
- `db/` — SQLite database
- `logs/` — Session logs

## Coding Standards
- Python 3.11+ with type hints everywhere
- Docstrings on all public functions/classes
- `logging` module (not print statements)
- Async for I/O operations (aiosqlite, future: async LLM calls)
- Pydantic for all data validation
- SOLID principles throughout

## Patterns in Use

### Triplet Schema — Exact JSON Format

```json
[
  {
    "order": 1,
    "targets": [
      {
        "file": "relative/path/to/file.py",
        "ast_node_id": "FunctionDef::module_name.ClassName.method_name(self,arg1,arg2)",
        "node_type": "FunctionDef"
      }
    ],
    "intent": {
      "type": "spec",
      "description": "Human-readable description of what to create or change",
      "expected_behaviour": "What the code should do after this change, with examples"
    }
  }
]
```

### Provider Pattern
- All providers implement `LLMProvider` ABC with async `chat()` method
- Returns `LLMResponse(content, thinking, tool_calls, raw)`
- MiniMax M2.5 uses `reasoning_split=True` to separate thinking
- API keys loaded from environment variables (sourced from `llm.env`)

### Logging Pattern
- File log (`logs/current.log`) is **always verbose**
- Console display is gated by `--verbose`
- This ensures debugging data is always available
