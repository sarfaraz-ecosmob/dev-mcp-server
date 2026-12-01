"""Starlette app: chat UI, history API and the NDJSON chat stream."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import uvicorn
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import agent, config, db, llm, mcp_client, watcher

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("kubepilot.webapp")


def _json_line(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


async def index(_request):
    return FileResponse(config.STATIC_DIR / "index.html")


async def health(_request):
    mcp: dict[str, Any] = {"connected": False, "tool_count": 0, "error": None, "url": config.MCP_SSE_URL}
    try:
        async with mcp_client.open_session(timeout=6) as session:
            tools = await mcp_client.list_tools(session)
            mcp.update(connected=True, tool_count=len(tools))
    except Exception as exc:
        mcp["error"] = str(exc)

    models: list[str] = []
    llm_error = None
    provider = config.LLM_PROVIDER
    model = llm.active_model()
    if provider == "ollama":
        try:
            models = await llm.list_models()
        except Exception as exc:
            llm_error = str(exc)
        available = model in models
        url = config.OLLAMA_URL
    else:
        available = bool(config.OPENROUTER_API_KEY)
        url = config.OPENROUTER_URL
        models = []

    return JSONResponse(
        {
            "mcp": mcp,
            "llm": {
                "provider": provider,
                "url": url,
                "model": model,
                "available": available,
                "models": models,
                "error": llm_error,
            },
            # Backwards-compatible alias for the existing frontend.
            "ollama": {
                "url": url,
                "model": model,
                "available": available,
                "models": models,
                "error": llm_error,
            },
            "max_tool_rounds": config.MAX_TOOL_ROUNDS,
            "watcher": watcher.get_status(),
        }
    )


async def tools_endpoint(_request):
    try:
        async with mcp_client.open_session(timeout=8) as session:
            tools = await mcp_client.list_tools(session)
    except Exception as exc:
        return JSONResponse({"error": str(exc), "tools": []}, status_code=503)
    return JSONResponse({"tools": tools, "count": len(tools)})


async def watcher_status(_request):
    return JSONResponse(watcher.get_status())


async def watcher_events(request):
    try:
        limit = int(request.query_params.get("limit", "50"))
    except (TypeError, ValueError):
        limit = 50
    return JSONResponse({"events": db.list_watcher_events(limit)})


async def watcher_check(request):
    result = await watcher.run_check()
    return JSONResponse(result)


async def watcher_conversation(_request):
    conv = db.get_or_create_watcher_conversation()
    return JSONResponse(conv)


async def conversations(request):
    if request.method == "POST":
        body = await request.json() if await request.body() else {}
        return JSONResponse(db.create_conversation((body or {}).get("title") or "New chat"))
    return JSONResponse({"conversations": db.list_conversations()})


async def conversation_detail(request):
    conv_id = request.path_params["conv_id"]
    if request.method == "DELETE":
        return JSONResponse({"deleted": db.delete_conversation(conv_id)})
    if request.method == "PATCH":
        body = await request.json()
        updated = db.rename_conversation(conv_id, str(body.get("title", "")))
        if not updated:
            return JSONResponse({"error": "Conversation not found"}, status_code=404)
        return JSONResponse(updated)

    conversation = db.get_conversation(conv_id)
    if not conversation:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    conversation["messages"] = db.get_messages(conv_id)
    return JSONResponse(conversation)


async def chat(request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    text = str(body.get("message") or "").strip()
    if not text:
        return JSONResponse({"error": "message is required"}, status_code=400)
    if len(text) > 8000:
        return JSONResponse({"error": "message is too long"}, status_code=400)

    conversation = db.ensure_conversation(body.get("conversation_id"), text)
    conv_id = conversation["id"]
    db.add_message(conv_id, "user", text)

    previous = db.get_messages(conv_id)[:-1]
    history = [
        {"role": message["role"], "content": message["content"][: config.HISTORY_MESSAGE_CHARS]}
        for message in previous
        if message["role"] in ("user", "assistant") and message["content"]
    ][-config.HISTORY_TURNS :]

    async def event_stream() -> AsyncIterator[str]:
        steps: list[dict[str, Any]] = []
        final_text = ""
        error_text = ""
        saved: dict[str, Any] | None = None

        def track(event: dict[str, Any]) -> None:
            nonlocal final_text
            if event.get("type") == "step":
                step = event["step"]
                steps[:] = [s for s in steps if s.get("id") != step.get("id")] + [step]
            elif event.get("type") == "final":
                final_text = event.get("content", "")

        yield _json_line(
            {
                "type": "meta",
                "conversation_id": conv_id,
                "title": conversation["title"],
                "model": llm.active_model(),
            }
        )

        try:
            try:
                async with mcp_client.open_session() as session:
                    tools = await mcp_client.list_tools(session)
                    yield _json_line(
                        {"type": "status", "text": f"Connected to {len(tools)} MCP tools"}
                    )
                    async for event in agent.run_agent(session, tools, history, text):
                        track(event)
                        yield _json_line(event)
            except mcp_client.MCPUnavailable as exc:
                logger.warning("MCP unavailable: %s", exc)
                yield _json_line(
                    {
                        "type": "step",
                        "step": {
                            "id": 0,
                            "tool": "mcp_connection",
                            "args": {"url": config.MCP_SSE_URL},
                            "status": "error",
                            "ok": False,
                            "result": str(exc),
                            "duration_ms": 0,
                        },
                    }
                )
                yield _json_line(
                    {
                        "type": "status",
                        "text": "No live cluster tools — answering without MCP",
                    }
                )
                async for event in agent.run_agent(None, [], history, text):
                    track(event)
                    yield _json_line(event)
        except llm.LLMError as exc:
            error_text = str(exc)
            logger.warning("LLM error: %s", exc)
            yield _json_line({"type": "error", "message": error_text})
        except Exception as exc:  # keep the stream well-formed no matter what
            error_text = f"Unexpected error: {exc}"
            logger.exception("chat stream failed")
            yield _json_line({"type": "error", "message": error_text})
        finally:
            content = final_text.strip()
            if not content and error_text:
                content = f"⚠️ {error_text}"
            if content or steps:
                saved = db.add_message(conv_id, "assistant", content, steps)
            else:
                db.touch_conversation(conv_id)

        yield _json_line(
            {
                "type": "done",
                "conversation_id": conv_id,
                "message": saved,
                "error": error_text or None,
            }
        )

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


routes = [
    Route("/", index),
    Route("/api/health", health),
    Route("/api/tools", tools_endpoint),
    Route("/api/watcher", watcher_status),
    Route("/api/watcher/events", watcher_events),
    Route("/api/watcher/check", watcher_check, methods=["POST"]),
    Route("/api/watcher/conversation", watcher_conversation),
    Route("/api/conversations", conversations, methods=["GET", "POST"]),
    Route("/api/conversations/{conv_id}", conversation_detail, methods=["GET", "PATCH", "DELETE"]),
    Route("/api/chat", chat, methods=["POST"]),
    Mount("/static", app=StaticFiles(directory=str(config.STATIC_DIR)), name="static"),
]

@asynccontextmanager
async def lifespan(_app: Starlette):
    db.init_db()
    watcher.start()
    watcher_task = None
    if config.WATCHER_ENABLED:
        watcher_task = asyncio.create_task(watcher.loop())
        logger.info(
            "Background watcher enabled — every %ds", config.WATCHER_INTERVAL_SECONDS
        )
    logger.info(
        "KubePilot webapp ready — MCP %s, provider %s, model %s", config.MCP_SSE_URL, config.LLM_PROVIDER, llm.active_model()
    )
    try:
        yield
    finally:
        if watcher_task is not None:
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass


app = Starlette(routes=routes, debug=False, lifespan=lifespan)


def main() -> None:
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, reload=False)


if __name__ == "__main__":
    main()
