"""
ProjectRegistry — manages registered projects for AutomicCoder.

Stored in ~/.automicoder/projects.json so it persists across repo checkouts
and is shared across all AutomicCoder workspaces on the machine.

This mirrors Cline's environmentDetails injection strategy:
  - Every LLM atom call gets a ProjectSnapshot injected as context
  - Snapshot includes file tree, git HEAD, branch, detected tools
  - DirtyFile detection: if a file was edited by the user since the LLM
    last read it, it's flagged as 'stale' and re-read before the next atom

Project switching:
  POST /projects/switch  → calls registry.switch_project(project_id)
  → updates last_seen_commit + last_opened
  → re-renders the project context bar in the topbar via HTMX

Dirty file detection:
  The registry maintains a per-project file mtime cache.
  Before each LLM atom, call registry.get_dirty_files(project_id, read_times)
  where read_times = {path: timestamp_ms} for files the LLM has read.
  Returns list of DirtyFile objects the executor should re-read.
"""

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from src.schemas import ProjectEntry, ProjectSnapshot, DirtyFile

logger = logging.getLogger(__name__)

# ─── Config Directory ───────────────────────────────────────────────────

AUTOMICODER_CONFIG_DIR = Path.home() / ".automicoder"
PROJECTS_FILE = AUTOMICODER_CONFIG_DIR / "projects.json"

# Tools to probe for in the project environment
PROBE_TOOLS = [
    "git", "python", "python3", "pip", "pip3", "node", "npm", "yarn", "pnpm",
    "docker", "kubectl", "cargo", "go", "make", "sqlite3", "psql", "redis-cli",
    "uvicorn", "fastapi", "pytest", "ruff", "mypy",
]

# File patterns that indicate tech stack
STACK_SIGNALS: dict[str, list[str]] = {
    "nextjs":      ["next.config.js", "next.config.ts", "next.config.mjs"],
    "react":       ["package.json"],  # refined by content check
    "typescript":  ["tsconfig.json"],
    "python":      ["pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"],
    "fastapi":     ["requirements.txt"],  # refined by content check
    "django":      ["manage.py"],
    "flask":       ["wsgi.py", "app.py"],
    "rust":        ["Cargo.toml"],
    "go":          ["go.mod"],
    "docker":      ["Dockerfile", "docker-compose.yml", "docker-compose.yaml"],
    "sqlite":      ["*.db", "*.sqlite", "*.sqlite3"],
    "htmx":        ["index.html"],  # refined by content check
}


