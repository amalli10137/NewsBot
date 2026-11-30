"""Thin async wrapper around the official google-genai Interactions & Embeddings APIs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from google import genai
from pydantic import BaseModel

logger = logging.getLogger("newsbot.llm")

T = TypeVar("T", bound=BaseModel)
ToolHandler = Callable[[dict[str, Any]], Awaitable[Any] | Any]

TRANSIENT_ERROR_MARKERS = (
    "429",
    "500",
    "502",
    "503",
    "504",
    "unavailable",
    "resource_exhausted",
    "timeout",
    "connection",
)


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class GeminiClient:
    """Async Gemini client built on google-genai Interactions API + embed_content."""

    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY is required. Run `newsbot setup` or set it in .env.")
        self._client = genai.Client(api_key=api_key)

    async def _create_interaction_with_retry(self, kwargs: dict[str, Any], max_attempts: int = 3) -> Any:
        delay = 1.5
        for attempt in range(1, max_attempts + 1):
            try:
                return await self._client.aio.interactions.create(**kwargs)
            except Exception as exc:
                if attempt >= max_attempts or not _is_transient_error(exc):
                    raise
                logger.warning(
                    "Transient Gemini API error (attempt %d/%d): %s — retrying in %.1fs",
                    attempt,
                    max_attempts,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
                delay *= 2.0
        raise RuntimeError("Unreachable retry state")

    async def generate_json(
        self,
        *,
        model: str,
        prompt: str,
        schema_model: type[T],
        system_instruction: str | None = None,
        thinking_level: str | None = None,
    ) -> T:
        """Generate structured JSON validated against a Pydantic schema."""
        kwargs: dict[str, Any] = {
            "model": model,
            "input": prompt,
            "response_format": schema_model.model_json_schema(),
            "response_mime_type": "application/json",
            "store": False,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if thinking_level:
            kwargs["generation_config"] = {"thinking_level": thinking_level}

        interaction = await self._create_interaction_with_retry(kwargs)
        raw_text = _strip_json_fences(interaction.output_text or "")
        return schema_model.model_validate_json(raw_text)

    async def generate_text(
        self,
        *,
        model: str,
        prompt: str,
        system_instruction: str | None = None,
        thinking_level: str | None = None,
        store: bool = False,
        previous_interaction_id: str | None = None,
    ) -> tuple[str, str | None]:
        """Generate plain text via Interactions API, returning (text, interaction_id)."""
        kwargs: dict[str, Any] = {
            "model": model,
            "input": prompt,
            "store": store,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if thinking_level:
            kwargs["generation_config"] = {"thinking_level": thinking_level}
        if previous_interaction_id and store:
            kwargs["previous_interaction_id"] = previous_interaction_id

        interaction = await self._create_interaction_with_retry(kwargs)
        return (interaction.output_text or "").strip(), getattr(interaction, "id", None)

    async def embed_texts(self, *, model: str, texts: list[str]) -> list[list[float]]:
        """Batch-embed short strings using gemini-embedding-001."""
        if not texts:
            return []
        try:
            resp = await self._client.aio.models.embed_content(
                model=model,
                contents=texts,
            )
            embeddings = resp.embeddings or []
            return [list(emb.values or []) for emb in embeddings]
        except Exception as exc:
            logger.warning("Embedding request failed (clustering will fall back to labels): %s", exc)
            return [[] for _ in texts]

    async def chat_with_tools(
        self,
        *,
        model: str,
        user_message: str,
        system_instruction: str,
        tools: list[dict[str, Any]],
        tool_handlers: dict[str, ToolHandler],
        thinking_level: str | None = None,
        previous_interaction_id: str | None = None,
        max_rounds: int = 6,
    ) -> tuple[str, str | None]:
        """Run a stateful multi-turn agent loop handling Interactions API function calls."""
        current_input: Any = user_message
        prev_id = previous_interaction_id

        for _ in range(max_rounds):
            kwargs: dict[str, Any] = {
                "model": model,
                "input": current_input,
                "system_instruction": system_instruction,
                "tools": tools,
                "store": True,
            }
            if thinking_level:
                kwargs["generation_config"] = {"thinking_level": thinking_level}
            if prev_id:
                kwargs["previous_interaction_id"] = prev_id

            interaction = await self._create_interaction_with_retry(kwargs)
            prev_id = getattr(interaction, "id", prev_id)

            steps = getattr(interaction, "steps", None) or []
            function_calls = [s for s in steps if getattr(s, "type", None) == "function_call"]
            if not function_calls:
                return (interaction.output_text or "").strip(), prev_id

            results_payload: list[dict[str, Any]] = []
            for call in function_calls:
                call_id = getattr(call, "id", "")
                fn_name = getattr(call, "name", "")
                fn_args = getattr(call, "arguments", None) or {}
                handler = tool_handlers.get(fn_name)
                if not handler:
                    results_payload.append(
                        {
                            "type": "function_result",
                            "call_id": call_id,
                            "name": fn_name,
                            "is_error": True,
                            "result": json.dumps({"error": f"Unknown tool: {fn_name}"}),
                        }
                    )
                    continue

                try:
                    out = handler(fn_args)
                    if hasattr(out, "__await__"):
                        out = await out
                    results_payload.append(
                        {
                            "type": "function_result",
                            "call_id": call_id,
                            "name": fn_name,
                            "result": json.dumps(out, default=str),
                        }
                    )
                except Exception as exc:
                    logger.exception("Tool %s failed", fn_name)
                    results_payload.append(
                        {
                            "type": "function_result",
                            "call_id": call_id,
                            "name": fn_name,
                            "is_error": True,
                            "result": json.dumps({"error": str(exc)}),
                        }
                    )

            current_input = results_payload

        return "I hit my tool-call limit on that request — could you try phrasing it more specifically?", prev_id
