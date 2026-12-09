"""Thin async wrapper around the Kubernetes MCP server (SSE transport).

Each chat turn opens one SSE session, lists the tools and uses it for the
duration of the agent loop. That keeps a single task owning the session, which
the MCP client requires.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from mcp import ClientSession
from mcp.client.sse import sse_client

from . import config


class MCPUnavailable(RuntimeError):
    """Raised when the MCP server cannot be reached."""


@asynccontextmanager
async def open_session(
    url: str | None = None, timeout: float | None = None
) -> AsyncIterator[ClientSession]:
    target = url or config.MCP_SSE_URL
    timeout = timeout or config.MCP_TIMEOUT
    token = config.mcp_token()
    headers = {"Authorization": f"Bearer {token}"} if token else None
    try:
        async with sse_client(target, headers=headers) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                yield session
    except asyncio.TimeoutError as exc:
        raise MCPUnavailable(f"Timed out connecting to the MCP server at {target}") from exc
    except MCPUnavailable:
        raise
    except Exception as exc:  # httpx/anyio raise a variety of transport errors
        raise MCPUnavailable(
            f"Cannot reach the MCP server at {target}: {exc}"
        ) from exc


def _item_to_text(item: Any) -> str:
    kind = getattr(item, "type", None)
    if kind == "text":
        return item.text or ""
    if kind == "resource":
        resource = getattr(item, "resource", None)
        return getattr(resource, "text", "") or str(item)
    return str(item)


def _result_text(result: Any) -> str:
    chunks = [_item_to_text(item) for item in (getattr(result, "content", None) or [])]
    if not any(chunks):
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            chunks.append(json.dumps(structured, indent=2, ensure_ascii=False))
    return "\n".join(chunk for chunk in chunks if chunk).strip()


async def list_tools(session: ClientSession) -> list[dict[str, Any]]:
    response = await session.list_tools()
    tools: list[dict[str, Any]] = []
    for tool in response.tools:
        schema = tool.inputSchema or {}
        tools.append(
            {
                "name": tool.name,
                "description": (tool.description or "").strip(),
                "schema": schema,
                "properties": schema.get("properties", {}) or {},
                "required": schema.get("required", []) or [],
            }
        )
    return tools


async def call_tool(
    session: ClientSession, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """Call a tool and always return a dict so the agent loop never crashes."""
    try:
        result = await asyncio.wait_for(
            session.call_tool(name, args), timeout=config.MCP_TOOL_TIMEOUT
        )
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "text": f"Tool '{name}' timed out after {config.MCP_TOOL_TIMEOUT:.0f}s.",
            "is_error": True,
        }
    except Exception as exc:
        return {"ok": False, "text": f"Tool '{name}' failed: {exc}", "is_error": True}

    text = _result_text(result)
    is_error = bool(getattr(result, "isError", None) or getattr(result, "is_error", False))
    if not text:
        text = "(tool returned no output)"
    return {"ok": not is_error, "text": text, "is_error": is_error}


def truncate(text: str, limit: int | None = None) -> str:
    limit = limit or config.MAX_TOOL_RESULT_CHARS
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} characters]"


def compact_for_model(text: str, limit: int | None = None) -> str:
    """Shrink a tool result before it is fed back to the model.

    Small models on CPU spend most of their time in prompt prefill, so lists
    are reduced to their first few entries (counts and scalars are kept) while
    the UI still receives the full ``truncate()`` output.
    """
    limit = limit or config.MODEL_RESULT_CHARS

    def shrink(value: Any, depth: int = 0) -> Any:
        if depth > 4:
            return "…"
        if isinstance(value, list):
            items = [shrink(item, depth + 1) for item in value[:3]]
            if len(value) > 3:
                items.append(f"… {len(value) - 3} more items omitted")
            return items
        if isinstance(value, dict):
            return {key: shrink(item, depth + 1) for key, item in value.items()}
        if isinstance(value, str) and len(value) > 280:
            return value[:280] + "…"
        return value

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return truncate(text, limit)

    compact = json.dumps(shrink(parsed), ensure_ascii=False, separators=(",", ":"))
    if len(compact) > limit:
        compact = compact[:limit] + "…"
    return compact
