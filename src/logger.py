"""
Logging system for AutomicCoder.

Provides file and console logging with chronological archiving.
POC v0.1: Basic file logging to logs/current.log.
Future: Year/month/week/consolidated.log cycling.
"""

import logging
import sys
from pathlib import Path
from datetime import datetime


class AutomicLogger:
    """
    Logger for AutomicCoder sessions.

    Writes to both console (stderr) and file (logs/current.log).
    Supports verbose mode for thinking traces and tool calls.

    Usage:
        alog = AutomicLogger("logs", verbose=True)
        alog.info("Session started")
        alog.log_thinking("The model reasoned about...")
    """

    def __init__(self, log_dir: str, verbose: bool = False) -> None:
        """
        Initialize the logger.

        Args:
            log_dir: Directory for log files.
            verbose: Whether to log thinking traces and detailed info.
        """
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.verbose = verbose
        self.current_log = self.log_dir / "current.log"

        # Set up the root logger for the src package
        # File log is ALWAYS verbose (DEBUG) — only display is gated by --verbose
        self.logger = logging.getLogger("automicoder")
        self.logger.setLevel(logging.DEBUG)

        # Clear existing handlers
        self.logger.handlers.clear()

        # File handler — ALWAYS logs everything at DEBUG level
        # This ensures thinking traces + tool calls are always captured
        # regardless of --verbose flag, critical for debugging LLM output
        file_handler = logging.FileHandler(self.current_log, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_format = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler.setFormatter(file_format)
        self.logger.addHandler(file_handler)

        # Console handler — ONLY this respects the verbose flag
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
        console_format = logging.Formatter("%(levelname)-8s | %(message)s")
        console_handler.setFormatter(console_format)
        self.logger.addHandler(console_handler)

        # All child loggers always at DEBUG — file captures everything
        for name in ["src.planner", "src.coder", "src.providers", "src.db", "src.config"]:
            child = logging.getLogger(name)
            child.setLevel(logging.DEBUG)

        self.logger.info("Logger initialized — log_dir=%s, verbose=%s", log_dir, verbose)

    def info(self, message: str, *args) -> None:
        """Log an info message."""
        self.logger.info(message, *args)

    def debug(self, message: str, *args) -> None:
        """Log a debug message."""
        self.logger.debug(message, *args)

    def warning(self, message: str, *args) -> None:
        """Log a warning message."""
        self.logger.warning(message, *args)

    def error(self, message: str, *args) -> None:
        """Log an error message."""
        self.logger.error(message, *args)

    def log_thinking(self, thinking: str) -> None:
        """
        Log a full reasoning/thinking trace.

        Only logged at DEBUG level (visible when verbose=True).

        Args:
            thinking: The thinking trace from the LLM.
        """
        if thinking:
            self.logger.debug("=== THINKING TRACE ===\n%s\n=== END THINKING ===", thinking)

    def log_tool_call(self, name: str, args: dict, result: str | None = None) -> None:
        """
        Log a tool/function call and its result.

        Args:
            name: Tool/function name.
            args: Arguments passed.
            result: Optional result summary.
        """
        self.logger.debug("TOOL CALL: %s(%s) → %s", name, args, result or "pending")

    def log_atom_start(self, order: int, description: str) -> None:
        """Log the start of an atomic task execution."""
        self.logger.info("▶ Atom #%d: %s", order, description)

    def log_atom_verdict(self, order: int, verdict: str, reason: str | None = None) -> None:
        """Log the verdict of an atomic task."""
        if verdict == "pass":
            self.logger.info("✅ Atom #%d: PASS", order)
        else:
            self.logger.info("❌ Atom #%d: FAIL — %s", order, reason or "unknown")

    def get_log_path(self) -> str:
        """Return the current log file path as string."""
        return str(self.current_log)

    def rotate(self) -> None:
        """
        Rotate the current log into the chronological archive.

        Appends current.log to logs/YYYY/MM/week_WW/consolidated.log,
        then clears current.log.
        """
        now = datetime.now()
        year = now.strftime("%Y")
        month = now.strftime("%m")
        week = f"week_{now.isocalendar().week:02d}"

        archive_dir = self.log_dir / year / month / week
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_path = archive_dir / "consolidated.log"

        if self.current_log.exists() and self.current_log.stat().st_size > 0:
            with open(archive_path, "a", encoding="utf-8") as archive:
                archive.write(self.current_log.read_text(encoding="utf-8"))
                archive.write("\n--- SESSION BOUNDARY ---\n\n")

            # Clear current log
            self.current_log.write_text("", encoding="utf-8")
            self.logger.info("Rotated logs to %s", archive_path)
