# AutomicCoder

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11+-blue.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/LLM-powered-purple" alt="LLM-powered">
  <img src="https://img.shields.io/badge/atomic-decomposition-green" alt="Atomic">
</p>

> **Atoms → Molecules → Usable Code.**
> 
> The universe doesn't care about your feature list. It cares about *composition*. About breaking the incomprehensible into the comprehensible. About taking the chaos of a raw idea and refining it, atom by atom, until something *works*.

This isn't another "AI writes your code" tool. This is something different. This is a **philosophy** wrapped in a CLI.

---

## The Problem With AI Coding Agents

You've seen them. You've used them. They spit out 500 lines of code in 3 seconds and call it "productivity."

But here's what nobody talks about:

1. **The hallucination problem** — They make things up. Constants that don't exist. APIs that never existed.
2. **The context trap** — Give them a 10,000 line codebase and watch them get lost.
3. **The trust gap** — You can't verify what you didn't understand.
4. **The maintenance nightmare** — "It worked locally" is not a professional outcome.

We've been treating AI coding agents like oracles. Asking them to divine solutions from thin air. But that's not how humans code. That's not how *thinking* works.

**You scope. You plan. You decompose. You execute. You verify. You iterate.**

AutomicCoder doesn't skip the steps. It *honors* them.

---

## Philosophy: The Atomic Revolution

Chemistry taught us something profound: **the properties of matter emerge from the arrangement of atoms.**

Water isn't hydrogen or oxygen — it's both, in specific proportion, with specific bonds. 

Code works the same way. A "feature" isn't a monolith. It's a collection of small, precise, verifiable changes. Each change has:

- **A target** — *where* does this go? (file + AST node)
- **An intent** — *what* should happen? (description + expected behavior)  
- **A sequence** — *when* does this run? (execution order)
- **A verdict** — *did it work?* (pass/fail/pending)

This is the **Triplet Schema**. The atomic unit of meaningful software change.

AutomicCoder doesn't just "write code." It decomposes your TODO.md into atoms. Then it validates each one. Then it integrates. Then it tests. Then it reviews. Then — only then — it commits.

**That's not magic. That's engineering.**

---

## What Makes AutomicCoder Different

Most AI coding agents are prompt engines with delusions of grandeur. AutomicCoder is different by design:

### 1. Atomic Decomposition

We don't generate code. We generate *executable units* that can be individually verified, tested, and understood. Each atom is self-contained. Each atom has a clear contract.

### 2. Document-Driven Workflow

Forget context windows. Your project knowledge lives in markdown:

- `TODO.md` — What needs to be done
- `Direction.md` — Where the project is going  
- `DevelopmentGuidance.md` — How to do it right
- `AutomicTaskTemplate.md` — The atomic blueprint

The agent reads. The agent writes. The documents evolve. **This is the flywheel.**

### 3. Human-in-the-Loop

We don't trust AI alone. Neither should you.

```
R1 (Scope):    TODO + Direction → Plan JSON   → you approve
R2 (Expand):   Plan + Guidance → Task JSON   → you approve  
R3 (Atomize):  Task + Template → Atomic JSON → you approve
```

Three gates. Three checkpoints. **You stay in control.**

### 4. Configurable Pipeline

Every team has different standards. AutomicCoder bends to yours:

```json
{
  "smoke_tests": { "enabled": true },
  "code_review": { "enabled": true, "fix_severities": ["critical", "medium"] },
  "git": { "cicd_mode": { "auto_commit": true, "auto_push": true } },
  "atom_tail": { "inject_smoke_test": true, "inject_review": true }
}
```

Smoke tests, code review, git commits, database crystallization — configure what matters to you.

---

## Architecture: The Three-Tier Refinement

```
┌─────────────────────────────────────────────────────────────┐
│                      AUTOMICCODER                           │
├─────────────────────────────────────────────────────────────┤
│                                                             │
│   ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    │
│   │  TODO.md   │───▶│  Planner    │───▶│   Plan JSON │    │
│   │ +Direction │    │   (R1)     │    │  (scoped)   │    │
│   └─────────────┘    └─────────────┘    └──────┬──────┘    │
│                                                 │            │
│                                                 ▼            │
│   ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    │
│   │ Plan JSON   │───▶│  Planner    │───▶│  Task JSON  │    │
│   │  +Guidance │    │   (R2)     │    │ (expanded)  │    │
│   └─────────────┘    └─────────────┘    └──────┬──────┘    │
│                                                 │            │
│                                                 ▼            │
│   ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    │
│   │ Task JSON   │───▶│  Planner    │───▶│ Atomic JSON │    │
│   │ +Template   │    │   (R3)     │    │ (atomized)  │    │
│   └─────────────┘    └─────────────┘    └──────┬──────┘    │
│                                                 │            │
│                                                 ▼            │
│   ┌──────────────────────────────────────────────────────┐ │
│   │                   AtomExecutor                        │ │
│   │   ┌────────┐   ┌────────┐   ┌────────┐               │ │
│   │   │  LLM   │   │  Gate  │   │ System │               │ │
│   │   │ Atoms  │   │ Atoms  │   │ Atoms  │               │ │
│   │   └────────┘   └────────┘   └────────┘               │ │
│   └──────────────────────────────────────────────────────┘ │
│                                                             │
└─────────────────────────────────────────────────────────────┘
```

