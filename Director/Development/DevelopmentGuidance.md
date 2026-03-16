# AutomicCoder — Development Guidance

## Current State (Updated: 2026-03-16)

### What's Been Built ✅
1. **Foundation Layer** (Atom 1 — COMPLETE)
   - `src/schemas.py` — Pydantic models: AtomicTask, TaskPlan, SessionResult, ASTTarget, TaskIntent, ASTFingerprint
   - `src/db.py` — Async SQLite layer with aiosqlite: TODOs, AtomicTasks, Sessions tables
   - `src/config.py` — Config loader from config.json with typed dataclasses
   - `config.json` — Full configuration with provider, git, smoke test, review settings

2. **POC v0.1** (IN PROGRESS)
   - `src/providers/base.py` — LLMProvider ABC + LLMResponse
   - `src/providers/openai_compat.py` — MiniMax M2.5 provider
   - `src/display/panels.py` — ASCII banner, Rich panels for atoms/diffs
   - `src/display/prompts.py` — Interactive numbered menu system
   - `src/logger.py` — Basic file logger
   - `src/planner.py` — TODO.md reader → LLM → AtomicTask list
   - `src/coder.py` — Per-atom code generation + file writing
   - `src/main.py` — Typer CLI with interactive menu

### What's Remaining 🔲

#### Iteration 2 — Provider Expansion
- [ ] `src/providers/anthropic.py` — Anthropic SDK provider for Claude
- [ ] Streaming support for both providers
- [ ] Provider-specific thinking trace extraction

#### Iteration 3 — Smoke Tests + Code Review
- [ ] `src/smoke.py` — Configurable smoke test runner (pytest, shell commands)
- [ ] `src/reviewer.py` — LLM code review with severity filter (critical/medium)
- [ ] Fix cycle logic (max_fix_cycles from config)

#### Iteration 4 — Git Operations
- [ ] `src/git_ops.py` — Branch, commit, push, PR policies
- [ ] CI/CD mode auto-branch with `automic/` prefix
- [ ] Commit message templating from config

#### Iteration 5 — Advanced Features
- [ ] libcst integration for surgical AST-based code edits
- [ ] AST Node Resolver (3-layer: exact → fuzzy structural → semantic fingerprint)
- [ ] Log cycling (year/month/week/consolidated.log)
- [ ] TODO.md auto-marking (mark tasks done after successful coding)
- [ ] DevelopmentGuidance.md auto-update after sessions

#### Iteration 6 — Self-Bootstrap
- [ ] Use AutomicCoder to build its own remaining features
- [ ] Add DSPy prompt optimization once enough session data exists
- [ ] Pydantic AI integration for finetuned model

## Architecture Patterns

### Triplet Schema
Every atomic task follows: WHEN (order) / WHO (AST target) / WHAT (intent) / VERDICT
```json
{
  "order": 1,
  "targets": [{"file": "path.py", "ast_node_id": "FunctionDef::module.func()", "node_type": "FunctionDef"}],
  "intent": {"type": "spec", "description": "...", "expected_behaviour": "..."},
  "verdict": "pending"
}
```

### File Organization
- `src/` — All source code (flat, no nested automicoder/ package)
- `Director/` — Planning documents (Direction, Guidance, References, Tasks)
- `output/` — Generated code output (for POC testing)
- `db/` — SQLite database
- `logs/` — Session logs

### Coding Standards
- Python 3.11+ with type hints everywhere
- Docstrings on all public functions/classes
- `logging` module (not print statements)
- Async for I/O operations (aiosqlite, future: async LLM calls)
- Pydantic for all data validation
- SOLID principles throughout

## Patterns in Use

### Triplet Schema — Exact JSON Format

The planner LLM MUST output atomic tasks in this exact JSON array format. This is the contract between the planner and the coder:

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

**Field rules:**
- `order`: integer, 1-indexed, dependencies come first
- `targets[].file`: relative to project root, e.g. `output/calc.py`
- `targets[].ast_node_id`: format is `NodeType::qualified.path(args)` — use `Module::name` for new files
- `targets[].node_type`: one of `Module`, `ClassDef`, `FunctionDef`, `AsyncFunctionDef`
- `intent.type`: one of `spec` (new code), `refactor` (restructure), `bug_fix` (fix broken)
- `intent.description`: what needs to change and why
- `intent.expected_behaviour`: testable outcome with concrete examples

### Logging Pattern
- File log (`logs/current.log`) is **always verbose** — captures all thinking traces, tool calls, LLM responses regardless of `--verbose` CLI flag
- Console display is gated by `--verbose` — only shows DEBUG output when explicitly requested
- This ensures debugging data is always available in the log file for post-mortem analysis

### Provider Pattern
- All providers implement `LLMProvider` ABC with async `chat()` method
- Returns `LLMResponse(content, thinking, tool_calls, raw)`
- MiniMax M2.5 uses `reasoning_split=True` in `extra_body` to separate thinking into `reasoning_content`
- API keys loaded from environment variables (sourced from `llm.env`)
