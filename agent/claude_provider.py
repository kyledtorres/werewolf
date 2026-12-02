"""Claude as the agent's model

Configuration (environment or the gitignored .env):
- ANTHROPIC_API_KEY
- ANTHROPIC_MODEL    (default claude-sonnet-5-5)
- ANTHROPIC_EFFORT   (default medium)

Answers are constrained to the caller's JSON schema with structured outputs
(``output_config.format``). Server-side refusal fallbacks are on: if the model
declines a request, the API retries it on a fallback model inside the same call.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import anthropic

from examples.llm.providers import ProviderError

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_EFFORT = "medium"
MAX_TOKENS = 16000  # includes the model's thinking; answers themselves are short


class ClaudeProvider:
    def __init__(self, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT) -> None:
        self.model = model
        self.effort = effort
        # Retries are handled by the agent (one retry, then a fallback move), so
        # the SDK's own retries are off to keep each decision inside the turn clock.
        self._client = anthropic.Anthropic(max_retries=0)

    def __repr__(self) -> str:
        return f"ClaudeProvider(model={self.model!r}, effort={self.effort!r})"

    def complete_structured(
        self, messages: list[dict], schema_name: str, schema: dict, *, timeout: float | None = None
    ) -> dict:
        # System and user content may be lists of text blocks carrying cache_control
        # markers (prompt caching); they are passed through unchanged.
        system_parts = [m["content"] for m in messages if m["role"] == "system"]
        system = system_parts[0] if len(system_parts) == 1 else "\n\n".join(_text(c) for c in system_parts)
        convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        client = self._client.with_options(timeout=timeout) if timeout else self._client
        try:
            response = client.beta.messages.create(
                model=self.model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=convo,
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": schema},
                },
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError:
            raise ProviderError("Claude request failed: ANTHROPIC_API_KEY was rejected") from None
        except anthropic.RateLimitError:
            raise ProviderError("Claude request failed: rate limited") from None
        except anthropic.APIStatusError as exc:
            raise ProviderError(f"Claude request failed (HTTP {exc.status_code})") from None
        except anthropic.APIConnectionError as exc:  # includes timeouts
            raise ProviderError(f"Claude request failed ({type(exc).__name__})") from None

        _record_usage(self.model, response.usage)
        if response.stop_reason == "refusal":
            raise ProviderError("the model declined to answer")
        if response.stop_reason == "max_tokens":
            raise ProviderError("the model ran out of tokens")
        text = "".join(b.text for b in response.content if b.type == "text")
        try:
            data = json.loads(text)
        except ValueError:
            raise ProviderError("the model's reply was not valid JSON") from None
        if not isinstance(data, dict):
            raise ProviderError("the model's reply was not a JSON object")
        return data


def _text(content) -> str:
    """Flatten text-block lists to a plain string."""
    if isinstance(content, str):
        return content
    return "\n\n".join(b.get("text", "") for b in content)


USAGE_LOG = Path(__file__).resolve().parent.parent / "logs" / "usage.jsonl"


def _record_usage(model: str, usage) -> None:
    """Append token counts for each call to logs/usage.jsonl (for cost tracking)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    try:
        USAGE_LOG.parent.mkdir(exist_ok=True)
        row = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "model": model,
            "input": usage.input_tokens,
            "cache_write": usage.cache_creation_input_tokens or 0,
            "cache_read": usage.cache_read_input_tokens or 0,
            "output": usage.output_tokens,
        }
        with USAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception as exc:  # never let bookkeeping break a game
        print(f"[claude_provider] could not record usage: {exc}")


class _FlattenedProvider:
    """Lets a provider without prompt caching (OpenAI) accept text-block lists."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.model = getattr(inner, "model", "?")

    def complete_structured(self, messages, schema_name, schema, *, timeout=None):
        flat = [{"role": m["role"], "content": _text(m["content"])} for m in messages]
        return self._inner.complete_structured(flat, schema_name, schema, timeout=timeout)


def provider_from_env():
    """Claude if ANTHROPIC_API_KEY is set, else the starter's OpenAI provider."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return ClaudeProvider(
            os.environ.get("ANTHROPIC_MODEL") or DEFAULT_MODEL,
            os.environ.get("ANTHROPIC_EFFORT") or DEFAULT_EFFORT,
        )
    from examples.llm.providers import provider_from_env as openai_from_env

    return _FlattenedProvider(openai_from_env())


