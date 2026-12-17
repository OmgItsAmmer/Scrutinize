from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Iterator, List, Optional

@dataclass(frozen=True)
class ToolCall:
    """Carries details about a tool execution request from the LLM."""
    id: str
    name: str
    arguments: dict

@dataclass(frozen=True)
class LlmResponse:
    """Carries full trace details about an LLM generation call."""
    content: str
    model_name: str
    prompt_system: str
    prompt_user: str
    raw_thinking: str | None = None
    latency_ms: int = 0
    tool_calls: Optional[List[ToolCall]] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0

class BaseLlmClient(ABC):
    """Abstract base interface for V2 LLM clients (Local or Cloud)."""

    @abstractmethod
    def generate(
        self,
        model: str,
        system: Optional[str] = None,
        user: Optional[str] = None,
        *,
        messages: Optional[List[dict]] = None,
        json_mode: bool = False,
        tools: Optional[List[dict]] = None,
    ) -> LlmResponse:
        """Generate a response from either a system/user pair or a full message array.

        ``messages`` takes precedence when supplied and is passed to the
        provider untouched, which is what preserves the
        ``assistant(tool_calls)`` → ``tool(tool_call_id=…)`` pairing that models
        are trained on. Flattening that structure into prose measurably
        degrades tool-calling accuracy, makes a second hop impossible, and
        breaks prompt caching because the prefix changes every turn.

        The system/user form is kept so the v2/v4 callers need no change.
        """
        pass

    @abstractmethod
    def generate_stream(
        self,
        model: str,
        system: str,
        user: str,
    ) -> Iterator[str]:
        """Generate a streamed response token by token."""
        pass

