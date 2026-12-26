"""The scripted chat model: a real LangChain chat model with no network behind it.

It replays a fixed policy per scenario (which tools to call in which turn and
what to conclude), so the whole graph, the CLI demo, the tests and CI run
offline with no API key.

It exercises everything around the model for real: tool execution, evidence
ids, the allowlist, the interrupt, verification and the review loop. It says
nothing about model quality, which is what the live eval run is for.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

SCRIPTED_MODEL_NAME = "scripted-policy"

_APPROVING_REVIEW = {
    "approved": True,
    "unsupported_claims": [],
    "notes": "Every claim cites evidence that exists and the cited results support it.",
}


def _estimate_tokens(value: Any) -> int:
    """Rough token count (about four characters per token), good enough for a trace."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return max(1, len(text) // 4)


class ScriptedChatModel(BaseChatModel):
    """Answers from a script instead of calling a provider.

    `agent` says which role is speaking and `hint` carries the counters the
    script is indexed by: `turn` (supervisor decision number, or the tool turn
    of an investigator), `round` (investigation round) and `attempt` (report draft).
    """

    script: dict[str, Any]
    agent: str
    hint: dict[str, int] = Field(default_factory=dict)
    # Names of the tools bound with bind_tools(). Empty means "answer in text".
    tool_names: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return SCRIPTED_MODEL_NAME

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Runnable[Any, AIMessage]:
        """Remember which tools exist. with_structured_output() also goes through here."""
        names = [convert_to_openai_tool(tool)["function"]["name"] for tool in tools]
        return self.model_copy(update={"tool_names": names})

    # -- what the script says -------------------------------------------------

    def _structured_payload(self) -> dict[str, Any] | None:
        """The scripted answer for agents that return structured output, else None."""

        def pick(items: list[dict[str, Any]], index: int) -> dict[str, Any]:
            return items[min(index, len(items) - 1)]  # past the end: repeat the last entry

        match self.agent:
            case "triage":
                return dict(self.script["triage"])
            case "supervisor":
                return pick(self.script["supervisor"], self.hint.get("turn", 0))
            case "runbook":
                return dict(self.script["runbook"])
            case "planner":
                return dict(self.script["plan"])
            case "reporter":
                return pick(self.script["reports"], self.hint.get("attempt", 0))
            case "reviewer":
                return dict(self.script.get("review", _APPROVING_REVIEW))
            case _:
                return None

    def _reply(self) -> AIMessage:
        payload = self._structured_payload()
        if payload is not None:
            if not self.tool_names:
                raise ValueError(f"scripted model expected a structured output schema for agent {self.agent}")
            return AIMessage(content="", tool_calls=[{"name": self.tool_names[0], "args": payload, "id": "call_1"}])

        # Investigators: scripted tool calls per turn, then a written summary.
        rounds: list[dict[str, Any]] = self.script[self.agent]
        plan = rounds[min(self.hint.get("round", 0), len(rounds) - 1)]
        turn = self.hint.get("turn", 0)
        if self.tool_names and turn < len(plan["turns"]):
            calls = [
                {"name": call["tool"], "args": call["args"], "id": f"call_{turn}_{i}"}
                for i, call in enumerate(plan["turns"][turn])
            ]
            return AIMessage(content="", tool_calls=calls)
        return AIMessage(content=plan["summary"])

    def _with_usage(self, message: AIMessage, messages: list[BaseMessage]) -> AIMessage:
        input_tokens = sum(_estimate_tokens(m.content) for m in messages)
        output_tokens = _estimate_tokens(message.content) + _estimate_tokens([c["args"] for c in message.tool_calls])
        message.usage_metadata = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        }
        return message

    # -- LangChain plumbing ---------------------------------------------------

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._with_usage(self._reply(), messages))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        """Stream text word by word so token events can be demonstrated offline."""
        reply = self._with_usage(self._reply(), messages)
        if reply.tool_calls:
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", tool_calls=reply.tool_calls, usage_metadata=reply.usage_metadata)
            )
            return
        words = str(reply.content).split(" ")
        for i, word in enumerate(words):
            last = i == len(words) - 1
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(
                    content=word if last else word + " ", usage_metadata=reply.usage_metadata if last else None
                )
            )
            if run_manager:
                run_manager.on_llm_new_token(str(chunk.message.content), chunk=chunk)
            yield chunk
