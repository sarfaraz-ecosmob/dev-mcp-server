"""Scheduled cluster health digest.

Every ``DIGEST_INTERVAL_SECONDS`` the digest loop reads pods and nodes with
kubectl, builds a summary and posts it to the configured Google Chat webhook.
The same summary is appended to a dedicated "Cluster digest" conversation so
it stays visible inside the webapp even without a webhook.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from . import config, db, watcher

logger = logging.getLogger("kubepilot.digest")

_last_digest_at: float | None = None
_last_summary: dict[str, Any] = {}


def _severity_emoji(severity: str) -> str:
    return watcher.SEVERITY_EMOJI.get(severity, "🔵")


def _node_health(data: dict[str, Any]) -> tuple[int, int]:
    items = data.get("items") if isinstance(data, dict) else []
    total = 0
    ready = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        total += 1
        conditions = (item.get("status") or {}).get("conditions") or []
        if any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in conditions
            if isinstance(condition, dict)
        ):
            ready += 1
    return ready, total


def _summarise(pods: dict[str, Any], nodes: dict[str, Any]) -> dict[str, Any]:
    items = pods.get("items") if isinstance(pods, dict) else []
    phases: dict[str, int] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        phase = (item.get("status") or {}).get("phase") or "Unknown"
        phases[phase] = phases.get(phase, 0) + 1
    findings = watcher._parse_pods(pods)
    for finding in findings:
        finding["severity"] = watcher.severity_for(
            finding["reason"], finding["restart_count"]
        )
    critical = [f for f in findings if f["severity"] == "critical"]
    ready, total_nodes = _node_health(nodes)
    return {
        "pods_total": len(items or []),
        "phases": phases,
        "findings": findings,
        "critical": critical,
        "nodes_ready": ready,
        "nodes_total": total_nodes,
    }


# ---------------------------------------------------------------------------
# Webapp renderer — produces structured Markdown that our renderMarkdown()
# turns into a nicely laid-out card inside the chat bubble.
# ---------------------------------------------------------------------------

def render_webapp(summary: dict[str, Any], generated_at: float) -> str:
    """Rich Markdown digest for the in-app conversation bubble."""
    phases     = summary.get("phases") or {}
    unhealthy  = summary.get("findings") or []
    critical   = summary.get("critical") or []
    nodes_ok   = summary["nodes_ready"]
    nodes_tot  = summary["nodes_total"]
    pods_total = summary["pods_total"]
    when       = time.strftime("%Y-%m-%d %H:%M", time.localtime(generated_at))

    # Overall health indicator
    if critical:
        status_line = "🔴 **Action required** — critical issues detected"
    elif unhealthy:
        status_line = "🟠 **Needs attention** — warnings present"
    else:
        status_line = "✅ **Cluster is healthy**"

    lines: list[str] = [
        "## 🗓 Cluster Health Digest",
        f"*Generated {when}*",
        "",
        "---",
        "",
        status_line,
        "",
        "### Infrastructure",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Nodes ready | **{nodes_ok} / {nodes_tot}** |",
        f"| Total pods  | **{pods_total}** |",
        f"| Unhealthy   | **{len(unhealthy)}** ({len(critical)} critical) |",
    ]

    # Pod phase breakdown
    if phases:
        lines += [
            "",
            "### Pod phases",
            "",
            "| Phase | Count |",
            "|-------|-------|",
        ]
        for phase, count in sorted(phases.items()):
            icon = {"Running": "🟢", "Pending": "🟡", "Failed": "🔴",
                    "Succeeded": "✅", "Unknown": "⚪"}.get(phase, "▪")
            lines.append(f"| {icon} {phase} | {count} |")

    # Unhealthy pods
    if unhealthy:
        lines += [
            "",
            "### ⚠ Needs attention",
            "",
        ]
        for f in unhealthy[:10]:
            emoji = _severity_emoji(f["severity"])
            lines.append(
                f"- {emoji} **{f['namespace']}/{f['pod']}** — "
                f"`{f['reason']}` · container `{f['container']}` · "
                f"restarts **{f['restart_count']}**"
            )
        if len(unhealthy) > 10:
            lines.append(f"- *…and {len(unhealthy) - 10} more*")
    else:
        lines += [
            "",
            "✅ No crash-looping, image-pull or OOM-killed containers.",
        ]

    # Feature #12 — weekly restart report (last 7 days)
    since_7d = generated_at - 7 * 86400
    top_pods = db.top_restarting_pods(since=since_7d, limit=8)
    if top_pods:
        lines += [
            "",
            "### 📊 Most restarted pods (last 7 days)",
            "",
            "| Pod | Namespace | Max restarts | Alerts |",
            "|-----|-----------|-------------|--------|",
        ]
        for p in top_pods:
            cluster_tag = f" `[{p['cluster']}]`" if p.get("cluster") else ""
            lines.append(
                f"| `{p['pod']}` | `{p['namespace']}`{cluster_tag} "
                f"| **{p['max_restarts']}** | {p['alert_count']} |"
            )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Google Chat renderer — produces a Cards V2 payload.
# ---------------------------------------------------------------------------

def render_google_chat(summary: dict[str, Any], generated_at: float) -> dict[str, Any]:
    """
    Build a Google Chat Cards V2 payload for the digest.
    Returns a dict ready to be JSON-serialised and POSTed to the webhook.
    """
    phases     = summary.get("phases") or {}
    unhealthy  = summary.get("findings") or []
    critical   = summary.get("critical") or []
    nodes_ok   = summary["nodes_ready"]
    nodes_tot  = summary["nodes_total"]
    pods_total = summary["pods_total"]
    when       = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(generated_at))

    # Header colour/icon driven by overall health
    if critical:
        header_color = "#fb7185"   # red
        header_icon  = "🔴"
        subtitle     = f"Action required · {len(critical)} critical issue{'s' if len(critical) != 1 else ''}"
    elif unhealthy:
        header_color = "#fbbf24"   # amber
        header_icon  = "🟠"
        subtitle     = f"Warnings present · {len(unhealthy)} unhealthy container{'s' if len(unhealthy) != 1 else ''}"
    else:
        header_color = "#34d399"   # green
        header_icon  = "✅"
        subtitle     = "All systems nominal"

    # ── Infrastructure stats row ──────────────────────────────────────────
    stats_widgets = [
        {
            "columns": {
                "columnItems": [
                    {
                        "horizontalSizeStyle": "FILL_AVAILABLE_SPACE",
                        "widgets": [
                            {"decoratedText": {
                                "topLabel": "NODES READY",
                                "text": f"<b>{nodes_ok} / {nodes_tot}</b>",
                                "startIcon": {"knownIcon": "STAR" if nodes_ok == nodes_tot else "WARNING"},
                            }}
                        ],
                    },
                    {
                        "horizontalSizeStyle": "FILL_AVAILABLE_SPACE",
                        "widgets": [
                            {"decoratedText": {
                                "topLabel": "TOTAL PODS",
                                "text": f"<b>{pods_total}</b>",
                                "startIcon": {"knownIcon": "DESCRIPTION"},
                            }}
                        ],
                    },
                    {
                        "horizontalSizeStyle": "FILL_AVAILABLE_SPACE",
                        "widgets": [
                            {"decoratedText": {
                                "topLabel": "UNHEALTHY",
                                "text": f"<b>{len(unhealthy)}</b>  ({len(critical)} critical)",
                                "startIcon": {"knownIcon": "PENDING" if unhealthy else "CONFIRMATION_NUMBER_ICON"},
                            }}
                        ],
                    },
                ]
            }
        }
    ]

    # ── Pod phases ────────────────────────────────────────────────────────
    phase_widgets: list[dict] = []
    if phases:
        phase_rows = []
        for phase, count in sorted(phases.items()):
            icon = {"Running": "🟢", "Pending": "🟡", "Failed": "🔴",
                    "Succeeded": "✅", "Unknown": "⚪"}.get(phase, "▪")
            phase_rows.append(f"{icon} {phase}: <b>{count}</b>")
        phase_widgets = [
            {"divider": {}},
            {"textParagraph": {"text": "  ·  ".join(phase_rows)}},
        ]

    # ── Unhealthy pod list ────────────────────────────────────────────────
    alert_widgets: list[dict] = []
    if unhealthy:
        alert_widgets.append({"divider": {}})
        alert_widgets.append({
            "decoratedText": {
                "text": "<b>Needs attention</b>",
                "startIcon": {"knownIcon": "WARNING"},
            }
        })
        for f in unhealthy[:8]:
            emoji = _severity_emoji(f["severity"])
            sev   = f["severity"].upper()
            alert_widgets.append({
                "decoratedText": {
                    "topLabel": f"{emoji} {sev}  ·  restarts: {f['restart_count']}",
                    "text": f"<b>{f['namespace']}/{f['pod']}</b>",
                    "bottomLabel": f"{f['reason']}  ·  container: {f['container'] or '—'}",
                }
            })
        if len(unhealthy) > 8:
            alert_widgets.append({
                "textParagraph": {"text": f"<i>…and {len(unhealthy) - 8} more unhealthy containers.</i>"}
            })
    else:
        alert_widgets = [
            {"divider": {}},
            {"textParagraph": {"text": "✅  <b>No crash-looping, image-pull or OOM-killed containers.</b>"}},
        ]

    card = {
        "cardsV2": [
            {
                "cardId": f"digest-{int(generated_at)}",
                "card": {
                    "header": {
                        "title": f"{header_icon}  KubePilot · Cluster Digest",
                        "subtitle": subtitle,
                        "imageUrl": "https://fonts.gstatic.com/s/i/googlematerialicons/cloud/v6/white-24dp/1x/gm_cloud_white_24dp.png",
                        "imageType": "CIRCLE",
                    },
                    "sections": [
                        {
                            "header": f"<font color='{header_color}'>{when}</font>",
                            "collapsible": False,
                            "widgets": stats_widgets + phase_widgets,
                        },
                        *(
                            [{
                                "header": "Pod Alerts",
                                "collapsible": len(unhealthy) > 3,
                                "uncollapsibleWidgetsCount": 3,
                                "widgets": alert_widgets,
                            }]
                            if unhealthy else
                            [{
                                "collapsible": False,
                                "widgets": alert_widgets,
                            }]
                        ),
                    ],
                },
            }
        ]
    }
    return card


# Keep a plain-text fallback used when card posting fails.
def render(summary: dict[str, Any], generated_at: float) -> str:
    """Plain-text Markdown — kept as fallback / legacy."""
    return render_webapp(summary, generated_at)


async def collect() -> dict[str, Any]:
    rc, out, err = await watcher._run_kubectl(
        ["get", "pods", "-A", "-o", "json"], timeout=config.WATCHER_TIMEOUT
    )
    if rc != 0:
        raise RuntimeError((err or "kubectl get pods failed").strip())
    try:
        pods = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"kubectl returned invalid pod JSON: {exc}") from exc

    nodes: dict[str, Any] = {"items": []}
    nrc, nout, nerr = await watcher._run_kubectl(
        ["get", "nodes", "-o", "json"], timeout=config.WATCHER_TIMEOUT
    )
    if nrc == 0:
        try:
            nodes = json.loads(nout)
        except json.JSONDecodeError:
            logger.warning("Digest: unreadable node JSON: %s", nerr[:120])
    else:
        logger.info("Digest: could not read nodes: %s", nerr.strip()[:120])

    return _summarise(pods, nodes)


async def _post_google_chat(summary: dict[str, Any], generated_at: float) -> bool:
    """Post a Cards V2 digest card to Google Chat. Falls back to plain text."""
    url = config.GOOGLE_CHAT_WEBHOOK_URL
    if not url:
        return False
    card_payload = render_google_chat(summary, generated_at)
    try:
        async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
            response = await client.post(url, json=card_payload)
        if response.status_code >= 400:
            logger.warning(
                "Digest card webhook failed (HTTP %s), retrying with plain text: %s",
                response.status_code, response.text[:200],
            )
            # Fallback to plain text
            plain = render_webapp(summary, generated_at)
            async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
                response = await client.post(url, json={"text": plain})
            if response.status_code >= 400:
                logger.warning("Digest plain-text fallback also failed: HTTP %s", response.status_code)
                return False
        return True
    except Exception as exc:
        logger.warning("Digest webhook error: %s", exc)
        return False


async def run_digest() -> dict[str, Any]:
    """Build and deliver one digest. Never raises: returns an error summary."""
    global _last_digest_at, _last_summary
    started = time.time()
    _last_digest_at = started
    try:
        summary = await collect()
    except Exception as exc:
        logger.warning("Digest failed: %s", exc)
        result = {"ok": False, "error": str(exc), "generated_at": started}
        _last_summary = result
        return result

    webapp_md = render_webapp(summary, started)
    posted    = await _post_google_chat(summary, started)

    try:
        conv = db.get_or_create_digest_conversation()
        db.add_message(conv["id"], "assistant", webapp_md)
    except Exception:
        logger.exception("Could not store digest in chat history")

    result = {
        "ok": True,
        "generated_at": started,
        "duration_ms": int((time.time() - started) * 1000),
        "summary": summary,
        "markdown": webapp_md,
        "posted_to_google_chat": posted,
    }
    _last_summary = result
    logger.info(
        "Digest: %d pods, %d nodes ready, %d unhealthy (google chat: %s)",
        summary["pods_total"],
        summary["nodes_ready"],
        len(summary["findings"]),
        posted,
    )
    return result


async def loop() -> None:
    """Deliver a digest on startup and then on the configured schedule.

    If DIGEST_TIME is set (e.g. "09:00") the digest fires at that local time
    each day.  Otherwise it fires every DIGEST_INTERVAL_SECONDS (legacy).
    """
    await run_digest()
    while True:
        if config.DIGEST_TIME:
            # Feature #6 — time-of-day scheduler
            now_ts   = time.time()
            now_lt   = time.localtime(now_ts)
            try:
                h, m = (int(x) for x in config.DIGEST_TIME.split(":", 1))
            except ValueError:
                logger.warning("Invalid DIGEST_TIME %r — falling back to interval", config.DIGEST_TIME)
                await asyncio.sleep(config.DIGEST_INTERVAL_SECONDS)
                try:
                    await run_digest()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Digest loop iteration failed")
                continue

            # Seconds until the next occurrence of h:m
            target = time.mktime((
                now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday,
                h, m, 0, now_lt.tm_wday, now_lt.tm_yday, now_lt.tm_isdst,
            ))
            if target <= now_ts:
                target += 86400  # already passed today → tomorrow
            wait = target - now_ts
            logger.info("Digest scheduled for %s (in %.0fs)", config.DIGEST_TIME, wait)
            await asyncio.sleep(wait)
        else:
            await asyncio.sleep(config.DIGEST_INTERVAL_SECONDS)

        try:
            await run_digest()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Digest loop iteration failed")


def get_status() -> dict[str, Any]:
    return {
        "enabled": config.DIGEST_ENABLED,
        "interval_seconds": config.DIGEST_INTERVAL_SECONDS,
        "google_chat": bool(config.GOOGLE_CHAT_WEBHOOK_URL),
        "last_digest_at": _last_digest_at,
        "last_result": _last_summary or None,
    }
