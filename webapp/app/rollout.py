"""Feature #11 — Deployment rollout tracking.

When ``restart_deployment`` is called via the chat agent, this module queues a
follow-up check that fires ``ROLLOUT_CHECK_DELAY`` seconds later (default 120s).
It polls ``kubectl rollout status`` until the rollout succeeds, fails, or the
``ROLLOUT_CHECK_TIMEOUT`` deadline expires.  The result is posted back to the
originating conversation and to Google Chat.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from . import config, db, watcher

logger = logging.getLogger("kubepilot.rollout")

# Map conv_id → list of (namespace, deployment, cluster) queued in this process.
# The DB is the durable store; this is just for the background task to know
# which conversations to post results to.
_pending: dict[int, str] = {}   # rollout_check.id → conversation_id


def schedule(
    namespace: str,
    deployment: str,
    conversation_id: str,
    cluster: str = "",
) -> None:
    """Called by the agent hook after restart_deployment succeeds."""
    if not config.ROLLOUT_TRACKING_ENABLED:
        return
    now = time.time()
    check_after = now + config.ROLLOUT_CHECK_DELAY
    give_up_at  = now + config.ROLLOUT_CHECK_TIMEOUT
    check_id = db.queue_rollout_check(
        namespace=namespace,
        deployment=deployment,
        check_after=check_after,
        give_up_at=give_up_at,
        cluster=cluster,
    )
    _pending[check_id] = conversation_id
    logger.info(
        "Rollout check queued id=%d %s/%s (context=%s) in %ds",
        check_id, namespace, deployment, cluster or "default", config.ROLLOUT_CHECK_DELAY,
    )


async def _kubectl_rollout_status(
    namespace: str, deployment: str, context: str = ""
) -> tuple[bool, str]:
    """
    Returns (success, message).
    success=True  → rollout complete
    success=False → still in progress or error
    """
    rc, out, err = await watcher._run_kubectl(
        ["rollout", "status", "deployment", deployment, "-n", namespace, "--timeout=10s"],
        timeout=15,
        context=context,
    )
    output = (out or err or "").strip()
    if rc == 0 and ("successfully rolled out" in output.lower() or "rolled out" in output.lower()):
        return True, output
    return False, output


async def _kubectl_deployment_info(
    namespace: str, deployment: str, context: str = ""
) -> str:
    """Return a brief deployment status summary."""
    rc, out, _ = await watcher._run_kubectl(
        ["get", "deployment", deployment, "-n", namespace,
         "-o", "jsonpath={.status.readyReplicas}/{.status.replicas} ready, "
               "updatedReplicas={.status.updatedReplicas}"],
        timeout=10,
        context=context,
    )
    return out.strip() if rc == 0 else ""


async def _post_google_chat(text: str) -> None:
    url = config.GOOGLE_CHAT_WEBHOOK_URL
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
            await client.post(url, json={"text": text})
    except Exception as exc:
        logger.warning("Rollout Google Chat notification failed: %s", exc)


async def _process_check(check: dict[str, Any]) -> None:
    check_id   = check["id"]
    namespace  = check["namespace"]
    deployment = check["deployment"]
    cluster    = check.get("cluster") or ""
    conv_id    = _pending.get(check_id)
    now        = time.time()

    if now > check["give_up_at"]:
        db.complete_rollout_check(check_id, "timed_out", "Tracking window expired.")
        _pending.pop(check_id, None)
        return

    success, output = await _kubectl_rollout_status(namespace, deployment, cluster)
    info = await _kubectl_deployment_info(namespace, deployment, cluster)
    cluster_tag = f" [{cluster}]" if cluster else ""

    if success:
        status = "success"
        emoji  = "✅"
        headline = f"Rollout complete{cluster_tag}"
        detail = f"Deployment `{namespace}/{deployment}` rolled out successfully."
        if info:
            detail += f"\n{info}"
    else:
        # Not done yet — re-queue if we still have time
        retry_after = now + 60   # re-check in 60s
        if retry_after < check["give_up_at"]:
            db.complete_rollout_check(check_id, "pending", output)
            # Reset status back to pending with updated check_after
            with db._connect() as conn:
                conn.execute(
                    "UPDATE rollout_checks SET status='pending', check_after=? WHERE id=?",
                    (retry_after, check_id),
                )
            return
        # Deadline reached — mark timed out
        status = "timed_out"
        emoji  = "⚠️"
        headline = f"Rollout still in progress{cluster_tag}"
        detail = (
            f"Deployment `{namespace}/{deployment}` has not completed after "
            f"{config.ROLLOUT_CHECK_TIMEOUT}s.\n"
            f"Last status: {output or '(no output)'}"
        )
        if info:
            detail += f"\n{info}"

    db.complete_rollout_check(check_id, status, detail)
    _pending.pop(check_id, None)

    when = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    webapp_msg = (
        f"## {emoji} Deployment Rollout · {status.replace('_', ' ').title()}\n\n"
        f"**`{namespace}/{deployment}`**{cluster_tag}\n\n"
        f"| Field | Value |\n|-------|-------|\n"
        f"| Namespace | `{namespace}` |\n"
        f"| Deployment | `{deployment}` |\n"
        f"| Status | **{status.replace('_',' ')}** |\n"
        f"| Checked at | {when} |\n\n"
        f"{detail}"
    )

    # Post to the originating conversation
    if conv_id:
        try:
            db.add_message(conv_id, "assistant", webapp_msg)
        except Exception:
            logger.exception("Could not post rollout result to conversation %s", conv_id)

    # Also post to Google Chat
    gc_text = f"{emoji} *Rollout {status.replace('_',' ')}* — `{namespace}/{deployment}`{cluster_tag}\n{detail}"
    await _post_google_chat(gc_text)
    logger.info("Rollout check id=%d %s/%s → %s", check_id, namespace, deployment, status)


async def loop() -> None:
    """Background loop: check every 30s for due rollout checks."""
    while True:
        await asyncio.sleep(30)
        try:
            now = time.time()
            db.expire_rollout_checks(now)
            due = db.get_due_rollout_checks(now)
            for check in due:
                try:
                    await _process_check(check)
                except Exception:
                    logger.exception("Rollout check id=%d failed", check.get("id", -1))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Rollout loop iteration failed")
