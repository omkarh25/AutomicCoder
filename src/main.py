"""
Main CLI entrypoint for AutomicCoder.

3-Refinement Cycle:
  R1 (SCOPE):   TODO.md + Direction.md → LLM → scoped plan → user approval
  R2 (ATOMIZE): Approved plan + DevelopmentGuidance.md → LLM → atomic tasks → user approval
  R3 (CODE+REVIEW): Code atoms → smoke test → LLM review → fix atoms → retest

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


# ─── Refinement 1+2: Create Plan (Interactive) ──────────────────────────

async def _do_create_plan_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """
    Interactive plan creation with 2-phase refinement.

    R1: Scope (TODO + Direction → LLM → scoped plan → user approves)
    R2: Atomize (Approved plan + Guidance → LLM → atomic tasks → user approves)
    """
    provider = _create_provider(config)
    alog.info("Provider: %s / %s", provider.get_provider_name(), provider.get_model_name())

    # ─── REFINEMENT 1: SCOPE ────────────────────────────────────────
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

    # ─── REFINEMENT 2: ATOMIZE ──────────────────────────────────────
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

    # ─── Save to DB ─────────────────────────────────────────────────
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
            task_type=atom.intent.type.value,
            description=atom.intent.description,
            expected_behaviour=atom.intent.expected_behaviour,
        )

    await db.close()
    show_success(f"Plan saved (session: {session_id[:12]}..., {len(plan.atoms)} atoms)")
    show_info("Now select option 2 to start coding.")
    alog.info("Plan saved: session=%s, atoms=%d", session_id, len(plan.atoms))


# ─── Refinement 3: Code + Review Cycle (Interactive) ────────────────────

async def _do_start_coding_interactive(config: AutomicConfig, alog: AutomicLogger) -> None:
    """
    Interactive coding with review cycle.

    R3: Code atoms → smoke test → LLM review → fix atoms → retest
    """
    db = AutomicDB(config.db.path)
    await db.initialize()

    # Find the most recent session with pending atoms
    sessions = await db.get_all_sessions()
    if not sessions:
        show_warning("No plans found. Create a plan first (option 1).")
        await db.close()
        return

    latest_session = sessions[0]
    session_id = latest_session["id"]
    atoms_data = await db.get_atoms_for_session(session_id)

    pending_atoms = [a for a in atoms_data if a["verdict"] == "pending"]
    if not pending_atoms:
        show_warning(f"No pending atoms in session {session_id[:12]}...")
        await db.close()
        return

    show_info(f"Found {len(pending_atoms)} pending atoms in session {session_id[:12]}...")

    # Reconstruct AtomicTask objects
    from src.schemas import AtomicTask, ASTTarget, TaskIntent, TaskType

    atoms = []
    for a in pending_atoms:
        try:
            atom = AtomicTask(
                id=a["id"],
                todo_id=a["todo_id"],
                order=a["order_idx"],
                targets=[ASTTarget(
                    file=a["file_target"],
                    ast_node_id=a["ast_node_id"] or "Module::unknown",
                    node_type=a["node_type"] or "Module",
                )],
                intent=TaskIntent(
                    type=TaskType(a["task_type"]),
                    description=a["description"] or "",
                    expected_behaviour=a["expected_behaviour"] or "",
                ),
            )
            atoms.append(atom)
        except Exception as e:
            logger.error("Failed to reconstruct atom %s: %s", a.get("id"), e)

    if not atoms:
        show_error("Failed to reconstruct any atoms.")
        await db.close()
        return

    show_atom_plan(atoms)
    if not confirm_action(f"Start coding {len(atoms)} atoms?"):
        show_info("Cancelled.")
        await db.close()
        return

    provider = _create_provider(config)
    max_fix_cycles = config.code_review.max_fix_cycles
    fix_severities = config.code_review.fix_severities

    # ─── CODE PHASE ─────────────────────────────────────────────────
    show_info("Refinement 3: Coding...")
    alog.info("Starting coding: session=%s, atoms=%d", session_id, len(atoms))

    coded_atoms = await code_all_atoms(
        provider=provider,
        atoms=atoms,
        verbose=config.logging.verbose,
    )

    # Collect all generated file paths
    file_paths = list(set(
        a.targets[0].file for a in coded_atoms
        if a.targets and a.verdict == "pass"
    ))

    # ─── SMOKE TEST #1 ──────────────────────────────────────────────
    if config.smoke_tests.enabled and file_paths:
        show_info("Running smoke tests...")
        for fp in file_paths:
            result = await run_python_verify(fp)
            if result.passed:
                show_success(f"Syntax OK: {fp}")
            else:
                show_error(f"Syntax FAIL: {fp} — {result.output[:100]}")

    # ─── CODE REVIEW ────────────────────────────────────────────────
    if config.code_review.enabled and file_paths:
        for cycle in range(max_fix_cycles):
            show_info(f"Code review cycle {cycle + 1}/{max_fix_cycles}...")

            review_result, fix_atoms = await review_code(
                provider=provider,
                file_paths=file_paths,
                atoms=coded_atoms,
                fix_severities=fix_severities,
            )

            _show_review_result(review_result)

            if not fix_atoms:
                show_success("Code review passed — no fixes needed ✅")
                break

            show_warning(f"Review found {len(fix_atoms)} issues to fix")
            show_atom_plan(fix_atoms)

            if not confirm_action(f"Apply {len(fix_atoms)} fix atoms?"):
                show_info("Skipping fixes.")
                break

            # Code the fix atoms
            show_info(f"Coding {len(fix_atoms)} fix atoms...")
            fix_results = await code_all_atoms(
                provider=provider,
                atoms=fix_atoms,
                verbose=config.logging.verbose,
            )
            coded_atoms.extend(fix_results)

            # Store fix atoms in DB
            for fa in fix_results:
                file_target = fa.targets[0].file if fa.targets else "unknown"
                ast_node_id = fa.targets[0].ast_node_id if fa.targets else "unknown"
                node_type = fa.targets[0].node_type if fa.targets else "Module"
                await db.insert_atomic_task(
                    task_id=fa.id,
                    todo_id=fa.todo_id,
                    session_id=session_id,
                    order_idx=fa.order,
                    file_target=file_target,
                    ast_node_id=ast_node_id,
                    node_type=node_type,
                    task_type=fa.intent.type.value,
                    description=fa.intent.description,
                    expected_behaviour=fa.intent.expected_behaviour,
                )
                await db.update_atom_verdict(fa.id, fa.verdict, fa.verdict_reason)

            # Smoke test again after fixes
            if config.smoke_tests.enabled:
                show_info("Re-running smoke tests after fixes...")
                for fp in file_paths:
                    result = await run_python_verify(fp)
                    if result.passed:
                        show_success(f"Syntax OK: {fp}")
                    else:
                        show_error(f"Syntax FAIL: {fp}")
        else:
            show_warning(f"Max fix cycles ({max_fix_cycles}) reached")

    # ─── UPDATE DB WITH RESULTS ─────────────────────────────────────
    passed = sum(1 for a in coded_atoms if a.verdict == "pass")
    failed = sum(1 for a in coded_atoms if a.verdict == "fail")

    for atom in coded_atoms:
        await db.update_atom_verdict(atom.id, atom.verdict, atom.verdict_reason)
        if atom.diff:
            await db.update_atom_diff(atom.id, atom.diff)

    status = "success" if failed == 0 else "partial" if passed > 0 else "failed"
    await db.update_session_result(session_id, status, passed, failed)
    await db.close()

    show_session_summary(
        session_id=session_id,
        status=status,
        atoms_passed=passed,
        atoms_failed=failed,
        provider=provider.get_provider_name(),
        model=provider.get_model_name(),
    )
    alog.info("Coding complete: status=%s, passed=%d, failed=%d", status, passed, failed)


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


# ─── Config Submenus ────────────────────────────────────────────────────

def _config_menu(config: AutomicConfig) -> AutomicConfig:
    """Handle the configuration submenu."""
    while True:
        show_current_config_value("Provider", config.provider.default)
        model = getattr(getattr(config.provider, config.provider.default), "model", "unknown")
        show_current_config_value("Model", model)
        show_current_config_value("Verbose", str(config.logging.verbose))

        choice = show_menu("Configuration", {
            "1": "Model",
            "2": "Provider",
            "3": "Verbose",
            "4": "Git",
            "5": "Code Review",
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


# ─── Interactive Menu Loop ───────────────────────────────────────────────

def _interactive_menu() -> None:
    """Run the interactive menu loop with 3-refinement cycle."""
    config = load_config()
    alog = AutomicLogger(config.logging.log_dir, config.logging.verbose)

    show_banner()

    while True:
        choice = show_menu("Main Menu", {
            "1": "Create Plan from TODO.md (Scope → Atomize)",
            "2": "Start Coding (Code → Test → Review)",
            "3": "See Past Coding Sessions",
            "4": "Check Task Status",
            "9": "Config",
        })

        if choice == "0":
            show_info("Goodbye! 👋")
            alog.rotate()
            break
        elif choice == "1":
            asyncio.run(_do_create_plan_interactive(config, alog))
        elif choice == "2":
            asyncio.run(_do_start_coding_interactive(config, alog))
        elif choice == "3":
            asyncio.run(_do_view_sessions(config))
        elif choice == "4":
            asyncio.run(_do_status(config))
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
    """Run the full 3-refinement pipeline: scope → atomize → code → review."""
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
        config.code_review.enabled = False
    if no_tests:
        config.smoke_tests.enabled = False

    alog = AutomicLogger(config.logging.log_dir, config.logging.verbose)
    show_banner()

    mode_str = "CI/CD" if cicd else "Manual"
    model_name = getattr(getattr(config.provider, config.provider.default), "model", "?")
    show_info(f"Mode: {mode_str} | Provider: {config.provider.default} | Model: {model_name}")

    async def _run_pipeline():
        llm = _create_provider(config)

        # R1+R2: Plan
        show_info("Phase 1: Planning (Scope + Atomize)...")
        plan = await create_plan(
            provider=llm,
            todo_path=config.input_files.todo,
            direction_path=config.input_files.direction,
            guidance_path=config.input_files.guidance,
        )

        if not plan.atoms:
            show_error("No atoms generated.")
            return

        show_success(f"Generated {len(plan.atoms)} atomic tasks")
        show_atom_plan(plan.atoms)

        # Save plan to DB
        db = AutomicDB(config.db.path)
        await db.initialize()
        await db.insert_session(plan.session_id, "cicd" if cicd else "manual",
                                 llm.get_provider_name(), llm.get_model_name(), alog.get_log_path())
        await db.insert_todo(plan.todo_id, "TODO.md tasks", config.input_files.todo)
        for atom in plan.atoms:
            ft = atom.targets[0].file if atom.targets else "unknown"
            ani = atom.targets[0].ast_node_id if atom.targets else "unknown"
            nt = atom.targets[0].node_type if atom.targets else "Module"
            await db.insert_atomic_task(atom.id, plan.todo_id, plan.session_id,
                                         atom.order, ft, ani, nt, atom.intent.type.value,
                                         atom.intent.description, atom.intent.expected_behaviour)

        if dry_run:
            show_info("Dry run — stopping after plan phase.")
            await db.close()
            return

        # R3: Code + Review
        show_info("Phase 2: Coding...")
        coded = await code_all_atoms(llm, plan.atoms, config.logging.verbose)

        file_paths = list(set(a.targets[0].file for a in coded if a.targets and a.verdict == "pass"))

        # Smoke test
        if config.smoke_tests.enabled:
            for fp in file_paths:
                res = await run_python_verify(fp)
                show_success(f"Syntax OK: {fp}") if res.passed else show_error(f"Syntax FAIL: {fp}")

        # Code review + fix cycle
        if config.code_review.enabled and file_paths:
            for cycle in range(config.code_review.max_fix_cycles):
                review_result, fix_atoms = await review_code(llm, file_paths, coded, config.code_review.fix_severities)
                _show_review_result(review_result)
                if not fix_atoms:
                    break
                show_info(f"Applying {len(fix_atoms)} fixes (cycle {cycle+1})...")
                fixes = await code_all_atoms(llm, fix_atoms, config.logging.verbose)
                coded.extend(fixes)

        # Update DB
        passed = sum(1 for a in coded if a.verdict == "pass")
        failed = sum(1 for a in coded if a.verdict == "fail")
        for a in coded:
            await db.update_atom_verdict(a.id, a.verdict, a.verdict_reason)
            if a.diff:
                await db.update_atom_diff(a.id, a.diff)
        status = "success" if failed == 0 else "partial" if passed > 0 else "failed"
        await db.update_session_result(plan.session_id, status, passed, failed)
        await db.close()

        show_session_summary(plan.session_id, status, passed, failed,
                              llm.get_provider_name(), llm.get_model_name())

    asyncio.run(_run_pipeline())
    alog.rotate()


@app.command()
def status() -> None:
    """Show all TODOs and their atomic task states from the DB."""
    config = load_config()
    asyncio.run(_do_status(config))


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


if __name__ == "__main__":
    app()
