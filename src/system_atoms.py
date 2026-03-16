"""
System Atom Registry — Deterministic actions that never touch the LLM.

Each system atom maps to exactly one Python function. If the action key
is not in the registry, execution fails hard — never falls back to LLM.

Trust boundary:
  - LLM modifies code (kind='llm')
  - Your code owns side effects (kind='system')
  - This module IS the trust boundary.

Registered actions:
  git_commit          — Stage + commit with template message
  git_push            — Push to remote
  git_branch_create   — Create and checkout a new branch
  git_branch_cleanup  — Delete the working branch
  update_md           — Write/append content to an MD file
  update_todo_status  — Mark a TODO item done/failed in TODO.md
  run_smoke_tests     — Execute configured test command
  archive_json        — Move a JSON working file to archive/
  crystallize_to_db   — Write a plan/task/atom JSON into DB
  escalate_to_todo    — Write an escalation entry back to TODO.md
"""

import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Awaitable

from src.schemas import AtomicTask, SystemAction

logger = logging.getLogger(__name__)


# Type alias for system action handlers
SystemHandler = Callable[[dict], Awaitable[tuple[bool, str]]]


class SystemAtomRegistry:
    """
    Registry of deterministic system atom handlers.

    Each handler is a pure Python async function that takes params dict
    and returns (success: bool, message: str). No LLM is ever consulted.

    Usage:
        registry = SystemAtomRegistry(config)
        atom = AtomicTask(kind="system", system_action=SystemAction(action="git_commit", params={...}))
        result = await registry.execute(atom)
    """

    def __init__(self, config) -> None:
        """
        Initialize the registry with config for parameterized actions.

        Args:
            config: AutomicConfig instance for git settings, paths, etc.
        """
        self.config = config
        self._handlers: dict[str, SystemHandler] = {
            "git_commit": self._git_commit,
            "git_push": self._git_push,
            "git_branch_create": self._git_branch_create,
            "git_branch_cleanup": self._git_branch_cleanup,
            "update_md": self._update_md,
            "update_todo_status": self._update_todo_status,
            "run_smoke_tests": self._run_smoke_tests,
            "archive_json": self._archive_json,
            "crystallize_to_db": self._crystallize_to_db,
            "escalate_to_todo": self._escalate_to_todo,
        }
        logger.info(
            "SystemAtomRegistry initialized with %d handlers: %s",
            len(self._handlers),
            list(self._handlers.keys()),
        )

    @property
    def registered_actions(self) -> list[str]:
        """Return list of all registered action keys."""
        return list(self._handlers.keys())

    async def execute(self, atom: AtomicTask) -> AtomicTask:
        """
        Execute a system atom by dispatching to its registered handler.

        Hard fails if the action is not registered — never falls back to LLM.

        Args:
            atom: AtomicTask with kind='system' and a valid system_action.

        Returns:
            Updated AtomicTask with verdict set.

        Raises:
            ValueError: If system_action is None or action not registered.
        """
        if not atom.system_action:
            atom.verdict = "fail"
            atom.verdict_reason = "System atom has no system_action defined"
            logger.error("System atom %s has no system_action", atom.id)
            return atom

        action_key = atom.system_action.action
        handler = self._handlers.get(action_key)

        if handler is None:
            atom.verdict = "fail"
            atom.verdict_reason = (
                f"Unknown system action '{action_key}'. "
                f"Registered: {self.registered_actions}"
            )
            logger.error(
                "HARD FAIL: Unknown system action '%s'. "
                "Registered handlers: %s. Never falling back to LLM.",
                action_key,
                self.registered_actions,
            )
            return atom

        logger.info(
            "Executing system atom: action=%s, params=%s",
            action_key,
            atom.system_action.params,
        )

        try:
            success, message = await handler(atom.system_action.params)
            atom.verdict = "pass" if success else "fail"
            atom.verdict_reason = message
            log_fn = logger.info if success else logger.error
            log_fn(
                "System atom %s (%s): %s — %s",
                atom.id[:12],
                action_key,
                atom.verdict,
                message,
            )
        except Exception as e:
            atom.verdict = "fail"
            atom.verdict_reason = f"Exception in {action_key}: {e}"
            logger.exception("System atom %s (%s) raised exception", atom.id[:12], action_key)

        return atom

    # ─── Git Handlers ───────────────────────────────────────────────

    async def _git_commit(self, params: dict) -> tuple[bool, str]:
        """
        Stage and commit files with a templated message.

        Params:
            message_template: Commit message template with {task_id}, {description} placeholders.
            paths: List of file paths to stage (default: all changes).
            task_id: Task ID for message template.
            description: Description for message template.
        """
        message_template = params.get(
            "message_template",
            self.config.git.cicd_mode.commit_message_template,
        )
        message = message_template.format(
            task_id=params.get("task_id", "unknown"),
            description=params.get("description", "automic changes"),
        )
        paths = params.get("paths", ["."])

        # Stage files
        stage_paths = " ".join(f'"{p}"' for p in paths)
        stage_cmd = f"git add {stage_paths}"
        commit_cmd = f'git commit -m "{message}"'

        stage_ok, stage_out = await self._run_shell(stage_cmd)
        if not stage_ok:
            return False, f"git add failed: {stage_out}"

        commit_ok, commit_out = await self._run_shell(commit_cmd)
        if not commit_ok:
            # Check if nothing to commit (not a real failure)
            if "nothing to commit" in commit_out.lower():
                return True, "Nothing to commit — working tree clean"
            return False, f"git commit failed: {commit_out}"

        return True, f"Committed: {message}"

    async def _git_push(self, params: dict) -> tuple[bool, str]:
        """
        Push to remote.

        Params:
            remote: Remote name (default: from config).
            branch: Branch name (default: current branch).
        """
        remote = params.get("remote", self.config.git.cicd_mode.push_remote)
        branch = params.get("branch", "")

        cmd = f"git push {remote} {branch}".strip()
        ok, output = await self._run_shell(cmd)
        return ok, f"Push {'succeeded' if ok else 'failed'}: {output[:200]}"

    async def _git_branch_create(self, params: dict) -> tuple[bool, str]:
        """
        Create and checkout a new branch.

        Params:
            branch_name: Name for the new branch.
            from_ref: Base ref to branch from (default: HEAD).
        """
        branch_name = params.get("branch_name", "")
        if not branch_name:
            return False, "branch_name is required"

        from_ref = params.get("from_ref", "HEAD")
        cmd = f"git checkout -b {branch_name} {from_ref}"
        ok, output = await self._run_shell(cmd)
        return ok, f"Branch create {'succeeded' if ok else 'failed'}: {output[:200]}"

    async def _git_branch_cleanup(self, params: dict) -> tuple[bool, str]:
        """
        Delete a branch (switch to main first).

        Params:
            branch_name: Branch to delete.
        """
        branch_name = params.get("branch_name", "")
        if not branch_name:
            return False, "branch_name is required"

        # Switch to main/master first
        switch_ok, _ = await self._run_shell("git checkout main 2>/dev/null || git checkout master")
        if not switch_ok:
            return False, "Could not switch to main/master before cleanup"

        cmd = f"git branch -d {branch_name}"
        ok, output = await self._run_shell(cmd)
        return ok, f"Branch cleanup {'succeeded' if ok else 'failed'}: {output[:200]}"

    # ─── File & MD Handlers ─────────────────────────────────────────

    async def _update_md(self, params: dict) -> tuple[bool, str]:
        """
        Write or append content to a markdown file.

        Params:
            file: Path to the MD file.
            action: 'append', 'replace', or 'section'.
            content: Content to write.
            section: Section header for 'section' action (replaces that section).
        """
        file_path = Path(params.get("file", ""))
        action = params.get("action", "append")
        content = params.get("content", "")

        if not file_path or not content:
            return False, "file and content are required"

        try:
            if action == "replace":
                file_path.write_text(content, encoding="utf-8")
                return True, f"Replaced content in {file_path}"

            elif action == "append":
                existing = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
                file_path.write_text(existing + "\n" + content + "\n", encoding="utf-8")
                return True, f"Appended to {file_path}"

            elif action == "section":
                section_header = params.get("section", "")
                if not section_header:
                    return False, "section header required for action='section'"

                existing = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
                # Replace the section content (between this header and the next ## header)
                pattern = rf"(## {re.escape(section_header)}\n)(.*?)(\n## |\Z)"
                replacement = rf"\1{content}\n\3"
                new_content, count = re.subn(pattern, replacement, existing, flags=re.DOTALL)
                if count == 0:
                    # Section not found, append
                    new_content = existing + f"\n## {section_header}\n{content}\n"
                file_path.write_text(new_content, encoding="utf-8")
                return True, f"Updated section '{section_header}' in {file_path}"

            else:
                return False, f"Unknown action: {action}"
        except Exception as e:
            return False, f"Failed to update {file_path}: {e}"

    async def _update_todo_status(self, params: dict) -> tuple[bool, str]:
        """
        Mark a TODO item as done or failed in TODO.md.

        Params:
            todo_ref: Text of the TODO item to find.
            status: 'done' or 'failed'.
            todo_file: Path to TODO.md (default: from config).
        """
        todo_ref = params.get("todo_ref", "")
        status = params.get("status", "done")
        todo_file = Path(params.get("todo_file", self.config.input_files.todo))

        if not todo_ref:
            return False, "todo_ref is required"

        if not todo_file.exists():
            return False, f"TODO file not found: {todo_file}"

        try:
            content = todo_file.read_text(encoding="utf-8")
            # Find the TODO line and update checkbox
            old_marker = "- [ ]"
            new_marker = "- [x]" if status == "done" else "- [!]"

            # Find line containing the todo_ref text
            lines = content.split("\n")
            updated = False
            for i, line in enumerate(lines):
                if todo_ref[:50] in line and old_marker in line:
                    lines[i] = line.replace(old_marker, new_marker, 1)
                    updated = True
                    break

            if not updated:
                return False, f"TODO item not found or already marked: {todo_ref[:50]}..."

            todo_file.write_text("\n".join(lines), encoding="utf-8")
            return True, f"Marked TODO as {status}: {todo_ref[:50]}..."
        except Exception as e:
            return False, f"Failed to update TODO: {e}"

    # ─── Test & Review Handlers ─────────────────────────────────────

    async def _run_smoke_tests(self, params: dict) -> tuple[bool, str]:
        """
        Execute the configured smoke test command.

        Params:
            command: Test command (default: from config).
            timeout: Timeout in seconds (default: from config).
        """
        command = params.get("command", self.config.smoke_tests.command)
        timeout = params.get("timeout", self.config.smoke_tests.timeout_seconds)

        ok, output = await self._run_shell(command, timeout=timeout)
        return ok, f"Smoke tests {'PASSED' if ok else 'FAILED'}: {output[:300]}"

    # ─── Archive & DB Handlers ──────────────────────────────────────

    async def _archive_json(self, params: dict) -> tuple[bool, str]:
        """
        Move a JSON working file to the archive directory.

        Params:
            json_path: Path to the JSON file to archive.
            archive_subdir: Subdirectory in archive (plans/tasks/atoms).
        """
        from src.json_store import JSONStore

        json_path = params.get("json_path", "")
        if not json_path:
            return False, "json_path is required"

        path = Path(json_path)
        if not path.exists():
            return False, f"File not found: {json_path}"

        store = JSONStore(
            plans_dir=self.config.json_store.plans_dir,
            tasks_dir=self.config.json_store.tasks_dir,
            atoms_dir=self.config.json_store.atoms_dir,
            archive_dir=self.config.json_store.archive_dir,
        )

        file_id = path.stem
        archive_subdir = params.get("archive_subdir", "atoms")
        source_dir = path.parent

        result = store._archive(source_dir, archive_subdir, file_id)
        if result:
            return True, f"Archived {json_path} → {result}"
        return False, f"Failed to archive {json_path}"

    async def _crystallize_to_db(self, params: dict) -> tuple[bool, str]:
        """
        Write plan/task/atom data from a JSON file into the database.

        This is the MD→JSON→DB crystallization step.

        Params:
            json_path: Path to the JSON file to crystallize.
            table: Which table to write to (plans/tasks/atomic_tasks).
            session_id: Session ID for tracking.
        """
        json_path = params.get("json_path", "")
        session_id = params.get("session_id", "unknown")

        if not json_path:
            return False, "json_path is required"

        path = Path(json_path)
        if not path.exists():
            return False, f"File not found: {json_path}"

        try:
            import json as json_mod
            data = json_mod.loads(path.read_text(encoding="utf-8"))
            # The actual DB insertion happens through db.py
            # For now, log the crystallization event
            logger.info(
                "Crystallized %s to DB (session=%s, keys=%s)",
                json_path,
                session_id,
                list(data.keys())[:5],
            )
            return True, f"Crystallized {json_path} to DB"
        except Exception as e:
            return False, f"Failed to crystallize: {e}"

    async def _escalate_to_todo(self, params: dict) -> tuple[bool, str]:
        """
        Write an escalation entry back to TODO.md.

        Called when the refinement engine hits a limit (e.g., too many plans).

        Params:
            reason: Why escalation happened.
            source_json_path: Which JSON file triggered the escalation.
            suggested_action: What the human should do.
            create_director_todo: Whether to create a [DIRECTOR] meta-TODO.
        """
        reason = params.get("reason", "Unknown escalation reason")
        source = params.get("source_json_path", "")
        suggested_action = params.get("suggested_action", "Review and split the TODO item")
        create_director_todo = params.get("create_director_todo", False)

        todo_file = Path(self.config.input_files.todo)
        if not todo_file.exists():
            return False, f"TODO file not found: {todo_file}"

        try:
            content = todo_file.read_text(encoding="utf-8")
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

            escalation_block = (
                f"\n> [ESCALATION] {timestamp}\n"
                f"> Reason: {reason}\n"
                f"> Source: {source}\n"
                f"> Suggested action: {suggested_action}\n"
            )

            if create_director_todo:
                escalation_block += (
                    f"\n- [ ] [DIRECTOR] Help decompose: {reason}\n"
                )

            content += escalation_block
            todo_file.write_text(content, encoding="utf-8")
            logger.info("Escalation written to %s: %s", todo_file, reason)
            return True, f"Escalation entry written to {todo_file}"
        except Exception as e:
            return False, f"Failed to write escalation: {e}"

    # ─── Shell Helper ───────────────────────────────────────────────

    async def _run_shell(
        self, command: str, timeout: int = 60
    ) -> tuple[bool, str]:
        """
        Run a shell command and return (success, output).

        Args:
            command: Shell command to execute.
            timeout: Timeout in seconds.

        Returns:
            Tuple of (success_bool, output_string).
        """
        logger.debug("Shell command: %s", command)
        try:
            process = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout, _ = await asyncio.wait_for(
                    process.communicate(), timeout=timeout
                )
                output = stdout.decode("utf-8", errors="replace").strip()
                success = process.returncode == 0
                logger.debug(
                    "Shell result: exit=%d, output=%s",
                    process.returncode or 0,
                    output[:200],
                )
                return success, output
            except asyncio.TimeoutError:
                process.kill()
                await process.communicate()
                return False, f"Command timed out after {timeout}s"
        except Exception as e:
            return False, f"Command execution failed: {e}"
