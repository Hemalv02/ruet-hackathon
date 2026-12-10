from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from openai import AsyncOpenAI

from app.services.compiler.prompt import OUTPUT_SCHEMA, PROMPT_VERSION, system_prompt, user_message

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high"]
MAX_RULE_TEXT_CHARS = 6000


class TranslationError(Exception):
    pass


class RuleTranslator(Protocol):
    async def translate(
        self,
        text: str,
        feedback: list[str] | None = None,
        previous: dict[str, Any] | None = None,
        effort: ReasoningEffort | None = None,
        model: str | None = None,
    ) -> dict[str, Any]: ...


class OpenAIRuleTranslator:
    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        reasoning_effort: ReasoningEffort,
        timeout_seconds: float,
    ) -> None:
        self.client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_seconds = timeout_seconds

    async def translate(
        self,
        text: str,
        feedback: list[str] | None = None,
        previous: dict[str, Any] | None = None,
        effort: ReasoningEffort | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        if len(text) > MAX_RULE_TEXT_CHARS:
            raise TranslationError("rule text too long")
        try:
            response = await self.client.responses.create(
                model=model or self.model,
                instructions=system_prompt(),
                input=user_message(text, feedback, previous),
                text={
                    "format": {
                        "type": "json_schema",
                        "name": "compiled_rule",
                        "schema": OUTPUT_SCHEMA,
                        "strict": True,
                    }
                },
                reasoning={"effort": effort or self.reasoning_effort},
                tools=[],
                store=False,
                max_output_tokens=16000,
                prompt_cache_key=PROMPT_VERSION,
                timeout=self.timeout_seconds,
            )
        except Exception as error:
            raise TranslationError(f"OpenAI call failed: {type(error).__name__}: {error}") from error
        if response.status != "completed":
            raise TranslationError(f"response status {response.status}")
        raw = response.output_text
        if not raw:
            raise TranslationError("empty or refused output")
        try:
            payload = json.loads(raw)
        except ValueError as error:
            raise TranslationError("output is not JSON") from error
        if not isinstance(payload, dict) or not isinstance(payload.get("rule"), dict):
            raise TranslationError("output has no rule object")
        return payload["rule"]
