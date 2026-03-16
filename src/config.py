"""
Configuration loader for AutomicCoder.

Reads config.json and provides typed access to all settings.
Supports runtime overrides from CLI flags.
"""

import json
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Default config path relative to project root
DEFAULT_CONFIG_PATH = Path("config.json")


@dataclass
class InputFilesConfig:
    """Paths to input planning documents."""
    todo: str = "TODO.md"
    direction: str = "Direction.md"
    guidance: str = "Director/Development/DevelopmentGuidance.md"


@dataclass
class ProviderSettings:
    """Settings for a single LLM provider."""
    base_url: str | None = None
    api_key_env: str = ""
    model: str = ""
    reasoning_split: bool = False
    extended_thinking: bool = False


@dataclass
class ProviderConfig:
    """LLM provider configuration with multiple provider options."""
    default: str = "openai_compat"
    openai_compat: ProviderSettings = field(default_factory=ProviderSettings)
    anthropic: ProviderSettings = field(default_factory=ProviderSettings)


@dataclass
class SmokeTestConfig:
    """Smoke test runner configuration."""
    enabled: bool = True
    command: str = "pytest tests/smoke/ -x -q"
    timeout_seconds: int = 120


@dataclass
class CodeReviewConfig:
    """Code review pass configuration."""
    enabled: bool = True
    fix_severities: list[str] = field(default_factory=lambda: ["critical", "medium"])
    max_fix_cycles: int = 2


@dataclass
class CICDGitConfig:
    """Git configuration for CI/CD mode."""
    auto_branch: bool = True
    branch_prefix: str = "automic/"
    auto_commit: bool = True
    commit_message_template: str = "automic: {task_id} - {description}"
    auto_push: bool = True
    push_remote: str = "origin"
    require_clean_tree: bool = True
    create_pr: bool = False


@dataclass
class ManualGitConfig:
    """Git configuration for manual/interactive mode."""
    auto_commit: bool = False
    auto_push: bool = False


@dataclass
class GitConfig:
    """Git operation policies."""
    cicd_mode: CICDGitConfig = field(default_factory=CICDGitConfig)
    manual_mode: ManualGitConfig = field(default_factory=ManualGitConfig)


@dataclass
class LoggingConfig:
    """Logging configuration."""
    log_dir: str = "logs"
    verbose: bool = True
    log_thinking_traces: bool = True
    log_tool_calls: bool = True


@dataclass
class DBConfig:
    """Database configuration."""
    path: str = "db/tasks.db"


