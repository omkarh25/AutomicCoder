# AutomicCoder — Project Direction

## Vision
AutomicCoder is a CLI-first, LLM-backed coding agent that decomposes work into **atomic tasks** using the triplet schema (When/Who/What/Verdict), codes solutions, tests them, reviews them, and optionally commits — all driven by markdown planning documents and configurable via `config.json`.

## Design Principles

1. **Atomic Decomposition**: Every coding task is broken into the smallest meaningful unit — an AtomicTask with clear order, target, intent, and verdict.

2. **Triplet Schema**: The core contract:
   - **WHEN** (order) — sequence index in the execution plan
   - **WHO/WHOM** (targets) — AST-anchored file + node references
   - **WHAT/WHY** (intent) — description + expected behaviour
   - **VERDICT** — pass/fail/pending with reason

3. **Document-Driven**: The agent reads `TODO.md` for tasks, `Direction.md` for vision, and `DevelopmentGuidance.md` for technical context. These documents form a flywheel — each run reads them, codes, and updates them.

4. **Progressive Enhancement**: Start with a working vertical slice, then layer features iteratively. The tool should be able to help build itself.

5. **Configurable Everything**: Provider, model, git policies, smoke tests, review severity — all in `config.json`. CLI flags override at runtime.

## Tech Stack
- **Python 3.11+** with async (aiosqlite)
- **Typer + Rich** for CLI and display
- **OpenAI SDK** for MiniMax M2.5 (and other OpenAI-compatible providers)
- **Anthropic SDK** for Claude
- **Pydantic** for schema validation
- **libcst** for surgical code edits (concrete syntax tree)
- **GitPython** for git operations
- **SQLite** for persistent state (todos, atoms, sessions)

## Architecture
```
automic CLI → Interactive Menu (default) or Direct Execution (with flags)
    ↓
Planner: reads MD docs → calls LLM → generates TaskPlan (list of AtomicTasks)
    ↓
Coder: per atom → calls LLM → generates code → writes files
    ↓
Smoke Tests → Code Review → Git Operations → Session Result
    ↓
Updates DevelopmentGuidance.md + marks TODO.md tasks done
```
