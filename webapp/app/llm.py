"""Minimal streaming client for a local Ollama instance."""

from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

from . import config


class LLMError(RuntimeError):
    """Raised when Ollama rejects a request or is unreachable."""


async def chat_stream(
    messages: list[dict[str, str]], model: str | None = None
) -> AsyncIterator[str]:
    """Yield content deltas from ``POST /api/chat``."""
    payload: dict[str, Any] = {
        "model": model or config.OLLAMA_MODEL,
        "messages": messages,
        "stream": True,
        # Keep the model resident between chat turns; reloading gemma:2b on CPU
        # costs more than the request itself.
        "keep_alive": "30m",
        "options": {
            "temperature": config.OLLAMA_TEMPERATURE,
            "num_ctx": config.OLLAMA_NUM_CTX,
            "num_predict": config.OLLAMA_NUM_PREDICT,
        },
    }
    timeout = httpx.Timeout(config.OLLAMA_TIMEOUT, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "POST", f"{config.OLLAMA_URL}/api/chat", json=payload
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LLMError(
                        f"Ollama returned HTTP {response.status_code} for model "
                        f"'{payload['model']}': {_clean_error(body)}"
                    )
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if data.get("error"):
                        raise LLMError(str(data["error"]))
                    chunk = (data.get("message") or {}).get("content", "")
                    if chunk:
                        yield chunk
                    if data.get("done"):
                        break
    except httpx.ConnectError as exc:
        raise LLMError(
            f"Cannot reach Ollama at {config.OLLAMA_URL}. Is `ollama serve` running?"
        ) from exc
    except httpx.TimeoutException as exc:
        raise LLMError(
            f"Ollama timed out after {config.OLLAMA_TIMEOUT:.0f}s. Try a shorter question."
        ) from exc


def _clean_error(body: str) -> str:
    try:
        data = json.loads(body)
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])
    except json.JSONDecodeError:
        pass
    return body.strip()[:300] or "unknown error"


async def list_models() -> list[str]:
    async with httpx.AsyncClient(timeout=5.0) as client:
        response = await client.get(f"{config.OLLAMA_URL}/api/tags")
        response.raise_for_status()
        data = response.json()
    return [model.get("name", "") for model in data.get("models", [])]


# ---------------------------------------------------------------------------
# OpenRouter (hosted, native tool calling)
# ---------------------------------------------------------------------------

class _Retryable(Exception):
    """Raised for HTTP statuses where trying the next free model makes sense."""


def _openrouter_candidates(preferred: str | None) -> list[str]:
    ordered = []
    for name in [preferred, config.OPENROUTER_MODEL] + [
        m.strip() for m in os.getenv("OPENROUTER_FALLBACK_MODELS", "").split(",") if m.strip()
    ]:
        if name and name not in ordered:
            ordered.append(name)
    # Sensible free fallbacks when nothing else is configured.
    for name in (
        "nvidia/nemotron-3.5-lightning:free",
        "google/gemma-4-26b-a4b-it:free",
        "baidu/ernie-5.5-flash-preview:free",
    ):
        if name not in ordered:
            ordered.append(name)
    return ordered


async def openrouter_stream(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    model: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield token/tool-call events from OpenRouter (OpenAI-compatible SSE).

    Yields ``{"type": "token", "text": ...}`` for content deltas and a single
    final ``{"type": "done", "tool_calls": [...]}`` event. ``tool_calls`` is a
    list of ``{"id", "name", "arguments"}`` with ``arguments`` as a JSON string.
    Retries across free models on 402/429/5xx.
    """
    import os

    if not config.OPENROUTER_API_KEY:
        raise LLMError("OPENROUTER_API_KEY is not set.")

    headers = {
        "Authorization": f"Bearer {config.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost",
        "X-Title": "KubePilot",
    }
    timeout = httpx.Timeout(config.OLLAMA_TIMEOUT, connect=15.0)
    last_error: str | None = None

    for candidate in _openrouter_candidates(model):
        payload: dict[str, Any] = {
            "model": candidate,
            "messages": messages,
            "stream": True,
            "temperature": config.OLLAMA_TEMPERATURE,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        calls: dict[int, dict[str, str]] = {}
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                    "POST", f"{config.OPENROUTER_URL}/chat/completions", json=payload, headers=headers
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", "replace")
                        lowered = body.lower()
                        retryable = response.status_code in (402, 404, 429, 500, 502, 503, 504) or (
                            response.status_code == 400
                            and ("not a valid model" in lowered or "no endpoints" in lowered)
                        )
                        if retryable:
                            last_error = f"{candidate}: HTTP {response.status_code} {body[:160]}"
                            raise _Retryable(last_error)
                        raise LLMError(
                            f"OpenRouter returned HTTP {response.status_code} for "
                            f"'{candidate}': {_clean_error(body)}"
                        )
                    async for line in response.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("error"):
                            raise LLMError(str(chunk["error"]))
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield {"type": "token", "text": content}
                        for tc in delta.get("tool_calls") or []:
                            index = tc.get("index", 0)
                            acc = calls.setdefault(
                                index, {"id": "", "name": "", "arguments": ""}
                            )
                            if tc.get("id"):
                                acc["id"] = tc["id"]
                            function = tc.get("function") or {}
                            if function.get("name"):
                                acc["name"] = function["name"]
                            if function.get("arguments"):
                                acc["arguments"] += function["arguments"]
        except httpx.ConnectError as exc:
            raise LLMError(
                f"Cannot reach OpenRouter at {config.OPENROUTER_URL}."
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMError(
                f"OpenRouter timed out after {config.OLLAMA_TIMEOUT:.0f}s."
            ) from exc
        except _Retryable:
            continue

        tool_calls = [
            calls[index]
            for index in sorted(calls)
            if calls[index].get("name")
        ]
        yield {"type": "done", "tool_calls": tool_calls, "model": candidate}
        return

    raise LLMError(
        f"All OpenRouter models failed. Last error: {last_error or 'unknown'}"
    )


def configured_models() -> list[str]:
    """Models the UI can offer without contacting the provider."""
    if config.LLM_PROVIDER == "openrouter":
        return _openrouter_candidates(None)
    return [config.OLLAMA_MODEL]


def active_model() -> str:
    if config.LLM_PROVIDER == "openrouter":
        return config.OPENROUTER_MODEL
    return config.OLLAMA_MODEL


def active_provider() -> str:
    return config.LLM_PROVIDER