@dataclass
class AutomicConfig:
    """
    Root configuration for AutomicCoder.

    Loaded from config.json, with support for runtime overrides
    from CLI flags.
    """
    input_files: InputFilesConfig = field(default_factory=InputFilesConfig)
    provider: ProviderConfig = field(default_factory=ProviderConfig)
    smoke_tests: SmokeTestConfig = field(default_factory=SmokeTestConfig)
    code_review: CodeReviewConfig = field(default_factory=CodeReviewConfig)
    git: GitConfig = field(default_factory=GitConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    db: DBConfig = field(default_factory=DBConfig)


def _build_provider_settings(data: dict[str, Any]) -> ProviderSettings:
    """Build a ProviderSettings from a raw dict, ignoring unknown keys."""
    return ProviderSettings(
        base_url=data.get("base_url"),
        api_key_env=data.get("api_key_env", ""),
        model=data.get("model", ""),
        reasoning_split=data.get("reasoning_split", False),
        extended_thinking=data.get("extended_thinking", False),
    )


def load_config(config_path: Path | None = None) -> AutomicConfig:
    """
    Load configuration from config.json.

    Args:
        config_path: Path to config file. Defaults to ./config.json.

    Returns:
        AutomicConfig with all settings loaded.

    Raises:
        FileNotFoundError: If config file doesn't exist.
        json.JSONDecodeError: If config file is invalid JSON.
    """
    path = config_path or DEFAULT_CONFIG_PATH

    if not path.exists():
        logger.warning("Config file not found at %s, using defaults", path)
        return AutomicConfig()

    logger.info("Loading config from %s", path)
    raw = json.loads(path.read_text(encoding="utf-8"))

    config = AutomicConfig()

    # Input files
    if "input_files" in raw:
        inp = raw["input_files"]
        config.input_files = InputFilesConfig(
            todo=inp.get("todo", config.input_files.todo),
            direction=inp.get("direction", config.input_files.direction),
            guidance=inp.get("guidance", config.input_files.guidance),
        )

    # Provider
    if "provider" in raw:
        prov = raw["provider"]
        config.provider = ProviderConfig(
            default=prov.get("default", config.provider.default),
            openai_compat=_build_provider_settings(prov.get("openai_compat", {})),
            anthropic=_build_provider_settings(prov.get("anthropic", {})),
        )

    # Smoke tests
    if "smoke_tests" in raw:
        st = raw["smoke_tests"]
        config.smoke_tests = SmokeTestConfig(
            enabled=st.get("enabled", config.smoke_tests.enabled),
            command=st.get("command", config.smoke_tests.command),
            timeout_seconds=st.get("timeout_seconds", config.smoke_tests.timeout_seconds),
        )

    # Code review
    if "code_review" in raw:
        cr = raw["code_review"]
        config.code_review = CodeReviewConfig(
            enabled=cr.get("enabled", config.code_review.enabled),
            fix_severities=cr.get("fix_severities", config.code_review.fix_severities),
            max_fix_cycles=cr.get("max_fix_cycles", config.code_review.max_fix_cycles),
        )

    # Git
    if "git" in raw:
        git = raw["git"]
        if "cicd_mode" in git:
            ci = git["cicd_mode"]
            config.git.cicd_mode = CICDGitConfig(
                auto_branch=ci.get("auto_branch", True),
                branch_prefix=ci.get("branch_prefix", "automic/"),
                auto_commit=ci.get("auto_commit", True),
                commit_message_template=ci.get("commit_message_template",
                                                "automic: {task_id} - {description}"),
                auto_push=ci.get("auto_push", True),
                push_remote=ci.get("push_remote", "origin"),
                require_clean_tree=ci.get("require_clean_tree", True),
                create_pr=ci.get("create_pr", False),
            )
        if "manual_mode" in git:
            mm = git["manual_mode"]
            config.git.manual_mode = ManualGitConfig(
                auto_commit=mm.get("auto_commit", False),
                auto_push=mm.get("auto_push", False),
            )

    # Logging
    if "logging" in raw:
        lg = raw["logging"]
        config.logging = LoggingConfig(
            log_dir=lg.get("log_dir", config.logging.log_dir),
            verbose=lg.get("verbose", config.logging.verbose),
            log_thinking_traces=lg.get("log_thinking_traces", config.logging.log_thinking_traces),
            log_tool_calls=lg.get("log_tool_calls", config.logging.log_tool_calls),
        )

    # DB
    if "db" in raw:
        config.db = DBConfig(path=raw["db"].get("path", config.db.path))

    logger.info("Config loaded successfully — provider=%s, model=%s",
                config.provider.default,
                getattr(getattr(config.provider, config.provider.default), "model", "unknown"))

    return config


def save_config(config: AutomicConfig, config_path: Path | None = None) -> None:
    """
    Save configuration to config.json.

    Args:
        config: The configuration to persist.
        config_path: Path to write to. Defaults to ./config.json.
    """
    path = config_path or DEFAULT_CONFIG_PATH

    data = {
        "input_files": {
            "todo": config.input_files.todo,
            "direction": config.input_files.direction,
            "guidance": config.input_files.guidance,
        },
        "provider": {
            "default": config.provider.default,
            "openai_compat": {
                "base_url": config.provider.openai_compat.base_url,
                "api_key_env": config.provider.openai_compat.api_key_env,
                "model": config.provider.openai_compat.model,
                "reasoning_split": config.provider.openai_compat.reasoning_split,
            },
            "anthropic": {
                "api_key_env": config.provider.anthropic.api_key_env,
                "model": config.provider.anthropic.model,
                "extended_thinking": config.provider.anthropic.extended_thinking,
            },
        },
        "smoke_tests": {
            "enabled": config.smoke_tests.enabled,
            "command": config.smoke_tests.command,
            "timeout_seconds": config.smoke_tests.timeout_seconds,
        },
        "code_review": {
            "enabled": config.code_review.enabled,
            "fix_severities": config.code_review.fix_severities,
            "max_fix_cycles": config.code_review.max_fix_cycles,
        },
        "git": {
            "cicd_mode": {
                "auto_branch": config.git.cicd_mode.auto_branch,
                "branch_prefix": config.git.cicd_mode.branch_prefix,
                "auto_commit": config.git.cicd_mode.auto_commit,
                "commit_message_template": config.git.cicd_mode.commit_message_template,
                "auto_push": config.git.cicd_mode.auto_push,
                "push_remote": config.git.cicd_mode.push_remote,
                "require_clean_tree": config.git.cicd_mode.require_clean_tree,
                "create_pr": config.git.cicd_mode.create_pr,
            },
            "manual_mode": {
                "auto_commit": config.git.manual_mode.auto_commit,
                "auto_push": config.git.manual_mode.auto_push,
            },
        },
        "logging": {
            "log_dir": config.logging.log_dir,
            "verbose": config.logging.verbose,
            "log_thinking_traces": config.logging.log_thinking_traces,
            "log_tool_calls": config.logging.log_tool_calls,
        },
        "db": {
            "path": config.db.path,
        },
    }

    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    logger.info("Config saved to %s", path)
