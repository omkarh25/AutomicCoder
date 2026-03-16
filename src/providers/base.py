"""
Abstract base for LLM providers.

Defines the LLMResponse contract and LLMProvider interface that all
providers (OpenAI-compatible, Anthropic) must implement.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class LLMResponse:
    """
    Unified response from any LLM provider.

    Attributes:
        content: The main text content of the response.
        thinking: Reasoning/thinking trace (for models that support it).
        tool_calls: List of tool call dicts (for function-calling models).
        raw: The raw response object from the provider SDK.
    """
    content: str = ""
    thinking: str | None = None
    tool_calls: list[dict] = field(default_factory=list)
    raw: Any = None


class LLMProvider(ABC):
    """
    Abstract interface for LLM providers.

    All providers must implement the `chat` method with a unified
    signature, returning an LLMResponse regardless of the underlying SDK.
    """

    @abstractmethod
    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """
        Send a chat completion request to the LLM.

        Args:
            messages: List of message dicts with 'role' and 'content'.
            tools: Optional list of tool/function definitions.
            temperature: Sampling temperature (0.0–2.0).

        Returns:
            LLMResponse with content, optional thinking trace, and tool calls.
        """
        ...

    @abstractmethod
    def get_model_name(self) -> str:
        """Return the model name being used."""
        ...

    @abstractmethod
    def get_provider_name(self) -> str:
        """Return the provider identifier (e.g., 'openai_compat', 'anthropic')."""
        ...