### The Atom Types

| Type | Purpose | Example |
|------|---------|---------|
| `llm` | Generate code | "Add authentication to login endpoint" |
| `gate` | Quality checkpoint | smoke_test, review, approval, escalation |
| `system` | Infrastructure | git_commit, git_push, crystallize_to_db |

**Every atomic file includes a "tail"** — automatically injected atoms that run after your code:
- Run smoke tests
- Trigger code review  
- Commit to git
- Update TODO status
- Crystallize state to database

---

## The DirectorAgent: Autonomous TODO Management

AutomicCoder isn't just a coding agent. It's a *project management* agent.

The **DirectorAgent** reads your entire project state:
- Database (completed tasks, failed atoms, session history)
- Git (commits, branches, diffs)
- Logs (execution traces, thinking patterns)
- TODO.md (current priorities)

And it *proposes changes*:

```
automic director propose   # Show diff, require approval
automic director apply      # CI/CD mode, auto-apply
```

It can:
- Add new TODOs based on project gaps
- Close completed TODOs 
- Reprioritize existing work
- Escalate stuck tasks for human attention

**Your TODO.md stays alive. Always current. Always accurate.**

---

## Quick Start

> ⚠️ **Note:** AutomicCoder is still in active development. No pip install yet — run from source.

```bash
# Clone the universe
git clone https://github.com/yourusername/AutomicCoder.git
cd AutomicCoder

# Create your environment
conda activate macenv
pip install -e .

# Configure (edit config.json)
# Set your LLM provider (MiniMax, Claude, OpenAI-compatible)
# Add your API key to llm.env

# Run — interactive mode
python -m src.main

# Or run — CLI mode
python -m src.main run --cicd
```

### Required Files

Before running, create these in your project root:

```markdown
# TODO.md
- [ ] Add user authentication
- [ ] Implement password reset flow

# Direction.md  
# (your project vision and principles)

# DevelopmentGuidance.md
# (coding standards, tech stack, patterns)
```

---

## Configuration

Everything lives in `config.json`:

```json
{
  "provider": {
    "default": "openai_compat",
    "openai_compat": {
      "model": "MiniMax-M2.5",
      "base_url": "https://api.minimax.io/v1"
    }
  },
  "refinement_limits": {
    "max_plans_per_todo": 3,
    "max_tasks_per_plan": 3,
    "max_atoms_per_task": 20
  },
  "atom_tail": {
    "inject_smoke_test": true,
    "inject_review": true,
    "inject_git_commit": true,
    "inject_crystallize_to_db": true
  }
}
```

---

## Commands

| Command | Description |
|---------|-------------|
| `automic` | Interactive menu (default) |
| `automic run` | Full pipeline: refine → execute |
| `automic run --cicd` | CI/CD mode (auto-approve) |
| `automic status` | Show all TODOs and atom states |
| `automic artifacts` | List JSON artifacts |
| `automic logs` | Tail session logs |
| `automic web` | Start session viewer web UI |
| `automic director propose` | Director: propose TODO changes |
| `automic director apply` | Director: apply changes (CI/CD) |

---

## The Vision

We started with a simple premise: **what if AI coding agents respected the engineering process?**

Not by limiting AI. By *structuring* it.

AutomicCoder is built on the belief that:
- Decomposition is intelligence
- Verification is trust  
- Configuration is respect for diverse workflows
- Documents are the source of truth, not memory
- Humans remain in control

The future isn't about AI replacing developers. It's about AI *augmenting* developers — by handling the mechanical, verifying the critical, and surfacing the important.

**AutomicCoder is that future. One atom at a time.**

---

## Contributing

This is a young project with big ambitions. 

- Found a bug? Open an issue.
- Have an idea? Start a discussion.
- Want to contribute? PRs welcome.

---

## License

MIT. Use it. Break it. Make it better.

---

<p align="center">
  <em>"The universe is under no obligation to make sense to you."</em><br>
  <strong>— Neil deGrasse Tyson</strong>
</p>

<p align="center">
  <em>"But your codebase? That's on you."</em><br>
  <strong>— AutomicCoder</strong>
</p>
