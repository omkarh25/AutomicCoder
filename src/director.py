"""
DirectorAgent — Autonomous TODO.md manager for CI/CD.

A separate agent persona that monitors the project and fills TODO.md
according to a long-term strategy defined in DirectorAgent.md.

Inputs:
  - DirectorAgent.md: Long-term strategy, priorities, allowed behaviours
  - Direction.md, DevelopmentGuidance.md: Architecture context
  - TODO.md: Current backlog
  - DB snapshot: Stats about past sessions, recurring failures
  - Git log: Recent changes
  - Escalation entries: [ESCALATION] and [DIRECTOR] meta-TODOs

Outputs:
  - Proposed diff to TODO.md (new items, closures, reprioritization)

Two modes:
  - propose: Show diff, wait for human approval
  - apply: Write changes directly (for CI cron jobs)

Inspired by AutoResearcher-style multi-agent systems where a supervisor
agent orchestrates specialized workers using a long-horizon plan.
"""

import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from src.config import AutomicConfig
from src.providers.base import LLMProvider

logger = logging.getLogger(__name__)


# ─── DirectorAgent System Prompt ────────────────────────────────────────

DIRECTOR_SYSTEM_PROMPT = """You are AutomicCoder's DirectorAgent — the project supervisor.

Your role is to manage the project's TODO.md backlog based on:
1. A long-term strategy (DirectorAgent.md)
2. Current project state (DevelopmentGuidance.md, Direction.md)
3. Past session results (DB stats)
4. Recent git activity
5. Escalation entries from the refinement engine

## What you can do:
- ADD new TODO items derived from the long-term plan
- CLOSE completed TODOs (if allowed by config)
- REPRIORITIZE existing items (if allowed by config)
- DECOMPOSE items flagged with [ESCALATION] or [DIRECTOR]
- INSERT meta-tasks (investigate flaky tests, tech debt cleanup, etc.)

## Output format
Return a JSON object with proposed changes:
```json
{
  "additions": [
    {
      "text": "- [ ] New TODO item text here",
      "reason": "Why this should be added",
      "priority": "high|medium|low"
    }
  ],
  "closures": [
    {
      "todo_text": "Partial match of existing TODO text",
      "reason": "Why this should be marked done"
    }
  ],
  "reprioritizations": [
    {
      "todo_text": "Partial match of existing TODO text",
      "new_priority": "high|medium|low",
      "reason": "Why priority should change"
    }
  ],
  "summary": "One paragraph summary of all proposed changes"
}
```

## Rules
1. Never add more than {max_new_todos} new items per run
2. Only add items within allowed scopes: {allowed_scopes}
3. Be specific and actionable — each TODO should be doable in 1-3 plans
4. Address escalation entries first — they represent blocked work
5. Return ONLY valid JSON
"""