class ProjectRegistry:
    """
    Registry of projects known to AutomicCoder.

    Reads and writes ~/.automicoder/projects.json.
    Provides project scanning (git, file tree, tools) and dirty file detection.

    Usage:
        registry = ProjectRegistry()
        entry = registry.register_project("/Users/me/Desktop/MyApp")
        snapshot = registry.snapshot_project(entry.project_id)
        # inject snapshot into every LLM atom call
    """

    def __init__(self) -> None:
        """
        Initialize the registry, creating ~/.automicoder/ if needed.
        """
        AUTOMICODER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if not PROJECTS_FILE.exists():
            PROJECTS_FILE.write_text("[]", encoding="utf-8")
            logger.info("ProjectRegistry: created empty projects.json at %s", PROJECTS_FILE)
        logger.info("ProjectRegistry initialized from %s", PROJECTS_FILE)

    # ─── Persistence ─────────────────────────────────────────────────

    def _load_all(self) -> list[ProjectEntry]:
        """
        Load all project entries from ~/.automicoder/projects.json.

        Returns:
            List of ProjectEntry objects.
        """
        try:
            raw = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
            return [ProjectEntry.model_validate(p) for p in raw]
        except Exception as exc:
            logger.error("ProjectRegistry: failed to load projects.json: %s", exc)
            return []

    def _save_all(self, projects: list[ProjectEntry]) -> None:
        """
        Overwrite projects.json with the given list.

        Args:
            projects: Full list of ProjectEntry objects to persist.
        """
        try:
            data = [p.model_dump(mode="json") for p in projects]
            PROJECTS_FILE.write_text(
                json.dumps(data, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            logger.debug("ProjectRegistry: saved %d projects", len(projects))
        except Exception as exc:
            logger.error("ProjectRegistry: failed to save projects.json: %s", exc)

    # ─── CRUD ────────────────────────────────────────────────────────

    def register_project(self, cwd: str) -> ProjectEntry:
        """
        Register a project directory, or update it if already registered.

        Scans the directory for:
          - git remote + HEAD commit
          - tech stack signals (file presence)
          - available CLI tools
          - env file presence

        Idempotent: re-registering an existing project updates its metadata.

        Args:
            cwd: Absolute path to the project root directory.

        Returns:
            The created or updated ProjectEntry.
        """
        cwd_path = Path(cwd).resolve()
        if not cwd_path.exists():
            raise ValueError(f"Project directory does not exist: {cwd}")

        projects = self._load_all()

        # Check if already registered by cwd
        existing = next((p for p in projects if Path(p.cwd).resolve() == cwd_path), None)

        if existing:
            logger.info("ProjectRegistry: updating existing project %s", existing.project_id)
            entry = existing
        else:
            entry = ProjectEntry(
                name=cwd_path.name,
                cwd=str(cwd_path),
            )
            logger.info("ProjectRegistry: registering new project %s at %s", entry.project_id, cwd)

        # Scan and update metadata
        entry.cwd = str(cwd_path)
        entry.name = cwd_path.name
        entry.git_remote = self._detect_git_remote(cwd_path)
        entry.primary_branch = self._detect_primary_branch(cwd_path)
        entry.last_seen_commit = self._get_git_head(cwd_path)
        entry.tech_stack = self._detect_tech_stack(cwd_path)
        entry.detected_tools = self._detect_tools(cwd_path)
        entry.env_file = self._detect_env_file(cwd_path)
        entry.last_opened = time.time() * 1000

        # Upsert
        if existing:
            projects = [entry if p.project_id == entry.project_id else p for p in projects]
        else:
            projects.append(entry)

        self._save_all(projects)
        logger.info(
            "ProjectRegistry: registered %s (id=%s, stack=%s)",
            entry.name,
            entry.project_id,
            entry.tech_stack,
        )
        return entry

    def get_project(self, project_id: str) -> Optional[ProjectEntry]:
        """
        Get a project by its stable project_id.

        Args:
            project_id: The stable project ID.

        Returns:
            ProjectEntry if found, None otherwise.
        """
        projects = self._load_all()
        return next((p for p in projects if p.project_id == project_id), None)

    def get_project_by_cwd(self, cwd: str) -> Optional[ProjectEntry]:
        """
        Get a project by its working directory path.

        Args:
            cwd: Absolute path to project root.

        Returns:
            ProjectEntry if found, None otherwise.
        """
        cwd_resolved = str(Path(cwd).resolve())
        projects = self._load_all()
        return next(
            (p for p in projects if str(Path(p.cwd).resolve()) == cwd_resolved),
            None,
        )

    def list_projects(self) -> list[ProjectEntry]:
        """
        List all registered projects, sorted by last_opened descending.

        Returns:
            List of ProjectEntry objects, most recently opened first.
        """
        projects = self._load_all()
        return sorted(projects, key=lambda p: p.last_opened, reverse=True)

    def switch_project(self, project_id: str) -> Optional[ProjectEntry]:
        """
        Switch the active project — updates last_seen_commit and last_opened.

        Called when the user selects a different project in the UI.
        Returns a fresh ProjectEntry with updated commit and timestamp.

        Args:
            project_id: The project to switch to.

        Returns:
            Updated ProjectEntry, or None if not found.
        """
        entry = self.get_project(project_id)
        if not entry:
            logger.warning("ProjectRegistry: project %s not found for switch", project_id)
            return None

        cwd_path = Path(entry.cwd)
        entry.last_seen_commit = self._get_git_head(cwd_path)
        entry.last_opened = time.time() * 1000
        entry.run_count += 1

        projects = self._load_all()
        projects = [entry if p.project_id == project_id else p for p in projects]
        self._save_all(projects)

        logger.info(
            "ProjectRegistry: switched to %s (commit=%s)",
            entry.name,
            entry.last_seen_commit,
        )
        return entry

    def delete_project(self, project_id: str) -> bool:
        """
        Remove a project from the registry.

        Does NOT delete any files — only removes the registry entry.

        Args:
            project_id: The project to remove.

        Returns:
            True if removed, False if not found.
        """
        projects = self._load_all()
        original_count = len(projects)
        projects = [p for p in projects if p.project_id != project_id]

        if len(projects) == original_count:
            logger.warning("ProjectRegistry: project %s not found for deletion", project_id)
            return False

        self._save_all(projects)
        logger.info("ProjectRegistry: removed project %s", project_id)
        return True

    # ─── Snapshot (environmentDetails equivalent) ────────────────────

    def snapshot_project(
        self,
        project_id: str,
        git_commit_at_run_start: Optional[str] = None,
        llm_read_times: Optional[dict[str, float]] = None,
    ) -> Optional[ProjectSnapshot]:
        """
        Create a fresh ProjectSnapshot for injection into LLM atom calls.

        This is the AutomicCoder equivalent of Cline's environmentDetails block.
        Captures current git HEAD, branch, file tree, and dirty files.

        Args:
            project_id: The project to snapshot.
            git_commit_at_run_start: The git HEAD when the run started (for comparison).
            llm_read_times: Dict of {relative_path: timestamp_ms} for files the LLM has
                            already read. Used to detect dirty files.

        Returns:
            ProjectSnapshot ready to inject into LLM context, or None if not found.
        """
        entry = self.get_project(project_id)
        if not entry:
            logger.warning("ProjectRegistry: project %s not found for snapshot", project_id)
            return None

        cwd_path = Path(entry.cwd)
        if not cwd_path.exists():
            logger.error("ProjectRegistry: project cwd does not exist: %s", entry.cwd)
            return None

        git_head = self._get_git_head(cwd_path)
        branch = self._get_git_branch(cwd_path)
        file_tree = self._get_file_tree(cwd_path)
        dirty_files = self._get_dirty_files(cwd_path, llm_read_times or {})

        snapshot = ProjectSnapshot(
            project_id=project_id,
            cwd=entry.cwd,
            git_commit_at_run_start=git_commit_at_run_start or entry.last_seen_commit,
            git_commit_current=git_head,
            branch=branch,
            file_tree=file_tree,
            dirty_files=dirty_files,
            detected_tools=entry.detected_tools,
        )

        logger.debug(
            "ProjectRegistry: snapshot for %s — %d files, %d dirty, commit=%s",
            entry.name,
            len(file_tree),
            len(dirty_files),
            git_head[:8] if git_head else "none",
        )
        return snapshot

    def format_snapshot_for_llm(self, snapshot: ProjectSnapshot) -> str:
        """
        Format a ProjectSnapshot as a plain-text block for LLM injection.

        This replaces Cline's environmentDetails injection. Prepended to every
        LLM atom prompt so the model always knows the workspace state.

        Args:
            snapshot: The ProjectSnapshot to format.

        Returns:
            A formatted string block suitable for system prompt injection.
        """
        lines = [
            "=== Project Context ===",
            f"Working Directory: {snapshot.cwd}",
            f"Git Branch: {snapshot.branch or 'unknown'}",
            f"Git HEAD: {snapshot.git_commit_current or 'unknown'}",
        ]

        if snapshot.detected_tools:
            lines.append(f"Available Tools: {', '.join(snapshot.detected_tools)}")

        if snapshot.file_tree:
            lines.append(f"\nProject Files ({len(snapshot.file_tree)} total):")
            # Show first 80 files to keep context manageable
            for f in snapshot.file_tree[:80]:
                lines.append(f"  {f}")
            if len(snapshot.file_tree) > 80:
                lines.append(f"  ... and {len(snapshot.file_tree) - 80} more files")

        if snapshot.dirty_files:
            lines.append("\n⚠ Files edited by user since LLM last read them (re-read before editing):")
            for df in snapshot.dirty_files:
                lines.append(f"  [stale] {df.path}")

        lines.append("=== End Project Context ===")
        return "\n".join(lines)

    # ─── Git Helpers ──────────────────────────────────────────────────

    def _run_git(self, cwd: Path, *args: str) -> Optional[str]:
        """
        Run a git command in the given directory.

        Args:
            cwd: Directory to run git in.
            *args: Git subcommand arguments.

        Returns:
            stdout as string, or None on error.
        """
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except (subprocess.TimeoutExpired, FileNotFoundError, Exception) as exc:
            logger.debug("ProjectRegistry: git %s failed in %s: %s", args, cwd, exc)
        return None

    def _get_git_head(self, cwd: Path) -> Optional[str]:
        """Get the current git HEAD commit hash."""
        return self._run_git(cwd, "rev-parse", "HEAD")

    def _get_git_branch(self, cwd: Path) -> Optional[str]:
        """Get the current git branch name."""
        return self._run_git(cwd, "rev-parse", "--abbrev-ref", "HEAD")

    def _detect_git_remote(self, cwd: Path) -> Optional[str]:
        """Get the primary git remote URL (origin)."""
        return self._run_git(cwd, "remote", "get-url", "origin")

    def _detect_primary_branch(self, cwd: Path) -> str:
        """Detect the primary branch (main or master)."""
        branch = self._run_git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if branch:
            return branch.split("/")[-1]
        # Fallback: check if 'main' or 'master' exist
        for b in ["main", "master"]:
            result = self._run_git(cwd, "show-ref", "--verify", f"refs/heads/{b}")
            if result:
                return b
        return "main"

    # ─── File Tree ────────────────────────────────────────────────────

    def _get_file_tree(self, cwd: Path) -> list[str]:
        """
        Get a recursive flat file list for the project, respecting .gitignore.

        Uses 'git ls-files' for git repos (fast, gitignore-aware).
        Falls back to os.walk with manual ignore filtering for non-git dirs.

        Args:
            cwd: Project root directory.

        Returns:
            List of relative file paths, sorted.
        """
        # Try git ls-files first (respects .gitignore)
        result = self._run_git(cwd, "ls-files", "--cached", "--others", "--exclude-standard")
        if result:
            return sorted(result.splitlines())

        # Fallback: walk with common ignores
        logger.debug("ProjectRegistry: using os.walk fallback for file tree in %s", cwd)
        ignore_dirs = {
            ".git", "__pycache__", "node_modules", ".venv", "venv", "env",
            ".mypy_cache", ".ruff_cache", ".pytest_cache", "dist", "build",
            ".next", ".nuxt", "target", "*.egg-info",
        }
        files: list[str] = []
        for root, dirs, filenames in os.walk(str(cwd)):
            # Prune ignored directories in-place
            dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]
            rel_root = Path(root).relative_to(cwd)
            for filename in filenames:
                files.append(str(rel_root / filename))

        return sorted(files)

    # ─── Dirty File Detection ─────────────────────────────────────────

    def _get_dirty_files(
        self,
        cwd: Path,
        llm_read_times: dict[str, float],
    ) -> list[DirtyFile]:
        """
        Detect files that were edited by the user after the LLM last read them.

        Compares file mtime against llm_read_times. If mtime > read_time,
        the file is 'stale' and must be re-read before the next LLM atom.

        This is the equivalent of Cline's recordState: 'stale'.

        Args:
            cwd: Project root for resolving relative paths.
            llm_read_times: {relative_path: timestamp_ms} of files the LLM read.

        Returns:
            List of DirtyFile objects with state='stale'.
        """
        dirty: list[DirtyFile] = []

        for rel_path, read_time_ms in llm_read_times.items():
            abs_path = cwd / rel_path
            if not abs_path.exists():
                continue

            mtime_ms = abs_path.stat().st_mtime * 1000

            if mtime_ms > read_time_ms:
                dirty.append(DirtyFile(
                    path=rel_path,
                    state="stale",
                    last_read_by_llm=read_time_ms,
                    last_edited_by_user=mtime_ms,
                ))
                logger.debug(
                    "ProjectRegistry: dirty file detected: %s (read=%.0f, mtime=%.0f)",
                    rel_path,
                    read_time_ms,
                    mtime_ms,
                )

        return dirty

    # ─── Tech Stack Detection ─────────────────────────────────────────

    def _detect_tech_stack(self, cwd: Path) -> list[str]:
        """
        Detect the tech stack by checking for indicator files.

        Also does light content-based detection for react, fastapi, htmx.

        Args:
            cwd: Project root directory.

        Returns:
            List of detected stack names (e.g. ["python", "fastapi", "htmx"]).
        """
        stack: set[str] = set()

        # File presence checks
        for tech, patterns in STACK_SIGNALS.items():
            for pattern in patterns:
                if "*" in pattern:
                    if list(cwd.glob(pattern)):
                        stack.add(tech)
                elif (cwd / pattern).exists():
                    stack.add(tech)

        # Content-based refinement
        pkg_json = cwd / "package.json"
        if pkg_json.exists():
            try:
                content = pkg_json.read_text(encoding="utf-8")
                if '"react"' in content or '"next"' in content:
                    stack.add("react")
                if '"htmx"' in content or "htmx.org" in content:
                    stack.add("htmx")
            except Exception:
                pass

        req_txt = cwd / "requirements.txt"
        if req_txt.exists():
            try:
                content = req_txt.read_text(encoding="utf-8").lower()
                if "fastapi" in content:
                    stack.add("fastapi")
                if "django" in content:
                    stack.add("django")
                if "flask" in content:
                    stack.add("flask")
            except Exception:
                pass

        # Check HTML files for HTMX script tag
        for html_file in list(cwd.glob("**/*.html"))[:10]:
            try:
                if "htmx.org" in html_file.read_text(encoding="utf-8"):
                    stack.add("htmx")
                    break
            except Exception:
                pass

        return sorted(stack)

    # ─── Tool Detection ───────────────────────────────────────────────

    def _detect_tools(self, cwd: Path) -> list[str]:
        """
        Detect available CLI tools in the current environment.

        Probes a predefined list of tools using 'which' (Unix) or 'where' (Windows).

        Args:
            cwd: Project root (used for context, not for PATH lookup).

        Returns:
            List of available tool names.
        """
        available: list[str] = []

        for tool in PROBE_TOOLS:
            try:
                result = subprocess.run(
                    ["which", tool],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if result.returncode == 0 and result.stdout.strip():
                    available.append(tool)
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass

        logger.debug(
            "ProjectRegistry: detected %d tools in environment", len(available)
        )
        return available

    # ─── Env File Detection ───────────────────────────────────────────

    def _detect_env_file(self, cwd: Path) -> Optional[str]:
        """
        Detect the primary env file in a project.

        Checks common env file names in priority order.

        Args:
            cwd: Project root directory.

        Returns:
            Filename of the first found env file, or None.
        """
        candidates = [".env.local", ".env", ".env.development", "llm.env", ".envrc"]
        for candidate in candidates:
            if (cwd / candidate).exists():
                return candidate
        return None
