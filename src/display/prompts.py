"""
Interactive menu system for AutomicCoder.

Numbered menus with nested submenus for configuration.
Uses Rich for styled prompts.
"""

import logging
from rich.console import Console
from rich.panel import Panel
from rich import box

logger = logging.getLogger(__name__)
console = Console()


def show_menu(title: str, options: dict[str, str], back_label: str = "Exit") -> str:
    """
    Display a numbered menu and get user's selection.

    Args:
        title: Menu title to display.
        options: Dict mapping key strings (e.g., '1', '2', '9') to display labels.
        back_label: Label for the '0' option (default: 'Exit').

    Returns:
        The selected key string (e.g., '1', '2', '0').
    """
    console.print()
    console.print(f"  [bold cyan]{title}[/]")
    console.print(f"  [dim]{'─' * len(title)}[/]")

    # Display numbered options (sorted, but '0' always last)
    sorted_keys = sorted(k for k in options if k != "0")
    for key in sorted_keys:
        emoji = _get_emoji(key, options[key])
        console.print(f"  [bold cyan]{key}[/]. {emoji} {options[key]}")

    console.print(f"  [bold cyan]0[/]. 🚪 {back_label}")
    console.print()

    # Get input
    while True:
        choice = console.input("  [bold]Select [0-9]: [/]").strip()
        if choice in options or choice == "0":
            logger.debug("Menu '%s' — user selected: %s", title, choice)
            return choice
        console.print("  [red]Invalid choice. Try again.[/]")


def _get_emoji(key: str, label: str) -> str:
    """Get an emoji based on the menu option content."""
    label_lower = label.lower()
    if "create" in label_lower or "atomic" in label_lower or "plan" in label_lower:
        return "📋"
    if "code" in label_lower or "start" in label_lower or "coding" in label_lower:
        return "⚡"
    if "session" in label_lower or "past" in label_lower or "history" in label_lower:
        return "📊"
    if "log" in label_lower:
        return "📜"
    if "status" in label_lower:
        return "🔍"
    if "config" in label_lower:
        return "⚙️ "
    if "model" in label_lower:
        return "🤖"
    if "provider" in label_lower:
        return "🔌"
    if "verbose" in label_lower:
        return "📢"
    if "git" in label_lower:
        return "🌿"
    if "minimax" in label_lower:
        return "🟠"
    if "anthropic" in label_lower or "claude" in label_lower:
        return "🟣"
    return "▸"


def confirm_action(message: str, default: bool = True) -> bool:
    """
    Ask user for yes/no confirmation.

    Args:
        message: The confirmation prompt.
        default: Default value if user just presses Enter.

    Returns:
        True if confirmed, False otherwise.
    """
    suffix = "[Y/n]" if default else "[y/N]"
    response = console.input(f"  {message} {suffix}: ").strip().lower()

    if not response:
        return default
    return response in ("y", "yes")


def show_current_config_value(label: str, value: str) -> None:
    """
    Display the current configuration value inline.

    Args:
        label: Setting name.
        value: Current value.
    """
    console.print(f"  [dim]Current:[/] [bold]{label}[/] = [cyan]{value}[/]")
