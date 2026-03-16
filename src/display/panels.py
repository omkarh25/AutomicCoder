"""
Rich display panels for AutomicCoder.

ASCII banner, atom plan tables, thinking traces, tool calls, and diffs.
"""

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich import box

from src import __version__

console = Console()

# ─── ASCII Welcome Banner ───────────────────────────────────────────────

BANNER = r"""
   ___         __                  _      ______          __         
  / _ | __ __ / /_ ___  __ _  __ (_)____/ ____/___  ____/ /___  ____
 / __ |/ // // __// _ \/  ' \/ // __/ / /   / __ \/ __  / __ \/ __/
/_/ |_|\_,_/ \__/ \___/_/_/_/\__\__/ / /___/ /_/ / /_/ / /_/ / /   
                                      \____/\____/\__,_/\____/_/    
"""

TAGLINE = "⚛  Atomic AI-Powered Coding Agent  ⚛"


def show_banner() -> None:
    """Display the ASCII welcome banner with version and tagline."""
    banner_text = Text(BANNER, style="bold cyan")
    version_line = Text(f"v{__version__}", style="bold yellow", justify="center")
    tagline_line = Text(TAGLINE, style="bold magenta", justify="center")

    console.print()
    console.print(Panel(
        banner_text,
        subtitle=f"v{__version__} — {TAGLINE}",
        border_style="cyan",
        box=box.DOUBLE_EDGE,
        expand=False,
        padding=(0, 2),
    ))
    console.print()


# ─── Atom Plan Table ────────────────────────────────────────────────────

def show_atom_plan(atoms: list) -> None:
    """
    Display the atomic task plan as a Rich table.

    Args:
        atoms: List of AtomicTask objects (or dicts with same keys).
    """
    table = Table(
        title="📋 Atomic Task Plan",
        show_lines=True,
        box=box.ROUNDED,
        title_style="bold cyan",
    )
    table.add_column("#", style="bold cyan", width=4, justify="center")
    table.add_column("File", style="green", min_width=20)
    table.add_column("Type", style="yellow", width=10, justify="center")
    table.add_column("Description", style="white", min_width=30)
    table.add_column("Verdict", style="bold", width=8, justify="center")

    for atom in atoms:
        # Support both AtomicTask objects and dicts
        if hasattr(atom, "order"):
            order = str(atom.order)
            file_target = atom.targets[0].file if atom.targets else "—"
            # Handle all atom kinds: LLM has intent, system/gate do not
            if atom.intent is not None:
                task_type = atom.intent.type.value if hasattr(atom.intent.type, "value") else str(atom.intent.type)
                description = atom.intent.description
            elif hasattr(atom, "system_action") and atom.system_action is not None:
                task_type = "system"
                description = f"⚙️  {atom.system_action.action}"
            elif hasattr(atom, "gate_action") and atom.gate_action is not None:
                task_type = "gate"
                description = f"🚦 {atom.gate_action.gate_type}"
            else:
                task_type = str(getattr(atom, "kind", "—"))
                description = "—"
            verdict = atom.verdict
        else:
            order = str(atom.get("order_idx", atom.get("order", "?")))
            file_target = atom.get("file_target", "—")
            task_type = atom.get("task_type", "—")
            description = atom.get("description", "—")
            verdict = atom.get("verdict", "pending")

        # Color the verdict
        verdict_style = {
            "pass": "[bold green]✅ PASS[/]",
            "fail": "[bold red]❌ FAIL[/]",
            "pending": "[dim]⏳[/]",
        }.get(verdict, f"[dim]{verdict}[/]")

        table.add_row(order, file_target, task_type, description, verdict_style)

    console.print()
    console.print(table)
    console.print()


# ─── Thinking Trace Panel ───────────────────────────────────────────────

def show_thinking(thinking: str) -> None:
    """
    Display the LLM's thinking/reasoning trace.

    Args:
        thinking: The thinking trace string.
    """
    # Truncate very long thinking traces for display
    display_text = thinking if len(thinking) < 2000 else thinking[:2000] + "\n\n... [truncated]"
    console.print(Panel(
        display_text,
        title="[bold yellow]🧠 Thinking Trace[/]",
        border_style="yellow",
        expand=False,
        padding=(1, 2),
    ))


# ─── Diff Panel ─────────────────────────────────────────────────────────

