"""
Smoke test runner for AutomicCoder.

Runs configurable test commands after code generation to verify
the generated code works. Part of Refinement 3 (Code + Review cycle).
"""

import asyncio
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class SmokeResult:
    """Result from a smoke test run."""
    passed: bool
    output: str
    return_code: int
    command: str
    timed_out: bool = False


async def run_smoke_tests(
    command: str,
    timeout_seconds: int = 120,
    cwd: str | None = None,
) -> SmokeResult:
    """
    Run the configured smoke test command.

    Executes the command as a subprocess and captures output.
    Returns a SmokeResult with pass/fail status.

    Args:
        command: Shell command to execute (e.g., 'pytest tests/ -x -q').
        timeout_seconds: Maximum time to wait for tests.
        cwd: Working directory for the command.

    Returns:
        SmokeResult with pass/fail, output, and return code.
    """
    logger.info("Running smoke tests: %s (timeout=%ds)", command, timeout_seconds)

    try:
        # Run in a subprocess
        process = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
        )

        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout_seconds,
            )
            output = stdout.decode("utf-8", errors="replace")
            return_code = process.returncode or 0

        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            logger.error("Smoke tests timed out after %ds", timeout_seconds)
            return SmokeResult(
                passed=False,
                output=f"Tests timed out after {timeout_seconds}s",
                return_code=-1,
                command=command,
                timed_out=True,
            )

    except Exception as e:
        logger.error("Failed to run smoke tests: %s", e)
        return SmokeResult(
            passed=False,
            output=str(e),
            return_code=-1,
            command=command,
        )

    passed = return_code == 0
    if passed:
        logger.info("Smoke tests PASSED (exit code 0)")
    else:
        logger.warning("Smoke tests FAILED (exit code %d)", return_code)
        logger.debug("Smoke test output:\n%s", output)

    return SmokeResult(
        passed=passed,
        output=output,
        return_code=return_code,
        command=command,
    )


async def run_python_verify(file_path: str) -> SmokeResult:
    """
    Quick verification that a Python file is syntactically valid.

    Runs `python -c "import ast; ast.parse(open('file').read())"`.
    Useful as a minimal smoke test when no test suite is configured.

    Args:
        file_path: Path to the Python file to verify.

    Returns:
        SmokeResult indicating if the file parses correctly.
    """
    if not Path(file_path).exists():
        return SmokeResult(
            passed=False,
            output=f"File not found: {file_path}",
            return_code=1,
            command=f"verify {file_path}",
        )

    command = f'python -c "import ast; ast.parse(open(\'{file_path}\').read()); print(\'OK\')"'
    return await run_smoke_tests(command, timeout_seconds=10)
