"""Starlette app: chat UI, history API and the NDJSON chat stream."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import uvicorn
from starlette.applications import Starlette
from starlette.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import agent, config, confirmations, db, digest, llm, mcp_client, rollout, voice, watcher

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
        models = llm.configured_models()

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
            "voice": voice.status(),
            "digest": digest.get_status(),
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


async def digest_run(_request):
    return JSONResponse(await digest.run_digest())


async def rollout_schedule(request):
    """Feature #11 — manually queue a rollout check from the UI or API."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON"}, status_code=400)
    namespace  = str(body.get("namespace") or "").strip()
    deployment = str(body.get("deployment") or "").strip()
    conv_id    = str(body.get("conversation_id") or "").strip()
    cluster    = str(body.get("cluster") or "").strip()
    if not namespace or not deployment:
        return JSONResponse({"error": "namespace and deployment are required"}, status_code=400)
    rollout.schedule(namespace, deployment, conv_id, cluster=cluster)
    return JSONResponse({"ok": True, "namespace": namespace, "deployment": deployment,
                         "check_after": config.ROLLOUT_CHECK_DELAY})


async def conversation_archive(request):
    """Feature — Archive a conversation by id."""
    conv_id = request.path_params["conv_id"]
    ok = db.archive_conversation(conv_id)
    if not ok:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    return JSONResponse({"archived": True, "id": conv_id})


async def conversation_unarchive(request):
    """Feature — Restore an archived conversation."""
    conv_id = request.path_params["conv_id"]
    ok = db.unarchive_conversation(conv_id)
    if not ok:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    return JSONResponse({"archived": False, "id": conv_id})


async def archive_list(request):
    """Feature — List all archived conversations with optional search."""
    q     = (request.query_params.get("q") or "").strip()
    limit = min(int(request.query_params.get("limit", "100")), 500)
    items = db.list_archived_conversations(q=q, limit=limit)
    return JSONResponse({"conversations": items, "total": len(items)})


async def models_endpoint(_request):
    provider = config.LLM_PROVIDER
    models = llm.configured_models()
    if provider == "ollama":
        try:
            models = await llm.list_models()
        except Exception as exc:
            logger.warning("Could not list Ollama models: %s", exc)
    return JSONResponse(
        {
            "provider": provider,
            "models": models,
            "current": llm.active_model(),
        }
    )


async def chat_confirm(request):
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    token = str(body.get("token") or "").strip()
    if not token:
        return JSONResponse({"error": "token is required"}, status_code=400)
    approved = bool(body.get("approved"))
    resolved = confirmations.resolve(token, approved)
    if not resolved:
        return JSONResponse(
            {"error": "This approval is unknown or already decided."},
            status_code=409,
        )
    return JSONResponse({"ok": True, "approved": approved})


def _fence(text: str) -> str:
    fence = "````" if "```" in (text or "") else "```"
    return f"{fence}\n{text or ''}\n{fence}"


def _export_markdown(conversation: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    created = time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(conversation.get("created_at") or time.time())
    )
    lines = [
        f"# {conversation.get('title') or 'KubePilot chat'}",
        "",
        f"_Exported from KubePilot · {created}_",
        "",
    ]
    for message in messages:
        role = "🧑 You" if message.get("role") == "user" else "🤖 KubePilot"
        lines.append(f"## {role}")
        lines.append("")
        lines.append(message.get("content") or "_(empty)_")
        steps = message.get("steps") or []
        if steps:
            lines.append("")
            lines.append("<details><summary>Tool calls</summary>")
            lines.append("")
            for step in steps:
                status = step.get("status") or "?"
                lines.append(
                    f"**`{step.get('tool')}`** — {status}, "
                    f"{step.get('duration_ms', 0)} ms"
                )
                lines.append("")
                lines.append(_fence(json.dumps(step.get("args") or {}, ensure_ascii=False)))
                if step.get("result"):
                    lines.append("")
                    lines.append(_fence(str(step.get("result"))))

                lines.append("")
            lines.append("</details>")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


async def conversation_export(request):
    conv_id = request.path_params["conv_id"]
    conversation = db.get_conversation(conv_id)
    if not conversation:
        return JSONResponse({"error": "Conversation not found"}, status_code=404)
    fmt = request.query_params.get("format", "md").lower()
    messages = db.get_messages(conv_id)
    if fmt == "html":
        html = _export_html(conversation, messages)
        filename = re.sub(r"[^a-z0-9-_ ]", "", (conversation.get("title") or "chat").lower())
        filename = re.sub(r"\s+", "-", filename.strip()) or "kubepilot-chat"
        return Response(
            html,
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.html"',
                "Cache-Control": "no-store",
            },
        )
    markdown = _export_markdown(conversation, messages)
    filename = re.sub(r"[^a-z0-9-_ ]", "", (conversation.get("title") or "chat").lower())
    filename = re.sub(r"\s+", "-", filename.strip()) or "kubepilot-chat"
    return Response(
        markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}.md"',
            "Cache-Control": "no-store",
        },
    )