def show_diff(diff: str, filename: str = "changes") -> None:
    """
    Display a unified diff with syntax highlighting.

    Args:
        diff: Unified diff string.
        filename: Name to display in panel title.
    """
    console.print(Panel(
        Syntax(diff, "diff", theme="monokai", line_numbers=True),
        title=f"[bold green]📝 Diff — {filename}[/]",
        border_style="green",
        expand=True,
    ))


# ─── Code Panel ─────────────────────────────────────────────────────────

def show_code(code: str, filename: str, language: str = "python") -> None:
    """
    Display generated code with syntax highlighting.

    Args:
        code: The source code string.
        filename: File name for the panel title.
        language: Programming language for syntax highlighting.
    """
    console.print(Panel(
        Syntax(code, language, theme="monokai", line_numbers=True),
        title=f"[bold green]📄 {filename}[/]",
        border_style="green",
        expand=True,
    ))


# ─── Session Summary Panel ──────────────────────────────────────────────

def show_session_summary(
    session_id: str,
    status: str,
    atoms_passed: int,
    atoms_failed: int,
    provider: str,
    model: str,
) -> None:
    """
    Display the session result summary.

    Args:
        session_id: Session identifier.
        status: Overall session status.
        atoms_passed: Number of passed atoms.
        atoms_failed: Number of failed atoms.
        provider: LLM provider used.
        model: Model used.
    """
    status_style = {
        "success": "[bold green]✅ SUCCESS[/]",
        "partial": "[bold yellow]⚠️  PARTIAL[/]",
        "failed": "[bold red]❌ FAILED[/]",
    }.get(status, status)

    summary = (
        f"  Session:  [cyan]{session_id}[/]\n"
        f"  Status:   {status_style}\n"
        f"  Provider: [blue]{provider}[/] / [blue]{model}[/]\n"
        f"  Atoms:    [green]{atoms_passed} passed[/]  |  [red]{atoms_failed} failed[/]\n"
    )

    console.print(Panel(
        summary,
        title="[bold cyan]📊 Session Result[/]",
        border_style="cyan",
        expand=False,
        padding=(1, 2),
    ))


# ─── Sessions Table ─────────────────────────────────────────────────────

def show_sessions_table(sessions: list[dict]) -> None:
    """
    Display past coding sessions as a Rich table.

    Args:
        sessions: List of session dicts from the database.
    """
    if not sessions:
        console.print("[dim]  No sessions found.[/]\n")
        return

    table = Table(
        title="📊 Past Coding Sessions",
        show_lines=True,
        box=box.ROUNDED,
        title_style="bold cyan",
    )
    table.add_column("Session ID", style="cyan", min_width=20)
    table.add_column("Mode", style="yellow", width=8)
    table.add_column("Provider", style="blue", width=15)
    table.add_column("Model", style="blue", width=18)
    table.add_column("Status", style="bold", width=10)
    table.add_column("Pass/Fail", width=10, justify="center")
    table.add_column("Date", style="dim", width=12)

    for s in sessions:
        status_style = {
            "success": "[green]✅ OK[/]",
            "partial": "[yellow]⚠️  Part[/]",
            "failed": "[red]❌ Fail[/]",
            "in_progress": "[blue]🔄 Run[/]",
        }.get(s.get("status", ""), s.get("status", "—"))

        pf = f"[green]{s.get('atoms_passed', 0)}[/]/[red]{s.get('atoms_failed', 0)}[/]"
        date = s.get("created_at", "—")[:10]

        table.add_row(
            s.get("id", "—"),
            s.get("mode", "—"),
            s.get("provider", "—"),
            s.get("model", "—"),
            status_style,
            pf,
            date,
        )

    console.print()
    console.print(table)
    console.print()


# ─── Info / Warning / Error ─────────────────────────────────────────────

def show_info(message: str) -> None:
    """Display an info message."""
    console.print(f"  [bold cyan]ℹ[/]  {message}")

def show_success(message: str) -> None:
    """Display a success message."""
    console.print(f"  [bold green]✅[/] {message}")

def show_warning(message: str) -> None:
    """Display a warning message."""
    console.print(f"  [bold yellow]⚠️[/]  {message}")

def show_error(message: str) -> None:
    """Display an error message."""
    console.print(f"  [bold red]❌[/] {message}")
