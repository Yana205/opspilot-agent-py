"""One client for every model backend.

`LLMClient` hides three things from the graph nodes:

* which provider is used (Gemini, Anthropic or the scripted offline model)
* retries with exponential backoff when the provider rate limits us (HTTP 429)
* the fallback chain: when a model keeps failing, the next model is tried

Nodes call `chat()` for a tool using turn and `structured()` for a Pydantic object.
"""

from __future__ import annotations

import random
import re
import time
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.exceptions import ModelError, ModelRateLimitError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from opspilot.config import Settings
from opspilot.llm.mock import SCRIPTED_MODEL_NAME, ScriptedChatModel
from opspilot.sim.scenario import load_mock_script

# Called before each backoff sleep: (attempt number, seconds to wait, reason, model name).
RetryCallback = Callable[[int, float, str, str], None]


class LLMError(RuntimeError):
    """Every model in the chain failed."""


def retry_delay_seconds(error: Exception) -> float | None:
    """How long the provider asked us to wait, if the error message says so.

    Gemini quota errors carry a hint such as `'retryDelay': '36s'`.
    """
    match = re.search(r"""retryDelay['"]?:\s*['"]?(\d+(?:\.\d+)?)s""", str(error))
    return float(match.group(1)) if match else None


@dataclass
class LLMRequest:
    agent: str  # which role is speaking, such as "triage" or "metrics_investigator"
    scenario_id: str
    messages: list[BaseMessage]
    # Counters used by the scripted model (turn, round, attempt). Live models ignore them.
    hint: dict[str, int] = field(default_factory=dict)


@dataclass
class LLMResult:
    message: AIMessage
    model: str
    input_tokens: int
    output_tokens: int
    estimated: bool  # True when the token counts are an estimate, not provider data
    latency_ms: float
    retries: int
    parsed: BaseModel | None = None  # set by structured()
    parsing_error: str | None = None


