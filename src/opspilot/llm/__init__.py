"""Model access: one client for Gemini, Anthropic and the scripted offline model."""

from opspilot.llm.client import LLMClient, LLMError, LLMRequest, LLMResult

__all__ = ["LLMClient", "LLMError", "LLMRequest", "LLMResult"]