def _export_html(conversation: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    """Feature #13 — self-contained HTML export with inline styles."""
    import html as html_mod
    import re as _re
    created = time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(conversation.get("created_at") or time.time())
    )
    title_esc = html_mod.escape(conversation.get("title") or "KubePilot chat")

    def md_to_html(text: str) -> str:
        lines = html_mod.escape(text or "").split("\n")
        out: list[str] = []
        in_code = False
        in_ul = False
        for line in lines:
            if line.startswith("```"):
                if in_ul: out.append("</ul>"); in_ul = False
                if in_code: out.append("</code></pre>"); in_code = False
                else: out.append("<pre><code>"); in_code = True
                continue
            if in_code: out.append(line + "\n"); continue
            if in_ul and not _re.match(r'^\s*[-*]\s', line):
                out.append("</ul>"); in_ul = False
            m = _re.match(r'^(#{1,4})\s+(.*)', line)
            if m:
                lvl = min(len(m.group(1)) + 1, 5)
                out.append(f"<h{lvl}>{m.group(2)}</h{lvl}>"); continue
            if line.startswith("|") and "|" in line[1:]:
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if _re.match(r'^[\s|:-]+$', line.replace(" ", "")): continue
                row = "".join(f"<td>{c}</td>" for c in cells)
                out.append(f"<tr>{row}</tr>"); continue
            if _re.match(r'^\s*[-*]\s', line):
                if not in_ul: out.append("<ul>"); in_ul = True
                cleaned = _re.sub(r'^\s*[-*]\s', '', line)
                out.append(f"<li>{cleaned}</li>"); continue
            if _re.match(r'^---+$', line.strip()):
                out.append("<hr/>"); continue
            line = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', line)
            line = _re.sub(r'`([^`]+)`', r'<code>\1</code>', line)
            line = _re.sub(r'\*([^*]+)\*', r'<em>\1</em>', line)
            if line.strip(): out.append(f"<p>{line}</p>")
        if in_ul: out.append("</ul>")
        if in_code: out.append("</code></pre>")
        return "\n".join(out)

    rows_html = ""
    for msg in messages:
        role    = msg.get("role", "assistant")
        content = msg.get("content") or ""
        ts      = time.strftime("%H:%M", time.localtime(msg.get("created_at") or 0))
        label   = "You" if role == "user" else "KubePilot"
        cls     = "user" if role == "user" else "assistant"
        body    = md_to_html(content)
        steps   = msg.get("steps") or []
        tools_html = ""
        if steps:
            tool_rows = "".join(
                f'<tr><td><code>{html_mod.escape(str(s.get("tool","?")))}</code></td>'
                f'<td>{html_mod.escape(str(s.get("status","?")))}</td>'
                f'<td>{s.get("duration_ms",0)} ms</td></tr>'
                for s in steps
            )
            tools_html = (
                f'<details class="tools"><summary>{len(steps)} tool call(s)</summary>'
                f'<table><tr><th>Tool</th><th>Status</th><th>Duration</th></tr>'
                f'{tool_rows}</table></details>'
            )
        rows_html += (
            f'<div class="msg {cls}">'
            f'<div class="meta"><span class="label">{html_mod.escape(label)}</span>'
            f'<span class="ts">{ts}</span></div>'
            f'<div class="bubble">{body}</div>{tools_html}</div>\n'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>{title_esc} · KubePilot export</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#070a12;color:#e9eefb;padding:32px 16px;line-height:1.65}}
.container{{max-width:860px;margin:0 auto}}
.header{{border-bottom:1px solid rgba(148,163,184,.2);padding-bottom:18px;margin-bottom:28px}}
.header h1{{font-size:20px;font-weight:650;letter-spacing:-.01em}}
.header p{{font-size:12px;color:#64748b;margin-top:4px}}
.msg{{margin-bottom:24px}}
.meta{{display:flex;align-items:center;gap:8px;margin-bottom:6px;font-size:11.5px}}
.label{{font-weight:600;color:#a5b4fc}}
.msg.user .label{{color:#c7d2fe}}
.ts{{color:#64748b;font-family:ui-monospace,monospace;font-size:10.5px}}
.bubble{{padding:12px 16px;border-radius:14px;font-size:14px;border:1px solid rgba(148,163,184,.13);background:rgba(19,26,43,.9);max-width:100%;overflow-wrap:anywhere}}
.msg.user .bubble{{background:linear-gradient(150deg,rgba(99,102,241,.88),rgba(139,92,246,.82));border-color:rgba(165,180,252,.3);color:#fff}}
.bubble p{{margin:0 0 8px}}.bubble p:last-child{{margin:0}}
.bubble h2,.bubble h3,.bubble h4{{margin:12px 0 6px;font-size:14.5px;font-weight:650}}
.bubble pre{{background:rgba(2,6,16,.72);border:1px solid rgba(148,163,184,.13);border-radius:9px;padding:11px 13px;overflow-x:auto;font-family:ui-monospace,monospace;font-size:11.8px;color:#d6deeb;white-space:pre-wrap;word-break:break-word;margin:8px 0}}
.bubble code{{background:rgba(124,140,255,.14);color:#c7d2fe;padding:1px 5px;border-radius:4px;font-family:ui-monospace,monospace;font-size:12px}}
.bubble pre code{{background:none;color:inherit;padding:0}}
.bubble table{{width:100%;border-collapse:collapse;font-size:12.5px;margin:8px 0}}
.bubble th,.bubble td{{padding:7px 10px;border-bottom:1px solid rgba(148,163,184,.13);text-align:left}}
.bubble th{{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:#93a1b8;background:rgba(148,163,184,.06)}}
.bubble ul{{margin:6px 0 8px;padding-left:18px}}.bubble li{{margin:3px 0}}
.bubble hr{{border:0;border-top:1px solid rgba(148,163,184,.2);margin:12px 0}}
.bubble strong{{color:#fff;font-weight:620}}
.tools{{margin-top:8px;font-size:11.5px}}
.tools summary{{cursor:pointer;color:#64748b;padding:4px 0}}
.tools table{{width:100%;border-collapse:collapse;margin-top:6px;font-size:11px}}
.tools th,.tools td{{padding:5px 8px;border-bottom:1px solid rgba(148,163,184,.1);text-align:left}}
.tools th{{color:#64748b;font-weight:600}}
.footer{{margin-top:40px;padding-top:16px;border-top:1px solid rgba(148,163,184,.13);font-size:11px;color:#64748b;text-align:center}}
</style>
</head>
<body>
<div class="container">
  <div class="header"><h1>{title_esc}</h1><p>Exported from KubePilot · {created}</p></div>
  {rows_html}
  <div class="footer">KubePilot · {created}</div>
</div>
</body>
</html>"""


async def cluster_info(_request):
    context = ""
    contexts: list[str] = []
    namespaces: list[str] = []
    errors: list[str] = []

    rc, out, _ = await watcher._run_kubectl(["config", "current-context"], timeout=10)
    if rc == 0:
        context = out.strip()
    rc, out, err = await watcher._run_kubectl(
        ["config", "get-contexts", "-o", "name"], timeout=10
    )
    if rc == 0:
        contexts = [line.strip() for line in out.splitlines() if line.strip()]
    else:
        errors.append((err or "kubectl config failed").strip()[:200])

    rc, out, err = await watcher._run_kubectl(
        ["get", "namespaces", "-o", "name", "--no-headers"], timeout=10
    )
    if rc == 0:
        namespaces = sorted(
            line.strip().split("/", 1)[1]
            for line in out.splitlines()
            if "/" in line
        )
    else:
        errors.append((err or "kubectl get namespaces failed").strip()[:200])

    return JSONResponse(
        {
            "context": context,
            "contexts": contexts,
            "namespaces": namespaces,
            "error": "; ".join(errors) or None,
        }
    )


async def watcher_mutes(request):
    if request.method == "GET":
        return JSONResponse({"mutes": db.list_alert_mutes()})
    if request.method == "DELETE":
        namespace = (request.query_params.get("namespace") or "").strip()
        pod = (request.query_params.get("pod") or "").strip()
        if not namespace or not pod:
            return JSONResponse(
                {"error": "namespace and pod are required"}, status_code=400
            )
        return JSONResponse({"unmuted": db.remove_alert_mute(namespace, pod)})

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    namespace = str(body.get("namespace") or "").strip()
    pod = str(body.get("pod") or "").strip()
    if not namespace or not pod:
        return JSONResponse(
            {"error": "namespace and pod are required"}, status_code=400
        )
    try:
        hours = float(body.get("hours") or config.ALERT_MUTE_HOURS)
    except (TypeError, ValueError):
        hours = config.ALERT_MUTE_HOURS
    mute = db.add_alert_mute(namespace, pod, body.get("reason"), hours)
    return JSONResponse(mute)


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


async def voice_transcribe(request):
    if not voice.enabled():
        return JSONResponse(
            {"error": "Voice is disabled. Set ELEVENLABS_API_KEY in webapp/.env."},
            status_code=503,
        )

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > config.VOICE_MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "Recording is too long."}, status_code=413)

    audio = await request.body()
    if not audio:
        return JSONResponse({"error": "No audio received."}, status_code=400)
    if len(audio) > config.VOICE_MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "Recording is too long."}, status_code=413)

    try:
        text = await voice.transcribe(
            audio, request.headers.get("content-type", "audio/webm")
        )
    except voice.VoiceError as exc:
        logger.warning("Voice transcription failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)
    return JSONResponse({"text": text})


async def voice_speak(request):
    if not voice.enabled():
        return JSONResponse(
            {"error": "Voice is disabled. Set ELEVENLABS_API_KEY in webapp/.env."},
            status_code=503,
        )
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    text = str(body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)

    voice_id = str(body.get("voice_id") or "").strip() or None
    try:
        speed = float(body["speed"]) if body.get("speed") is not None else None
    except (TypeError, ValueError):
        speed = None

    try:
        audio = await voice.synthesize(text, voice_id=voice_id, speed=speed)
    except voice.VoiceError as exc:
        logger.warning("Voice synthesis failed: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    return Response(
        audio,
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store", "Content-Length": str(len(audio))},
    )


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

    model = str(body.get("model") or "").strip() or None
    # OpenRouter only accepts the configured candidates; Ollama may serve any
    # locally pulled model from the picker.
    if (
        model
        and config.LLM_PROVIDER == "openrouter"
        and model not in llm.configured_models()
    ):
        logger.info("Ignoring unknown model request: %s", model)
        model = None
    scope: dict[str, Any] = {}
    if body.get("namespace"):
        scope["namespace"] = str(body["namespace"]).strip()
    if body.get("context"):
        scope["context"] = str(body["context"]).strip()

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
                "model": model or llm.active_model(),
            }
        )

        try:
            try:
                async with mcp_client.open_session() as session:
                    tools = await mcp_client.list_tools(session)
                    yield _json_line(
                        {"type": "status", "text": f"Connected to {len(tools)} MCP tools"}
                    )
                    async for event in agent.run_agent(
                        session, tools, history, text, model=model, scope=scope
                    ):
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
                async for event in agent.run_agent(
                    None, [], history, text, model=model, scope=scope
                ):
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
    Route("/api/watcher/mute", watcher_mutes, methods=["GET", "POST", "DELETE"]),
    Route("/api/digest/run", digest_run, methods=["POST"]),
    Route("/api/models", models_endpoint),
    Route("/api/cluster/info", cluster_info),
    Route("/api/chat/confirm", chat_confirm, methods=["POST"]),
    Route("/api/conversations", conversations, methods=["GET", "POST"]),
    Route("/api/conversations/{conv_id}", conversation_detail, methods=["GET", "PATCH", "DELETE"]),
    Route("/api/conversations/{conv_id}/export", conversation_export),
    Route("/api/conversations/{conv_id}/archive", conversation_archive, methods=["POST"]),
    Route("/api/conversations/{conv_id}/unarchive", conversation_unarchive, methods=["POST"]),
    Route("/api/archive", archive_list),
    Route("/api/rollout/schedule", rollout_schedule, methods=["POST"]),
    Route("/api/voice/transcribe", voice_transcribe, methods=["POST"]),
    Route("/api/voice/speak", voice_speak, methods=["POST"]),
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
    digest_task = None
    if config.DIGEST_ENABLED:
        digest_task = asyncio.create_task(digest.loop())
        logger.info(
            "Cluster digest enabled — every %ds (Google Chat: %s)",
            config.DIGEST_INTERVAL_SECONDS,
            "configured" if config.GOOGLE_CHAT_WEBHOOK_URL else "not configured",
        )
    rollout_task = None
    if config.ROLLOUT_TRACKING_ENABLED:
        rollout_task = asyncio.create_task(rollout.loop())
        logger.info("Rollout tracking enabled")
    # Auto-archive conversations older than ARCHIVE_AFTER_DAYS on startup
    try:
        archived = db.auto_archive_old_conversations(config.ARCHIVE_AFTER_DAYS)
        if archived:
            logger.info("Auto-archived %d old conversation(s)", archived)
    except Exception:
        logger.exception("Auto-archive failed")
    logger.info(
        "KubePilot webapp ready — MCP %s, provider %s, model %s",
        config.MCP_SSE_URL, config.LLM_PROVIDER, llm.active_model()
    )
    try:
        yield
    finally:
        for task in (watcher_task, digest_task, rollout_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
                await task
            except asyncio.CancelledError:
                pass


app = Starlette(routes=routes, debug=False, lifespan=lifespan)


def main() -> None:
    uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, reload=False)


if __name__ == "__main__":
    main()
