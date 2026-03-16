"""
Main CLI entrypoint for AutomicCoder.

3-Tier Refinement Cycle (NEW):
  R1 (SCOPE):   TODO.md + Direction.md → PlanFile JSON   → user approval
  R2 (EXPAND):  Plan + Guidance.md     → TaskFile JSON   → user approval
  R3 (ATOMIZE): Task + Template.md     → AtomicFile JSON (with tail atoms)

Execution:
  AtomicFile → AtomExecutor dispatches each atom by kind:
    kind='llm'    → coder.py
    kind='gate'   → gate_atoms.py (smoke_test, review, approval, escalation)
    kind='system'  → system_atoms.py (git_commit, crystallize_to_db, etc.)

DirectorAgent:
  automic director propose  — show proposed TODO.md changes
  automic director apply    — write changes directly (CI/CD)

Two modes:
  1. Interactive menu (default: `automic`)
  2. Direct execution with flags (`automic run --cicd`)
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich import box

from src import __version__
from src.config import load_config, save_config, AutomicConfig
from src.db import AutomicDB
from src.display.panels import (
    show_banner, show_atom_plan, show_thinking, show_session_summary,
    show_sessions_table, show_info, show_success, show_warning, show_error,
    show_code, console,
)
from src.display.prompts import show_menu, confirm_action, show_current_config_value
from src.logger import AutomicLogger
from src.planner import scope_plan, atomize_plan, create_plan
from src.coder import code_all_atoms
from src.reviewer import review_code
from src.smoke import run_smoke_tests, run_python_verify
from src.providers.openai_compat import create_openai_provider

logger = logging.getLogger(__name__)

# Load environment variables from llm.env
load_dotenv("llm.env")

app = typer.Typer(
    rich_markup_mode="rich",
    help="[bold cyan]AutomicCoder[/] — AI-powered atomic coding agent",
    invoke_without_command=True,
)

# Director subcommand group
director_app = typer.Typer(
    help="DirectorAgent — autonomous TODO.md management",
)
app.add_typer(director_app, name="director")


# ─── Helper: Create Provider from Config ─────────────────────────────────

def _create_provider(config: AutomicConfig):
    """Create an LLM provider based on current config."""
    provider_name = config.provider.default

    if provider_name == "openai_compat":
        settings = config.provider.openai_compat
        return create_openai_provider(
            base_url=settings.base_url or "https://api.minimax.io/v1",
            api_key_env=settings.api_key_env,
            model=settings.model,
            reasoning_split=settings.reasoning_split,
        )
    elif provider_name == "anthropic":
        show_error("Anthropic provider not yet implemented. Using OpenAI-compatible.")
        settings = config.provider.openai_compat
        return create_openai_provider(
            base_url=settings.base_url or "https://api.minimax.io/v1",
            api_key_env=settings.api_key_env,
            model=settings.model,
            reasoning_split=settings.reasoning_split,
        )
    else:
        raise ValueError(f"Unknown provider: {provider_name}")


# ─── Helper: Create JSONStore + Ladder from Config ───────────────────────

def _create_store(config: AutomicConfig):
    """Create a JSONStore from config."""
    from src.json_store import JSONStore
    return JSONStore(
        plans_dir=config.json_store.plans_dir,
        tasks_dir=config.json_store.tasks_dir,
        atoms_dir=config.json_store.atoms_dir,
        archive_dir=config.json_store.archive_dir,
    )


def _create_ladder(config: AutomicConfig, store):
    """Create an EscalationLadder from config."""
    from src.escalation import EscalationLadder
    return EscalationLadder(config, store)


# ─── Display: Scoped Plan ───────────────────────────────────────────────

def _show_scoped_plan(scoped: dict) -> None:
    """Display the scoped plan in a Rich panel for user review."""
    title = scoped.get("title", "Untitled Plan")
    summary = scoped.get("scope_summary", "No summary")
    approach = scoped.get("approach", "No approach specified")
    files = scoped.get("files_affected", [])
    risks = scoped.get("risks", [])
    items = scoped.get("items", [])
    est = scoped.get("estimated_atoms", "?")

    content = f"[bold]{title}[/]\n\n"
    content += f"[cyan]Summary:[/] {summary}\n"
    content += f"[cyan]Approach:[/] {approach}\n"
    content += f"[cyan]Est. Atoms:[/] {est}\n\n"

    if files:
        content += "[cyan]Files Affected:[/]\n"
        for f in files:
            content += f"  • [green]{f}[/]\n"
        content += "\n"

    if items:
        content += "[cyan]Scoped Items:[/]\n"
        for i, item in enumerate(items, 1):
            priority = item.get("priority", "medium")
            pcolor = {"high": "red", "medium": "yellow", "low": "dim"}.get(priority, "white")
            content += f"  {i}. [{pcolor}][{priority.upper()}][/{pcolor}] {item.get('todo_ref', '?')}\n"
            content += f"     [dim]{item.get('scope', '')}[/]\n"
        content += "\n"

    if risks:
        content += "[cyan]Risks:[/]\n"
        for r in risks:
            content += f"  ⚠️  [yellow]{r}[/]\n"

    console.print(Panel(
        content,
        title="[bold cyan]📋 Refinement 1: Scoped Plan[/]",
        border_style="cyan",
        box=box.ROUNDED,
        expand=False,
        padding=(1, 2),
    ))


def _show_review_result(review: dict) -> None:
    """Display code review results in a Rich panel."""
    quality = review.get("overall_quality", "unknown")
    summary = review.get("summary", "No summary")
    issues = review.get("issues", [])

    qcolor = {"good": "green", "needs_fixes": "yellow", "poor": "red"}.get(quality, "white")
    content = f"[bold]Quality:[/] [{qcolor}]{quality.upper()}[/{qcolor}]\n"
    content += f"[bold]Summary:[/] {summary}\n\n"

    if issues:
        content += "[bold]Issues Found:[/]\n"
        for issue in issues:
            sev = issue.get("severity", "low")
            scolor = {"critical": "red", "medium": "yellow", "low": "dim"}.get(sev, "white")
            content += f"  [{scolor}][{sev.upper()}][/{scolor}] {issue.get('file', '?')}\n"
            content += f"    {issue.get('description', '')}\n"
            if issue.get("suggested_fix"):
                content += f"    [dim]Fix: {issue['suggested_fix']}[/]\n"
    else:
        content += "  [green]No issues found — code looks good! ✅[/]\n"

    console.print(Panel(
        content,
        title="[bold yellow]🔍 Code Review[/]",
        border_style="yellow",
        box=box.ROUNDED,
        expand=False,
        padding=(1, 2),
    ))


# ─── NEW: Full 3-Tier Refinement Pipeline (Interactive) ─────────────────

async def _do_full_refinement_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """
    Interactive 3-tier refinement: R1 → R2 → R3 with approval at each step.

    Uses the new RefinementEngine + JSONStore + EscalationLadder.
    Writes JSON files at each level immediately after approval.
    """
    from src.refinement import RefinementEngine
    from src.schemas import PlanStatus

    provider = _create_provider(config)
    store = _create_store(config)
    ladder = _create_ladder(config, store)
    engine = RefinementEngine(provider, config, store, ladder)

    alog.info("Provider: %s / %s", provider.get_provider_name(), provider.get_model_name())

    # Read TODO.md for context
    todo_path = Path(config.input_files.todo)
    if not todo_path.exists():
        show_error("TODO.md not found")
        return
    todo_text = todo_path.read_text(encoding="utf-8")

    # ─── R1: SCOPE ──────────────────────────────────────────────
    show_info("Refinement 1: Scoping TODO items against project direction...")

    plan = await engine.refine_to_plan(todo_text)
    if not plan:
        show_error("R1 failed or escalated — check TODO.md for escalation entries")
        return

    # Display plan for approval
    plan_dict = plan.model_dump()
    _show_scoped_plan(plan_dict)

    if not confirm_action("Approve this scoped plan?"):
        show_info("Plan rejected. Edit TODO.md and try again.")
        store.update_plan_status(plan.id, PlanStatus.failed)
        return

    show_success(f"Plan approved ✓ ({plan.id})")

    # ─── R2: EXPAND ─────────────────────────────────────────────
    show_info("Refinement 2: Expanding plan into concrete tasks...")

    task = await engine.refine_to_task(plan)
    if not task:
        show_error("R2 failed or escalated")
        return

    # Display task summary
    show_info(f"Generated {len(task.tasks)} tasks:")
    for i, t in enumerate(task.tasks, 1):
        show_info(f"  {i}. {t.summary} ({', '.join(t.files)})")

    if not confirm_action(f"Approve {len(task.tasks)} tasks?"):
        show_info("Tasks rejected.")
        store.update_task_status(task.id, PlanStatus.failed)
        return

    show_success(f"Tasks approved ✓ ({task.id})")

    # ─── R3: ATOMIZE ────────────────────────────────────────────
    show_info("Refinement 3: Decomposing into atomic tasks with tail atoms...")

    atomic = await engine.refine_to_atomic(task)
    if not atomic:
        show_error("R3 failed or escalated")
        return

    # Show atom plan
    llm_count = sum(1 for a in atomic.atoms if a.kind.value == "llm")
    gate_count = sum(1 for a in atomic.atoms if a.kind.value == "gate")
    sys_count = sum(1 for a in atomic.atoms if a.kind.value == "system")

    show_success(
        f"Generated {len(atomic.atoms)} atoms "
        f"({llm_count} LLM + {gate_count} gates + {sys_count} system)"
    )
    show_atom_plan(atomic.atoms)

    if not confirm_action(f"Approve {len(atomic.atoms)} atoms and start execution?"):
        show_info("Atoms rejected.")
        store.update_atomic_status(atomic.id, PlanStatus.failed)
        return

    show_success(f"Atomic file approved ✓ ({atomic.id})")
    show_info("Now select option 2 to execute, or atoms are ready in atoms/ directory.")
    alog.info(
        "Full refinement complete: plan=%s, task=%s, atomic=%s, atoms=%d",
        plan.id, task.id, atomic.id, len(atomic.atoms),
    )


# ─── NEW: Execute Atomic File (Interactive) ─────────────────────────────

async def _do_execute_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """
    Execute the most recent active atomic file using the AtomExecutor.

    Dispatches each atom by kind (LLM/system/gate) and displays results.
    """
    from src.executor import AtomExecutor
    from src.schemas import PlanStatus

    store = _create_store(config)

    # Find active atomic files
    active_atomics = store.list_atomics(status=PlanStatus.active)
    if not active_atomics:
        show_warning("No active atomic files. Create a plan first (option 1).")
        return

    latest = active_atomics[-1]
    llm_count = sum(1 for a in latest.atoms if a.kind.value == "llm")
    gate_count = sum(1 for a in latest.atoms if a.kind.value == "gate")
    sys_count = sum(1 for a in latest.atoms if a.kind.value == "system")

    show_info(
        f"Found atomic file: {latest.id} "
        f"({llm_count} LLM + {gate_count} gates + {sys_count} system atoms)"
    )
    show_atom_plan(latest.atoms)

    if not confirm_action(f"Execute {len(latest.atoms)} atoms?"):
        show_info("Cancelled.")
        return

    provider = _create_provider(config)
    executor = AtomExecutor(provider, config, store, is_cicd=False)

    # Create session
    session_id = str(uuid.uuid4())
    db = AutomicDB(config.db.path)
    await db.initialize()
    await db.insert_session(
        session_id=session_id,
        mode="manual",
        provider=provider.get_provider_name(),
        model=provider.get_model_name(),
        log_path=alog.get_log_path(),
        atomic_file_id=latest.id,
    )

    # Execute
    show_info("Starting execution...")
    alog.info("Executing atomic file: %s (session=%s)", latest.id, session_id)

    result = await executor.execute_atomic_file(latest)

    # Update DB
    passed = sum(1 for a in result.atoms if a.verdict == "pass")
    failed = sum(1 for a in result.atoms if a.verdict == "fail")
    skipped = sum(1 for a in result.atoms if a.verdict == "skipped")
    status = result.status.value

    await db.update_session_result(session_id, status, passed, failed, skipped)
    await db.close()

    show_session_summary(
        session_id=session_id,
        status=status,
        atoms_passed=passed,
        atoms_failed=failed,
        provider=provider.get_provider_name(),
        model=provider.get_model_name(),
    )
    alog.info("Execution complete: status=%s, passed=%d, failed=%d, skipped=%d",
              status, passed, failed, skipped)


# ─── LEGACY: Create Plan + Code (for backward compat) ───────────────────

async def _do_create_plan_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """
    Legacy interactive plan creation with 2-phase refinement.

    R1: Scope (TODO + Direction → LLM → scoped plan → user approves)
    R2: Atomize (Approved plan + Guidance → LLM → atomic tasks → user approves)
    """
    provider = _create_provider(config)
    alog.info("Provider: %s / %s", provider.get_provider_name(), provider.get_model_name())

    show_info("Refinement 1: Scoping TODO items against project direction...")

    scoped = await scope_plan(
        provider=provider,
        todo_path=config.input_files.todo,
        direction_path=config.input_files.direction,
    )

    if not scoped:
        show_error("Scoping failed — check TODO.md and Direction.md")
        return

    _show_scoped_plan(scoped)

    if not confirm_action("Approve this scoped plan?"):
        show_info("Plan rejected. Edit TODO.md and try again.")
        return

    show_success("Scoped plan approved ✓")

    show_info("Refinement 2: Decomposing into atomic tasks...")

    plan = await atomize_plan(
        provider=provider,
        scoped_plan=scoped,
        guidance_path=config.input_files.guidance,
    )

    if not plan.atoms:
        show_warning("No atomic tasks generated from the scoped plan.")
        return

    show_success(f"Generated {len(plan.atoms)} atomic tasks")
    show_atom_plan(plan.atoms)

    if not confirm_action(f"Approve {len(plan.atoms)} atomic tasks?"):
        show_info("Atoms rejected. Try again or edit the plan.")
        return

    show_success("Atomic tasks approved ✓")

    db = AutomicDB(config.db.path)
    await db.initialize()

    session_id = plan.session_id
    await db.insert_session(
        session_id=session_id,
        mode="manual",
        provider=provider.get_provider_name(),
        model=provider.get_model_name(),
        log_path=alog.get_log_path(),
    )

    todo_id = plan.todo_id
    await db.insert_todo(todo_id, scoped.get("title", "TODO.md tasks"), config.input_files.todo)

    for atom in plan.atoms:
        file_target = atom.targets[0].file if atom.targets else "unknown"
        ast_node_id = atom.targets[0].ast_node_id if atom.targets else "unknown"
        node_type = atom.targets[0].node_type if atom.targets else "Module"
        await db.insert_atomic_task(
            task_id=atom.id,
            todo_id=todo_id,
            session_id=session_id,
            order_idx=atom.order,
            file_target=file_target,
            ast_node_id=ast_node_id,
            node_type=node_type,
            task_type=atom.intent.type.value if atom.intent else "spec",
            description=atom.intent.description if atom.intent else "",
            expected_behaviour=atom.intent.expected_behaviour if atom.intent else "",
        )

    await db.close()
    show_success(f"Plan saved (session: {session_id[:12]}..., {len(plan.atoms)} atoms)")
    show_info("Now select option 3 to start coding.")
    alog.info("Plan saved: session=%s, atoms=%d", session_id, len(plan.atoms))


# ─── View Sessions ──────────────────────────────────────────────────────

async def _do_view_sessions(config: AutomicConfig) -> None:
    """Display past coding sessions."""
    db = AutomicDB(config.db.path)
    await db.initialize()
    sessions = await db.get_all_sessions()
    show_sessions_table(sessions)
    if sessions:
        show_info(f"Total: {len(sessions)} session(s)")
    await db.close()


# ─── View JSON Artifacts ────────────────────────────────────────────────

async def _do_view_artifacts(config: AutomicConfig) -> None:
    """Display current JSON artifacts (plans, tasks, atoms)."""
    store = _create_store(config)

    plans = store.list_plans()
    tasks = store.list_tasks()
    atomics = store.list_atomics()

    show_info(f"Plans:  {len(plans)} files in {config.json_store.plans_dir}/")
    for p in plans:
        status_icon = {"active": "🟢", "completed": "✅", "failed": "❌", "escalated": "⚠️"}.get(
            p.status.value, "❓"
        )
        show_info(f"  {status_icon} {p.id}: {p.title}")

    show_info(f"Tasks:  {len(tasks)} files in {config.json_store.tasks_dir}/")
    for t in tasks:
        status_icon = {"active": "🟢", "completed": "✅", "failed": "❌", "escalated": "⚠️"}.get(
            t.status.value, "❓"
        )
        show_info(f"  {status_icon} {t.id}: {t.summary}")

    show_info(f"Atoms:  {len(atomics)} files in {config.json_store.atoms_dir}/")
    for a in atomics:
        llm = sum(1 for at in a.atoms if at.kind.value == "llm")
        gate = sum(1 for at in a.atoms if at.kind.value == "gate")
        sys = sum(1 for at in a.atoms if at.kind.value == "system")
        status_icon = {"active": "🟢", "completed": "✅", "failed": "❌", "escalated": "⚠️"}.get(
            a.status.value, "❓"
        )
        show_info(f"  {status_icon} {a.id}: {llm} LLM + {gate} gates + {sys} system")


# ─── Config Submenus ────────────────────────────────────────────────────

def _config_menu(config: AutomicConfig) -> AutomicConfig:
    """Handle the configuration submenu."""
    while True:
        show_current_config_value("Provider", config.provider.default)
        model = getattr(getattr(config.provider, config.provider.default), "model", "unknown")
        show_current_config_value("Model", model)
        show_current_config_value("Verbose", str(config.logging.verbose))
        show_current_config_value("Max plans/todo", str(config.refinement_limits.max_plans_per_todo))
        show_current_config_value("Max tasks/plan", str(config.refinement_limits.max_tasks_per_plan))
        show_current_config_value("Director", "enabled" if config.director.enabled else "disabled")

        choice = show_menu("Configuration", {
            "1": "Model",
            "2": "Provider",
            "3": "Verbose",
            "4": "Git",
            "5": "Code Review",
            "6": "Refinement Limits",
            "7": "Director Agent",
        }, back_label="Back")

        if choice == "0":
            break
        elif choice == "1":
            config = _model_menu(config)
        elif choice == "2":
            config = _provider_menu(config)
        elif choice == "3":
            config.logging.verbose = not config.logging.verbose
            show_success(f"Verbose set to {config.logging.verbose}")
        elif choice == "4":
            _git_menu(config)
        elif choice == "5":
            _review_menu(config)
        elif choice == "6":
            _limits_menu(config)
        elif choice == "7":
            _director_menu(config)

    return config


def _model_menu(config: AutomicConfig) -> AutomicConfig:
    """Handle the model selection submenu."""
    show_current_config_value("Current model",
                               getattr(getattr(config.provider, config.provider.default), "model", "?"))
    choice = show_menu("Select Model", {
        "1": "MiniMax-M2.5",
        "2": "Claude Sonnet 4.5 (Anthropic)",
    }, back_label="Back")
    if choice == "1":
        config.provider.default = "openai_compat"
        config.provider.openai_compat.model = "MiniMax-M2.5"
        show_success("Switched to MiniMax-M2.5")
    elif choice == "2":
        config.provider.default = "anthropic"
        config.provider.anthropic.model = "claude-sonnet-4-5"
        show_success("Switched to Claude Sonnet 4.5")
    save_config(config)
    return config


def _provider_menu(config: AutomicConfig) -> AutomicConfig:
    """Handle the provider selection submenu."""
    show_current_config_value("Current provider", config.provider.default)
    choice = show_menu("Select Provider", {
        "1": "OpenAI-Compatible (MiniMax, Ollama, Deepseek)",
        "2": "Anthropic (Claude)",
    }, back_label="Back")
    if choice == "1":
        config.provider.default = "openai_compat"
        show_success("Switched to OpenAI-compatible provider")
    elif choice == "2":
        config.provider.default = "anthropic"
        show_success("Switched to Anthropic provider")
    save_config(config)
    return config


def _git_menu(config: AutomicConfig) -> None:
    """Handle the git configuration submenu."""
    show_current_config_value("Auto-commit (CI/CD)", str(config.git.cicd_mode.auto_commit))
    show_current_config_value("Auto-push (CI/CD)", str(config.git.cicd_mode.auto_push))
    show_current_config_value("Branch prefix", config.git.cicd_mode.branch_prefix)
    show_info("Git configuration editing — coming in a future iteration.")


def _review_menu(config: AutomicConfig) -> None:
    """Handle the code review configuration submenu."""
    show_current_config_value("Review enabled", str(config.code_review.enabled))
    show_current_config_value("Fix severities", str(config.code_review.fix_severities))
    show_current_config_value("Max fix cycles", str(config.code_review.max_fix_cycles))
    show_info("Review configuration editing — coming in a future iteration.")


def _limits_menu(config: AutomicConfig) -> None:
    """Handle the refinement limits submenu."""
    show_current_config_value("Max plans/todo", str(config.refinement_limits.max_plans_per_todo))
    show_current_config_value("Max tasks/plan", str(config.refinement_limits.max_tasks_per_plan))
    show_current_config_value("Max atoms/task", str(config.refinement_limits.max_atoms_per_task))
    show_current_config_value("Max fix depth", str(config.refinement_limits.max_fix_depth))
    show_info("Limits editing — coming in a future iteration.")


def _director_menu(config: AutomicConfig) -> None:
    """Handle the DirectorAgent configuration submenu."""
    show_current_config_value("Director enabled", str(config.director.enabled))
    show_current_config_value("Strategy file", config.director.strategy_file)
    show_current_config_value("Max new TODOs", str(config.director.max_new_todos_per_run))
    show_current_config_value("May close TODOs", str(config.director.may_close_todos))
    show_current_config_value("Require approval", str(config.director.require_manual_approval))

    choice = show_menu("Director Config", {
        "1": "Toggle enabled",
        "2": "Toggle require approval",
    }, back_label="Back")

    if choice == "1":
        config.director.enabled = not config.director.enabled
        show_success(f"Director {'enabled' if config.director.enabled else 'disabled'}")
        save_config(config)
    elif choice == "2":
        config.director.require_manual_approval = not config.director.require_manual_approval
        show_success(f"Approval required: {config.director.require_manual_approval}")
        save_config(config)


# ─── Interactive Menu Loop ───────────────────────────────────────────────

def _interactive_menu() -> None:
    """Run the interactive menu loop with 3-tier refinement."""
    config = load_config()
    alog = AutomicLogger(config.logging.log_dir, config.logging.verbose)

    show_banner()

    while True:
        choice = show_menu("Main Menu", {
            "1": "Create Plan (3-Tier: Scope → Expand → Atomize)",
            "2": "Execute Atoms (LLM → Gates → System)",
            "3": "Legacy: Create Plan (2-phase)",
            "4": "View JSON Artifacts (plans/tasks/atoms)",
            "5": "View Past Sessions",
            "6": "Check Task Status",
            "7": "Director Agent",
            "9": "Config",
        })

        if choice == "0":
            show_info("Goodbye! 👋")
            alog.rotate()
            break
        elif choice == "1":
            asyncio.run(_do_full_refinement_interactive(config, alog))
        elif choice == "2":
            asyncio.run(_do_execute_interactive(config, alog))
        elif choice == "3":
            asyncio.run(_do_create_plan_interactive(config, alog))
        elif choice == "4":
            asyncio.run(_do_view_artifacts(config))
        elif choice == "5":
            asyncio.run(_do_view_sessions(config))
        elif choice == "6":
            asyncio.run(_do_status(config))
        elif choice == "7":
            asyncio.run(_do_director_interactive(config, alog))
        elif choice == "9":
            config = _config_menu(config)


async def _do_status(config: AutomicConfig) -> None:
    """Show all TODOs and their atomic task states."""
    db = AutomicDB(config.db.path)
    await db.initialize()
    todos = await db.get_all_todos()
    if not todos:
        show_info("No TODOs in database.")
        await db.close()
        return
    for todo in todos:
        console.print(f"\n  [bold cyan]{todo['title']}[/] [{todo['status']}]")
        atoms = await db.get_atoms_for_todo(todo["id"])
        show_atom_plan(atoms)
    await db.close()


async def _do_director_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """Run DirectorAgent in interactive propose mode."""
    from src.director import DirectorAgent

    if not config.director.enabled:
        show_warning("DirectorAgent is disabled. Enable in Config > Director Agent.")
        return

    provider = _create_provider(config)
    director = DirectorAgent(provider, config)

    show_info("DirectorAgent analyzing project state...")
    changes = await director.analyze()

    director.show_proposed_changes(changes)

    if changes.get("additions") or changes.get("closures") or changes.get("reprioritizations"):
        if confirm_action("Apply these changes to TODO.md?"):
            director.apply_changes(changes)
            show_success("Changes applied to TODO.md")
            alog.info("DirectorAgent applied changes to TODO.md")
        else:
            show_info("Changes discarded.")
    else:
        show_info("No changes proposed.")


# ─── Typer Commands ──────────────────────────────────────────────────────

@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """
    AutomicCoder — AI-powered atomic coding agent.

    Run without arguments for interactive menu.
    Use 'automic run' with flags for direct execution.
    """
    if ctx.invoked_subcommand is None:
        _interactive_menu()


@app.command()
def run(
    cicd: bool = typer.Option(False, "--cicd", help="CI/CD mode: auto-confirm, auto-commit, auto-push"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help="Override provider"),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Override model name"),
    todo: Optional[str] = typer.Option(None, "--todo", help="Override TODO.md path"),
    no_review: bool = typer.Option(False, "--no-review", help="Skip code review pass"),
    no_tests: bool = typer.Option(False, "--no-tests", help="Skip smoke tests"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan only, no coding"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show thinking traces"),
) -> None:
    """Run the full 3-tier refinement + execution pipeline."""
    config = load_config()

    # Apply CLI overrides
    if provider:
        config.provider.default = provider
    if model:
        prov_settings = getattr(config.provider, config.provider.default)
        prov_settings.model = model
    if todo:
        config.input_files.todo = todo
    if verbose:
        config.logging.verbose = True
    if no_review:
        config.atom_tail.inject_review = False
    if no_tests:
        config.atom_tail.inject_smoke_test = False

    alog = AutomicLogger(config.logging.log_dir, config.logging.verbose)
    show_banner()

    mode_str = "CI/CD" if cicd else "Manual"
    model_name = getattr(getattr(config.provider, config.provider.default), "model", "?")
    show_info(f"Mode: {mode_str} | Provider: {config.provider.default} | Model: {model_name}")

    async def _run_pipeline():
        from src.refinement import RefinementEngine
        from src.executor import AtomExecutor

        llm = _create_provider(config)
        store = _create_store(config)
        ladder = _create_ladder(config, store)
        engine = RefinementEngine(llm, config, store, ladder)

        # Read TODO
        todo_path = Path(config.input_files.todo)
        todo_text = todo_path.read_text(encoding="utf-8") if todo_path.exists() else ""

        # Full refinement
        show_info("Phase 1: Refinement (R1 → R2 → R3)...")
        atomic = await engine.full_refinement(todo_text)

        if not atomic:
            show_error("Refinement failed or escalated.")
            return

        show_success(f"Generated {len(atomic.atoms)} atoms")
        show_atom_plan(atomic.atoms)

        if dry_run:
            show_info("Dry run — stopping after refinement.")
            return

        # Execute
        show_info("Phase 2: Execution...")
        executor = AtomExecutor(llm, config, store, is_cicd=cicd)

        session_id = str(uuid.uuid4())
        db = AutomicDB(config.db.path)
        await db.initialize()
        await db.insert_session(
            session_id, "cicd" if cicd else "manual",
            llm.get_provider_name(), llm.get_model_name(),
            alog.get_log_path(), atomic_file_id=atomic.id,
        )

        result = await executor.execute_atomic_file(atomic)

        passed = sum(1 for a in result.atoms if a.verdict == "pass")
        failed = sum(1 for a in result.atoms if a.verdict == "fail")
        skipped = sum(1 for a in result.atoms if a.verdict == "skipped")
        status = result.status.value

        await db.update_session_result(session_id, status, passed, failed, skipped)
        await db.close()

        show_session_summary(session_id, status, passed, failed,
                              llm.get_provider_name(), llm.get_model_name())

    asyncio.run(_run_pipeline())
    alog.rotate()


@app.command()
def status() -> None:
    """Show all TODOs and their atomic task states from the DB."""
    config = load_config()
    asyncio.run(_do_status(config))


@app.command()
def artifacts() -> None:
    """Show current JSON artifacts (plans, tasks, atomic files)."""
    config = load_config()
    asyncio.run(_do_view_artifacts(config))


@app.command()
def logs(tail: int = typer.Option(50, "--tail", "-n", help="Number of lines to show")) -> None:
    """Tail the current session log."""
    config = load_config()
    log_path = Path(config.logging.log_dir) / "current.log"
    if not log_path.exists():
        show_warning("No log file found.")
        return
    lines = log_path.read_text(encoding="utf-8").splitlines()
    for line in lines[-tail:]:
        console.print(f"  [dim]{line}[/]")


@app.command(name="config")
def config_show() -> None:
    """Pretty-print the current config.json."""
    config_path = Path("config.json")
    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        console.print(Syntax(json.dumps(data, indent=2), "json", theme="monokai"))
    else:
        show_warning("config.json not found.")


@app.command()
def web(
    host: str = typer.Option("127.0.0.1", "--host", help="Host to bind to"),
    port: int = typer.Option(8765, "--port", "-p", help="Port to bind to"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Don't open browser automatically"),
) -> None:
    """Start the web UI for Session Runs Viewer."""
    from web.main import run_server
    
    show_info(f"Starting web UI at http://{host}:{port}")
    show_info("Press Ctrl+C to stop the server")
    
    open_browser = not no_browser
    run_server(host=host, port=port, open_browser_flag=open_browser)


# ─── Director Subcommands ───────────────────────────────────────────────

@director_app.command("propose")
def director_propose() -> None:
    """Analyze project and propose TODO.md changes (requires approval)."""
    config = load_config()
    if not config.director.enabled:
        show_warning("DirectorAgent is disabled. Set director.enabled=true in config.json")
        return

    async def _propose():
        from src.director import DirectorAgent
        provider = _create_provider(config)
        director = DirectorAgent(provider, config)
        changes = await director.analyze()
        director.show_proposed_changes(changes)

        if changes.get("additions") or changes.get("closures") or changes.get("reprioritizations"):
            if confirm_action("Apply these changes?"):
                director.apply_changes(changes)
                show_success("Applied changes to TODO.md")
            else:
                show_info("Discarded.")

    asyncio.run(_propose())


@director_app.command("apply")
def director_apply() -> None:
    """Analyze project and apply TODO.md changes directly (for CI/CD)."""
    config = load_config()
    if not config.director.enabled:
        show_warning("DirectorAgent is disabled.")
        return

    if config.director.require_manual_approval:
        show_warning("Manual approval required. Use 'automic director propose' or set require_manual_approval=false")
        return

    async def _apply():
        from src.director import DirectorAgent
        provider = _create_provider(config)
        director = DirectorAgent(provider, config)
        changes = await director.analyze()
        director.show_proposed_changes(changes)
        applied = director.apply_changes(changes)
        if applied:
            show_success("DirectorAgent: changes applied to TODO.md")
        else:
            show_info("DirectorAgent: no changes needed")

    asyncio.run(_apply())


if __name__ == "__main__":
    app()
