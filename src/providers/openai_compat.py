"""
OpenAI-compatible LLM provider for AutomicCoder.

Supports MiniMax M2.5, Ollama, Deepseek, and any provider
that implements the OpenAI chat completions API.

MiniMax M2.5 natively supports reasoning_split=True to separate
thinking content into reasoning_details.
"""

import logging
import os

from openai import OpenAI

from src.providers.base import LLMProvider, LLMResponse

logger = logging.getLogger(__name__)


class OpenAICompatProvider(LLMProvider):
    """
    Provider for OpenAI-compatible APIs (MiniMax, Ollama, Deepseek, etc.).

    Uses the standard OpenAI Python SDK with configurable base_url
    to support any compatible endpoint.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        reasoning_split: bool = True,
    ) -> None:
        """
        Initialize the OpenAI-compatible provider.

        Args:
            base_url: API endpoint URL (e.g., 'https://api.minimax.io/v1').
            api_key: API key for authentication.
            model: Model name to use (e.g., 'MiniMax-M2.5').
            reasoning_split: Whether to request reasoning/thinking separation.
        """
        self.client = OpenAI(base_url=base_url, api_key=api_key)
        self.model = model
        self.reasoning_split = reasoning_split
        logger.info(
            "Initialized OpenAI-compatible provider: base_url=%s, model=%s, reasoning_split=%s",
            base_url, model, reasoning_split,
        )

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """
        Send a chat completion request.

        Args:
            messages: Conversation messages.
            tools: Optional tool definitions for function calling.
            temperature: Sampling temperature.

        Returns:
            LLMResponse with content and optional thinking trace.
        """
        kwargs: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }

        # MiniMax supports reasoning_split to separate thinking
        if self.reasoning_split:
            kwargs["extra_body"] = {"reasoning_split": True}

        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        logger.info("Sending chat request to %s (model=%s, messages=%d)",
                     self.client.base_url, self.model, len(messages))

        try:
            # Using sync client in async context for simplicity in POC
            # TODO: Switch to AsyncOpenAI in future iteration
            response = self.client.chat.completions.create(**kwargs)
        except Exception as e:
            logger.error("LLM request failed: %s", e)
            raise

        # Extract response content
        choice = response.choices[0]
        content = choice.message.content or ""

        # Extract thinking/reasoning trace if available
        thinking = None
        if hasattr(choice.message, "reasoning_content") and choice.message.reasoning_content:
            thinking = choice.message.reasoning_content
            logger.debug("Received thinking trace (%d chars)", len(thinking))

        # Extract tool calls if any
        tool_calls = []
        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                tool_calls.append({
                    "id": tc.id,
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                })
            logger.debug("Received %d tool calls", len(tool_calls))

        logger.info("LLM response received: %d chars content, thinking=%s, tool_calls=%d",
                     len(content), "yes" if thinking else "no", len(tool_calls))

        return LLMResponse(
            content=content,
            thinking=thinking,
            tool_calls=tool_calls,
            raw=response,
        )

    def get_model_name(self) -> str:
        """Return the model name."""
        return self.model

    def get_provider_name(self) -> str:
        """Return the provider identifier."""
        return "openai_compat"


def create_openai_provider(
    base_url: str,
    api_key_env: str,
    model: str,
    reasoning_split: bool = True,
) -> OpenAICompatProvider:
    """
    Factory function to create an OpenAI-compatible provider from config.

    Args:
        base_url: API endpoint URL.
        api_key_env: Environment variable name containing the API key.
        model: Model name.
        reasoning_split: Whether to enable reasoning split.

    Returns:
        Configured OpenAICompatProvider instance.

    Raises:
        ValueError: If the API key environment variable is not set.
    """
    api_key = os.environ.get(api_key_env, "")
    if not api_key:
        raise ValueError(
            f"API key not found. Set the {api_key_env} environment variable."
        )

    return OpenAICompatProvider(
        base_url=base_url,
        api_key=api_key,
        model=model,
        reasoning_split=reasoning_split,
    )
