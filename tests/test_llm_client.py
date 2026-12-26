"""The model client: scripted model, retries with backoff, fallback chain, cooldown."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from conftest import offline_settings
from opspilot.llm.client import LLMClient, LLMError, LLMRequest, retry_delay_seconds
from opspilot.llm.mock import ScriptedChatModel
from opspilot.llm.pricing import estimate_cost_usd
from opspilot.schemas import Route, Triage
from opspilot.sim import Simulator, get_scenario
from opspilot.sim.scenario import load_mock_script
from opspilot.tools import METRICS_TOOLS, build_tools

SCRIPT = load_mock_script("crashloop")
ASK: list[BaseMessage] = [HumanMessage("hello")]


def request(agent: str = "triage", **hint: int) -> LLMRequest:
    return LLMRequest(agent=agent, scenario_id="crashloop", messages=ASK, hint=hint)


# -- the scripted model ----------------------------------------------------------


def test_scripted_model_supports_with_structured_output() -> None:
    model = ScriptedChatModel(script=SCRIPT, agent="triage")
    triage = model.with_structured_output(Triage).invoke(ASK)
    assert isinstance(triage, Triage)
    assert triage.severity == "SEV2"


def test_scripted_supervisor_follows_the_turn_hint_and_repeats_its_last_answer() -> None:
    answers = [
        ScriptedChatModel(script=SCRIPT, agent="supervisor", hint={"turn": turn})
        .with_structured_output(Route)
        .invoke(ASK)
        for turn in range(5)
    ]
    assert [a.next for a in answers] == ["investigate", "investigate", "remediate", "remediate", "remediate"]  # type: ignore[union-attr]


def test_scripted_investigator_calls_tools_then_writes_findings() -> None:
    tools = build_tools(Simulator(get_scenario("crashloop")), METRICS_TOOLS)
    first = (
        ScriptedChatModel(script=SCRIPT, agent="metrics_investigator", hint={"turn": 0}).bind_tools(tools).invoke(ASK)
    )
    assert [call["name"] for call in first.tool_calls] == ["query_metrics"] * 3
    done = (
        ScriptedChatModel(script=SCRIPT, agent="metrics_investigator", hint={"turn": 1}).bind_tools(tools).invoke(ASK)
    )
    assert done.tool_calls == []
    assert "[M1]" in done.text
    # Without tools bound it can only answer in text.
    assert ScriptedChatModel(script=SCRIPT, agent="metrics_investigator").invoke(ASK).tool_calls == []


def test_scripted_model_streams_text_in_chunks_and_reports_usage() -> None:
    model = ScriptedChatModel(script=SCRIPT, agent="logs_investigator", hint={"turn": 9})
    chunks = list(model.stream(ASK))
    assert len(chunks) > 10
    assert "".join(chunk.text for chunk in chunks) == SCRIPT["logs_investigator"][0]["summary"]
    usage = model.invoke(ASK).usage_metadata
    assert usage is not None and usage["output_tokens"] > 0


def test_client_uses_the_scripted_model_and_marks_usage_as_estimated() -> None:
    client = LLMClient(offline_settings())
    result = client.structured(request(), Triage)
    assert isinstance(result.parsed, Triage)
    assert (result.model, result.estimated, result.retries) == ("scripted-policy", True, 0)
    assert result.input_tokens > 0
    assert client.label == "scripted model (offline)"


def test_structured_reports_a_parsing_error_instead_of_raising() -> None:
    client = LLMClient(offline_settings(), scripts={"crashloop": {**SCRIPT, "triage": {"severity": "bad"}}})
    result = client.structured(request(), Triage)
    assert result.parsed is None
    assert result.parsing_error


def test_provider_defaults_to_mock_without_keys_and_to_the_key_that_exists() -> None:
    assert offline_settings(llm_provider=None).provider == "mock"
    assert offline_settings(llm_provider=None, gemini_api_key="k").provider == "gemini"
    assert offline_settings(llm_provider=None, anthropic_api_key="k").provider == "anthropic"
    assert offline_settings(llm_provider="mock", gemini_api_key="k").provider == "mock"
    chain = offline_settings(llm_provider="gemini", gemini_api_key="k", gemini_fallback_models="b, c").model_chain
    assert chain == ["gemini-flash-latest", "b", "c"]


def test_live_provider_without_a_key_fails_fast() -> None:
    with pytest.raises(LLMError, match="GEMINI_API_KEY"):
        LLMClient(offline_settings(llm_provider="gemini"))


# -- retries, fallback and cooldown ------------------------------------------------


class FlakyModel(BaseChatModel):
    """Raises the given errors in order, then answers."""

    errors: list[Any]
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "flaky"

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


class ChainClient(LLMClient):
    """An LLMClient with an injected model chain, a fake sleep and a fake clock."""

    def __init__(self, chain: list[tuple[str, BaseChatModel]], **settings: Any) -> None:
        self.slept: list[float] = []
        self.now = 0.0
        super().__init__(
            offline_settings(llm_backoff_seconds=1.0, **settings), sleep=self.slept.append, clock=lambda: self.now
        )
        self.chain = chain

    def _candidates(self, request: LLMRequest) -> list[tuple[str, BaseChatModel]]:
        return self.chain


def rate_limited(text: str = "429 slow down") -> ModelRateLimitError:
    return ModelRateLimitError(text)


def test_rate_limit_is_retried_with_exponential_backoff() -> None:
    model = FlakyModel(errors=[rate_limited(), rate_limited()])
    client = ChainClient([("primary", model)])
    retries: list[tuple[int, str, str]] = []

    result = client.chat(
        request(), on_retry=lambda attempt, wait, reason, name: retries.append((attempt, reason, name))
    )

    assert result.message.text == "ok"
    assert (result.model, result.retries, model.calls) == ("primary", 2, 3)
    assert retries == [(1, "rate_limit", "primary"), (2, "rate_limit", "primary")]
    assert 1.0 <= client.slept[0] <= 1.25  # base delay plus up to 25% jitter
    assert 2.0 <= client.slept[1] <= 2.5  # doubled


def test_falls_back_to_the_next_model_after_the_attempts_are_used_up() -> None:
    primary = FlakyModel(errors=[rate_limited() for _ in range(10)])
    backup = FlakyModel(errors=[])
    client = ChainClient([("primary", primary), ("backup", backup)], llm_max_attempts=3)
    seen: list[str] = []

    result = client.chat(request(), on_retry=lambda attempt, wait, reason, name: seen.append(reason))

    assert (result.model, primary.calls, backup.calls) == ("backup", 3, 1)
    assert seen == ["rate_limit", "rate_limit", "fallback_after_ModelRateLimitError"]


def test_a_failed_model_rests_so_the_next_call_goes_straight_to_the_backup() -> None:
    primary = FlakyModel(errors=[rate_limited() for _ in range(10)])
    backup = FlakyModel(errors=[])
    client = ChainClient([("primary", primary), ("backup", backup)], llm_max_attempts=2, llm_cooldown_seconds=60)
    client.chat(request())
    calls_after_first = primary.calls

    client.chat(request())
    assert primary.calls == calls_after_first  # skipped while cooling down
    client.now = 61.0
    client.chat(request())
    assert primary.calls == calls_after_first + 2  # tried again once the cooldown is over


def test_a_daily_quota_error_skips_the_retries() -> None:
    quota = rate_limited("429 RESOURCE_EXHAUSTED {'retryDelay': '36586s'} requests per day limit exceeded")
    primary = FlakyModel(errors=[quota])
    backup = FlakyModel(errors=[])
    client = ChainClient([("primary", primary), ("backup", backup)])

    result = client.chat(request())

    assert (result.model, primary.calls, client.slept) == ("backup", 1, [])
    assert retry_delay_seconds(quota) == 36586
    assert retry_delay_seconds(ValueError("no hint")) is None


def test_a_short_retry_hint_from_the_provider_is_honoured() -> None:
    per_minute = rate_limited("429 RESOURCE_EXHAUSTED requests per minute limit exceeded 'retryDelay': '57s'")
    model = FlakyModel(errors=[per_minute])
    client = ChainClient([("only", model)])

    result = client.chat(request())

    assert (result.model, result.retries, model.calls) == ("only", 1, 2)
    assert client.slept == [58.0]  # the hint plus one second, not the 1 second backoff


def test_non_retryable_errors_fall_back_at_once() -> None:
    primary = FlakyModel(errors=[ValueError("400 bad request")])
    backup = FlakyModel(errors=[])
    client = ChainClient([("primary", primary), ("backup", backup)])
    assert client.chat(request()).model == "backup"
    assert (primary.calls, client.slept) == (1, [])


def test_error_when_every_model_fails_and_keys_are_scrubbed() -> None:
    failing = FlakyModel(errors=[ValueError("bad key sk-secret-123 rejected")])
    client = ChainClient([("only", failing)], anthropic_api_key="sk-secret-123")
    with pytest.raises(LLMError) as raised:
        client.chat(request())
    assert "sk-secret-123" not in str(raised.value)
    assert "***" in str(raised.value)


def test_usage_is_estimated_when_the_provider_reports_none() -> None:
    client = ChainClient([("fake", FakeListChatModel(responses=["four words of text"]))])
    result = client.chat(request())
    assert result.estimated is True
    assert result.output_tokens == (len("four words of text") + len("[]")) // 4  # about 4 characters per token


def test_cost_estimate() -> None:
    assert estimate_cost_usd("scripted-policy", 1_000_000, 1_000_000) == 0
    assert estimate_cost_usd("gemini-flash-latest", 1_000_000, 1_000_000) == pytest.approx(2.8)
    assert estimate_cost_usd("gemini-flash-lite-latest", 1_000_000, 0) == pytest.approx(0.1)
    assert estimate_cost_usd("unknown-model", 1000, 1000) == 0