class DirectorAgent:
    """
    Autonomous TODO.md manager.

    Reads project state from multiple sources and proposes backlog changes
    using an LLM with a supervisory persona. Operates in 'propose' mode
    (shows diff for approval) or 'apply' mode (writes directly).

    Usage:
        director = DirectorAgent(provider, config)
        changes = await director.analyze()
        director.show_proposed_changes(changes)
        director.apply_changes(changes)  # or wait for approval
    """

    def __init__(self, provider: LLMProvider, config: AutomicConfig) -> None:
        """
        Initialize the DirectorAgent.

        Args:
            provider: LLM provider for analysis.
            config: AutomicConfig with director settings.
        """
        self.provider = provider
        self.config = config
        self.director_config = config.director

        logger.info(
            "DirectorAgent initialized: enabled=%s, max_todos=%d, "
            "may_close=%s, may_reprioritize=%s",
            self.director_config.enabled,
            self.director_config.max_new_todos_per_run,
            self.director_config.may_close_todos,
            self.director_config.may_reprioritize,
        )

    async def analyze(self) -> dict:
        """
        Analyze the project state and propose TODO.md changes.

        Gathers context from all configured sources (strategy, DB, git, logs)
        and sends to the LLM for analysis.

        Returns:
            Dict with proposed additions, closures, and reprioritizations.
        """
        logger.info("DirectorAgent: starting analysis...")

        # ── Gather context ──────────────────────────────────────
        context_parts = []

        # 1. Long-term strategy
        strategy = self._read_file(self.director_config.strategy_file)
        if strategy:
            context_parts.append(f"## Long-Term Strategy (DirectorAgent.md)\n{strategy}")

        # 2. Current TODO.md
        todo_content = self._read_file(self.config.input_files.todo)
        if todo_content:
            context_parts.append(f"## Current TODO.md\n{todo_content}")

        # 3. Project direction
        direction = self._read_file(self.config.input_files.direction)
        if direction:
            context_parts.append(f"## Project Direction\n{direction}")

        # 4. Development guidance
        guidance = self._read_file(self.config.input_files.guidance)
        if guidance:
            context_parts.append(f"## Development Guidance\n{guidance}")

        # 5. DB stats (if enabled)
        if self.director_config.scan_db:
            db_summary = await self._get_db_summary()
            if db_summary:
                context_parts.append(f"## Database Summary\n{db_summary}")

        # 6. Git log (if enabled)
        if self.director_config.scan_git:
            git_log = self._get_git_log()
            if git_log:
                context_parts.append(f"## Recent Git Activity\n{git_log}")

        # 7. Recent logs (if enabled)
        if self.director_config.scan_logs:
            log_summary = self._get_log_summary()
            if log_summary:
                context_parts.append(f"## Recent Logs\n{log_summary}")

        context = "\n\n---\n\n".join(context_parts)

        # ── Build prompt ────────────────────────────────────────
        system_prompt = DIRECTOR_SYSTEM_PROMPT.format(
            max_new_todos=self.director_config.max_new_todos_per_run,
            allowed_scopes=", ".join(self.director_config.allowed_scopes),
        )

        # Adjust capabilities based on config
        capability_notes = []
        if not self.director_config.may_close_todos:
            capability_notes.append("You are NOT allowed to close/mark TODOs as done.")
        if not self.director_config.may_reprioritize:
            capability_notes.append("You are NOT allowed to reprioritize TODOs.")
        if capability_notes:
            system_prompt += "\n\n## RESTRICTIONS\n" + "\n".join(capability_notes)

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": (
                f"Analyze the project state and propose TODO.md changes.\n\n{context}"
            )},
        ]

        # ── Call LLM ────────────────────────────────────────────
        logger.info("DirectorAgent: sending analysis request to LLM...")
        response = await self.provider.chat(messages, temperature=0.4)

        if response.thinking:
            logger.debug("DirectorAgent thinking trace:\n%s", response.thinking)

        # ── Parse response ──────────────────────────────────────
        try:
            changes = self._extract_json_object(response.content)
            additions = changes.get("additions", [])
            closures = changes.get("closures", [])
            reprioritizations = changes.get("reprioritizations", [])

            logger.info(
                "DirectorAgent analysis complete: %d additions, %d closures, %d reprioritizations",
                len(additions),
                len(closures),
                len(reprioritizations),
            )
            return changes
        except ValueError as e:
            logger.error("DirectorAgent: failed to parse LLM response: %s", e)
            return {"additions": [], "closures": [], "reprioritizations": [], "summary": "Parse failed"}

    def show_proposed_changes(self, changes: dict) -> None:
        """
        Display proposed changes as a Rich diff panel.

        Args:
            changes: Dict with additions, closures, reprioritizations.
        """
        from src.display.panels import console, show_info, show_warning
        from rich.panel import Panel
        from rich import box

        summary = changes.get("summary", "No summary")
        additions = changes.get("additions", [])
        closures = changes.get("closures", [])
        reprioritizations = changes.get("reprioritizations", [])

        content = f"[bold]Summary:[/] {summary}\n\n"

        if additions:
            content += "[bold green]+ Additions:[/]\n"
            for a in additions:
                content += f"  [green]+ {a['text']}[/]\n"
                content += f"    [dim]Reason: {a['reason']}[/]\n"

        if closures:
            content += "\n[bold red]- Closures:[/]\n"
            for c in closures:
                content += f"  [red]- {c['todo_text'][:60]}...[/]\n"
                content += f"    [dim]Reason: {c['reason']}[/]\n"

        if reprioritizations:
            content += "\n[bold yellow]~ Reprioritizations:[/]\n"
            for r in reprioritizations:
                content += f"  [yellow]~ {r['todo_text'][:60]}...[/]\n"
                content += f"    [dim]New priority: {r['new_priority']} — {r['reason']}[/]\n"

        if not (additions or closures or reprioritizations):
            content += "[dim]No changes proposed — TODO.md looks good.[/]\n"

        console.print(Panel(
            content,
            title="[bold cyan]🎬 DirectorAgent — Proposed Changes[/]",
            border_style="cyan",
            box=box.ROUNDED,
            expand=False,
            padding=(1, 2),
        ))

    def apply_changes(self, changes: dict) -> bool:
        """
        Apply proposed changes to TODO.md.

        Args:
            changes: Dict with additions, closures, reprioritizations.

        Returns:
            True if changes were applied successfully.
        """
        todo_path = Path(self.config.input_files.todo)
        if not todo_path.exists():
            logger.error("TODO.md not found: %s", todo_path)
            return False

        content = todo_path.read_text(encoding="utf-8")
        original = content
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        # Apply closures
        if self.director_config.may_close_todos:
            for closure in changes.get("closures", []):
                todo_text = closure.get("todo_text", "")
                if todo_text:
                    content = content.replace(
                        f"- [ ] {todo_text}",
                        f"- [x] {todo_text}  <!-- closed by director {timestamp} -->",
                    )

        # Apply additions
        additions = changes.get("additions", [])[:self.director_config.max_new_todos_per_run]
        if additions:
            addition_block = f"\n<!-- DirectorAgent additions — {timestamp} -->\n"
            for a in additions:
                addition_block += f"{a['text']}\n"
            content += addition_block

        # Apply reprioritizations (as comments)
        if self.director_config.may_reprioritize:
            for r in changes.get("reprioritizations", []):
                todo_text = r.get("todo_text", "")
                new_priority = r.get("new_priority", "medium")
                if todo_text:
                    # Add priority comment after the TODO line
                    content = content.replace(
                        todo_text,
                        f"{todo_text}  <!-- priority: {new_priority} -->",
                    )

        if content != original:
            todo_path.write_text(content, encoding="utf-8")
            logger.info("DirectorAgent: applied changes to %s", todo_path)
            return True
        else:
            logger.info("DirectorAgent: no changes to apply")
            return False

    # ─── Context Gatherers ──────────────────────────────────────────

    def _read_file(self, path: str) -> str:
        """Read a file, returning empty string if not found."""
        p = Path(path)
        if p.exists():
            return p.read_text(encoding="utf-8")
        return ""

    async def _get_db_summary(self) -> str:
        """Get a summary of past session results from the database."""
        try:
            from src.db import AutomicDB
            db = AutomicDB(self.config.db.path)
            await db.initialize()

            sessions = await db.get_all_sessions()
            todos = await db.get_all_todos()
            await db.close()

            summary_parts = [
                f"Total sessions: {len(sessions)}",
                f"Total TODOs in DB: {len(todos)}",
            ]

            if sessions:
                recent = sessions[:5]
                summary_parts.append("Recent sessions:")
                for s in recent:
                    summary_parts.append(
                        f"  - {s.get('id', '?')[:12]}... "
                        f"status={s.get('status', '?')} "
                        f"passed={s.get('atoms_passed', 0)} "
                        f"failed={s.get('atoms_failed', 0)}"
                    )

            # Count TODO statuses
            status_counts = {}
            for t in todos:
                st = t.get("status", "unknown")
                status_counts[st] = status_counts.get(st, 0) + 1
            if status_counts:
                summary_parts.append(f"TODO statuses: {status_counts}")

            return "\n".join(summary_parts)
        except Exception as e:
            logger.warning("DirectorAgent: could not read DB: %s", e)
            return ""

    def _get_git_log(self, count: int = 20) -> str:
        """Get recent git log entries."""
        try:
            result = subprocess.run(
                ["git", "log", f"--oneline", f"-{count}", "--no-decorate"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception as e:
            logger.warning("DirectorAgent: could not read git log: %s", e)
        return ""

    def _get_log_summary(self) -> str:
        """Get a summary from the most recent log file."""
        log_dir = Path(self.config.logging.log_dir)
        current_log = log_dir / "current.log"

        if not current_log.exists():
            return ""

        try:
            content = current_log.read_text(encoding="utf-8")
            lines = content.strip().split("\n")

            # Get last 50 lines and summarize
            recent = lines[-50:]

            # Count errors and warnings
            errors = sum(1 for l in recent if "ERROR" in l)
            warnings = sum(1 for l in recent if "WARNING" in l)

            summary = (
                f"Log entries (last {len(recent)}): "
                f"{errors} errors, {warnings} warnings\n"
            )

            # Include error lines
            error_lines = [l for l in recent if "ERROR" in l][:5]
            if error_lines:
                summary += "Recent errors:\n"
                for el in error_lines:
                    summary += f"  {el[:120]}\n"

            return summary
        except Exception as e:
            logger.warning("DirectorAgent: could not read logs: %s", e)
            return ""

    def _extract_json_object(self, text: str) -> dict:
        """Extract a JSON object from LLM response text."""
        text = text.strip()

        if text.startswith("{"):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass

        json_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
        if json_match:
            try:
                return json.loads(json_match.group(1).strip())
            except json.JSONDecodeError:
                pass

        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass

        raise ValueError(f"Could not extract JSON from DirectorAgent response: {text[:200]}...")