class LLMClient:
    def __init__(
        self,
        settings: Settings,
        scripts: dict[str, dict[str, Any]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`scripts` overrides the scripted model's answers per scenario id (used by tests)."""
        self.settings = settings
        self.provider = settings.provider
        self.models = [SCRIPTED_MODEL_NAME] if self.provider == "mock" else settings.model_chain
        self._scripts = scripts or {}
        self._sleep = sleep
        self._clock = clock
        # Model name -> time (from `clock`) until which the model is skipped.
        self._cooldown_until: dict[str, float] = {}
        self._live_models: list[tuple[str, BaseChatModel]] = []
        if self.provider != "mock":
            # Some models ignore temperature and say so on every call. Once is enough: it is in the README.
            warnings.filterwarnings("ignore", message=".*fixed sampling defaults.*")
            self._live_models = [(name, self._build_live_model(name)) for name in self.models]

    @property
    def label(self) -> str:
        return "scripted model (offline)" if self.provider == "mock" else f"{self.provider}: {', '.join(self.models)}"

    # -- model construction ---------------------------------------------------

    def _build_live_model(self, name: str) -> BaseChatModel:
        settings = self.settings
        # max_retries=1 switches the SDK's own retry off: retries happen in _invoke, where they are visible.
        if self.provider == "gemini":
            if settings.gemini_api_key is None:
                raise LLMError("LLM_PROVIDER=gemini needs GEMINI_API_KEY")
            from langchain_google_genai import ChatGoogleGenerativeAI

            return ChatGoogleGenerativeAI(
                model=name,
                google_api_key=settings.gemini_api_key,
                temperature=settings.llm_temperature,
                max_retries=1,
                timeout=settings.llm_timeout_seconds,
            )
        if settings.anthropic_api_key is None:
            raise LLMError("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=name,
            api_key=settings.anthropic_api_key,
            max_retries=1,
            timeout=settings.llm_timeout_seconds,
        )

    def _candidates(self, request: LLMRequest) -> list[tuple[str, BaseChatModel]]:
        """Models to try for this request, in order."""
        if self.provider == "mock":
            script = self._scripts.get(request.scenario_id) or load_mock_script(request.scenario_id)
            model = ScriptedChatModel(script=script, agent=request.agent, hint=request.hint)
            return [(SCRIPTED_MODEL_NAME, model)]
        return self._live_models

    # -- the retry and fallback loop ------------------------------------------

    def _scrub(self, text: str) -> str:
        """Remove API keys from text before it is logged or shown."""
        for secret in (self.settings.gemini_api_key, self.settings.anthropic_api_key):
            if secret is not None:
                text = text.replace(secret.get_secret_value(), "***")
        return text

    def _invoke(
        self,
        request: LLMRequest,
        bind: Callable[[BaseChatModel], Runnable[Any, Any]],
        on_retry: RetryCallback | None,
    ) -> tuple[Any, str, int, float]:
        """Call the first model that answers. Returns (output, model name, retries, latency ms)."""
        settings = self.settings
        retries = 0
        last_error: Exception | None = None
        candidates = self._available(self._candidates(request))
        for position, (name, model) in enumerate(candidates):
            runnable = bind(model)
            for attempt in range(1, settings.llm_max_attempts + 1):
                started = time.perf_counter()
                try:
                    output = runnable.invoke(request.messages)
                    return output, name, retries, (time.perf_counter() - started) * 1000
                except Exception as exc:
                    last_error = exc
                    # LangChain marks rate limits (HTTP 429), provider side errors (5xx), timeouts and
                    # connection errors as retryable. Anything else (bad request, unknown model, bad
                    # key) will not get better by waiting, so this model is given up on at once.
                    retryable = isinstance(exc, ModelError) and exc.is_retryable
                    asked = retry_delay_seconds(exc)
                    if asked is not None and asked > settings.llm_max_wait_seconds:
                        # The provider says to come back much later (a daily quota, for example).
                        # Waiting is pointless: rest this model and let the next one answer.
                        self._cooldown_until[name] = self._clock() + asked
                        break
                    if not retryable or attempt == settings.llm_max_attempts:
                        if retryable:
                            self._cooldown_until[name] = self._clock() + settings.llm_cooldown_seconds
                        break
                    wait = min(settings.llm_max_backoff_seconds, settings.llm_backoff_seconds * 2 ** (attempt - 1))
                    wait += random.uniform(0, wait / 4)  # jitter, so parallel callers do not retry in step
                    if asked is not None:
                        wait = asked + 1  # the provider said exactly how long: believe it over our own guess
                    retries += 1
                    if on_retry:
                        reason = "rate_limit" if isinstance(exc, ModelRateLimitError) else "provider_error"
                        on_retry(attempt, wait, reason, name)
                    self._sleep(wait)
            # This model gave up. Fall back to the next one in the chain, if there is one.
            if on_retry and position + 1 < len(candidates):
                on_retry(settings.llm_max_attempts, 0.0, f"fallback_after_{type(last_error).__name__}", name)
        raise LLMError(f"all models failed ({', '.join(self.models)}): {self._scrub(str(last_error))}") from last_error

    def _available(self, candidates: list[tuple[str, BaseChatModel]]) -> list[tuple[str, BaseChatModel]]:
        """Skip models that are resting after repeated failures (a small circuit breaker).

        If every model is resting, try them all anyway: a slow answer beats no answer.
        """
        now = self._clock()
        ready = [c for c in candidates if now >= self._cooldown_until.get(c[0], 0.0)]
        return ready or candidates

    def _result(self, request: LLMRequest, message: AIMessage, model: str, retries: int, latency: float) -> LLMResult:
        usage = message.usage_metadata
        if usage:
            input_tokens, output_tokens = usage["input_tokens"], usage["output_tokens"]
        else:  # the provider sent no usage: estimate at about four characters per token
            input_tokens = sum(len(str(m.content)) for m in request.messages) // 4
            output_tokens = (len(message.text) + len(str(message.tool_calls))) // 4
        return LLMResult(
            message=message,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated=self.provider == "mock" or not usage,
            latency_ms=latency,
            retries=retries,
        )

    # -- public API -----------------------------------------------------------

    def chat(
        self, request: LLMRequest, tools: Sequence[BaseTool] = (), on_retry: RetryCallback | None = None
    ) -> LLMResult:
        """One model turn. With tools bound the reply may contain tool calls instead of text."""

        def bind(model: BaseChatModel) -> Runnable[Any, Any]:
            return model.bind_tools(list(tools)) if tools else model

        message, name, retries, latency = self._invoke(request, bind, on_retry)
        return self._result(request, message, name, retries, latency)

    def structured(
        self, request: LLMRequest, schema: type[BaseModel], on_retry: RetryCallback | None = None
    ) -> LLMResult:
        """Ask for an object that matches a Pydantic schema.

        `include_raw=True` returns the raw message too, which is where token usage
        lives, and reports a parsing problem instead of raising.
        """

        def bind(model: BaseChatModel) -> Runnable[Any, Any]:
            return model.with_structured_output(schema, include_raw=True)

        output, name, retries, latency = self._invoke(request, bind, on_retry)
        result = self._result(request, output["raw"], name, retries, latency)
        parsed = output.get("parsed")
        result.parsed = parsed if isinstance(parsed, schema) else None
        error = output.get("parsing_error")
        result.parsing_error = str(error) if error else None
        return result
