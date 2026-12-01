"""Lightweight background watcher for unhealthy pods.

Runs a periodic ``kubectl get pods -A -o json`` check and records newly
detected crash-looping / image-pull / OOM-killed containers. Each finding is
deduplicated by a hash of ``namespace + podName + restartCount`` so an ongoing
crash is reported once instead of on every check.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

import httpx
from typing import Any

from . import config, db

logger = logging.getLogger("kubepilot.watcher")

_seen: set[str] = set()
_last_check_at: float | None = None
_last_result: dict[str, Any] = {}
_lock = asyncio.Lock()


def _hash(namespace: str, pod: str, restart_count: int) -> str:
    raw = f"{namespace}|{pod}|{restart_count}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_pods(data: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    items = data.get("items") if isinstance(data, dict) else []
    if not isinstance(items, list):
        return findings
    reasons = {r.strip() for r in (config.WATCHER_REASONS or set()) if r.strip()}
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        namespace = meta.get("namespace") or ""
        name = meta.get("name") or ""
        status = item.get("status") or {}
        phase = status.get("phase")
        if phase == "Succeeded":
            continue
        statuses = list(status.get("containerStatuses") or []) + list(
            status.get("initContainerStatuses") or []
        )
        for cs in statuses:
            if not isinstance(cs, dict):
                continue
            state = cs.get("state") or {}
            waiting = state.get("waiting") or {}
            terminated = state.get("terminated") or {}
            reason = waiting.get("reason") or terminated.get("reason")
            if not reason or reason == "Completed":
                continue
            # Honour the configured reason set, but also accept any terminated
            # container that exited non-zero (real crash) even if not listed.
            terminated_bad = bool(terminated) and terminated.get("exitCode", 0) not in (0, None)
            if reason not in reasons and not terminated_bad:
                continue
            restart_count = int(cs.get("restartCount") or 0)
            last_state = cs.get("lastState") or {}
            last_term = last_state.get("terminated") or {}
            findings.append(
                {
                    "namespace": namespace,
                    "pod": name,
                    "container": cs.get("name") or "",
                    "reason": reason,
                    "restart_count": restart_count,
                    "phase": phase,
                    "message": waiting.get("message") or terminated.get("message") or "",
                    "exit_code": terminated.get("exitCode"),
                    "last_terminated_reason": last_term.get("reason"),
                    "last_terminated_exit_code": last_term.get("exitCode"),
                    "last_terminated_message": last_term.get("message") or "",
                    "image": cs.get("image") or "",
                }
            )
    return findings


async def _kubectl_pods() -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        "kubectl",
        "get",
        "pods",
        "-A",
        "-o",
        "json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=config.WATCHER_TIMEOUT
        )
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise RuntimeError(f"kubectl timed out after {config.WATCHER_TIMEOUT:.0f}s") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            (stderr.decode("utf-8", "replace") or "kubectl failed").strip()
        )
    try:
        return json.loads(stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"kubectl returned invalid JSON: {exc}") from exc


async def _run_kubectl(args: list[str], timeout: float | None = None) -> tuple[int, str, str]:
    """Run a kubectl command and return (rc, stdout, stderr)."""
    timeout = timeout or config.WATCHER_TIMEOUT
    proc = await asyncio.create_subprocess_exec(
        "kubectl", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return -1, "", f"kubectl timed out after {timeout:.0f}s"
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def _gather_rca(finding: dict[str, Any]) -> str:
    """Collect a lightweight root-cause analysis for a newly detected pod."""
    ns = finding["namespace"]
    pod = finding["pod"]
    container = finding["container"]
    lines: list[str] = []
    lines.append(f"Pod: {ns}/{pod}")
    lines.append(f"Container: {container or '(unknown)'}")
    lines.append(f"Reason: {finding['reason']}")
    if finding.get("exit_code") is not None:
        lines.append(f"Exit code: {finding['exit_code']}")
    if finding.get("phase"):
        lines.append(f"Phase: {finding['phase']}")
    if finding.get("restart_count") is not None:
        lines.append(f"Restarts: {finding['restart_count']}")
    if finding.get("message"):
        lines.append(f"State message: {finding['message']}")
    if finding.get("last_terminated_reason"):
        lines.append(
            f"Last terminated: {finding['last_terminated_reason']} "
            f"(exit {finding.get('last_terminated_exit_code')}) "
            f"{finding.get('last_terminated_message') or ''}".strip()
        )

    # Events (warnings first)
    rc, out, err = await _run_kubectl(
        ["get", "events", "-n", ns, "--field-selector", f"involvedObject.name={pod}", "-o", "json"],
        timeout=10,
    )
    events: list[str] = []
    if rc == 0:
        try:
            data = json.loads(out)
            for item in data.get("items", []) or []:
                etype = (item.get("type") or "").strip()
                reason = (item.get("reason") or "").strip()
                msg = (item.get("message") or "").strip()
                count = item.get("count")
                if not msg and not reason:
                    continue
                prefix = f"[{etype}]" if etype else ""
                cnt = f" (x{count})" if count and count > 1 else ""
                events.append(f"{prefix} {reason}: {msg}{cnt}".strip())
        except (json.JSONDecodeError, AttributeError):
            pass
    # keep last few, warnings prioritised
    warn_events = [e for e in events if e.startswith("[Warning]")]
    other_events = [e for e in events if not e.startswith("[Warning]")]
    selected_events = (warn_events + other_events)[-8:]
    if selected_events:
        lines.append("")
        lines.append("Recent events:")
        lines.extend(f"  - {e}" for e in selected_events)

    # Previous + current logs
    log_chunks: list[str] = []
    for flag_set in (["--previous"], []):
        args = ["logs", "-n", ns, pod]
        if container:
            args += ["-c", container]
        args += ["--tail=40"] + flag_set
        rc, out, err = await _run_kubectl(args, timeout=10)
        label = "previous container logs" if flag_set else "current container logs"
        text = (out or err or "").strip()
        if text:
            log_chunks.append(f"--- {label} ---\n" + "\n".join(text.splitlines()[-40:]))
    if log_chunks:
        lines.append("")
        lines.append("Logs:")
        lines.append("\n".join(log_chunks))

    rca = "\n".join(lines).strip()
    # bound size for storage / chat
    if len(rca) > 3500:
        rca = rca[:3500] + "\n…(truncated)"
    return rca


async def _send_google_chat(finding: dict[str, Any], rca: str) -> bool:
    """Post an RCA card to the configured Google Chat webhook. Returns success."""
    url = config.GOOGLE_CHAT_WEBHOOK_URL
    if not url:
        return False
    ns = finding["namespace"]
    pod = finding["pod"]
    container = finding["container"] or "-"
    reason = finding["reason"]
    text = (
        "🚨 *KubePilot pod alert*\n"
        f"*{ns}/{pod}* (container `{container}`) — {reason}\n"
        f"Restarts: {finding.get('restart_count', 0)} | Phase: {finding.get('phase') or '-'}\n\n"
        "```\n" + rca + "\n```"
    )
    payload = {"text": text}
    try:
        async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code >= 400:
            logger.warning(
                "Google Chat webhook failed: HTTP %s %s", resp.status_code, resp.text[:200]
            )
            return False
        return True
    except Exception as exc:
        logger.warning("Google Chat webhook error: %s", exc)
        return False


async def run_check() -> dict[str, Any]:
    """Run one check. Returns a small summary dict."""
    global _last_check_at, _last_result
    started = time.time()
    async with _lock:
        _last_check_at = started
        try:
            data = await _kubectl_pods()
        except Exception as exc:
            result = {
                "ok": False,
                "error": str(exc),
                "checked_at": started,
                "duration_ms": int((time.time() - started) * 1000),
                "findings": 0,
                "new": 0,
                "alerts": [],
            }
            _last_result = result
            logger.warning("Watcher check failed: %s", exc)
            return result

        findings = _parse_pods(data)
        item_count = len(data.get("items", [])) if isinstance(data, dict) else 0
        new_alerts: list[dict[str, Any]] = []
        now = time.time()
        for finding in findings:
            digest = _hash(
                finding["namespace"], finding["pod"], finding["restart_count"]
            )
            finding["hash"] = digest
            if digest in _seen:
                db.touch_watcher_event(digest, now)
                continue
            _seen.add(digest)
            rca = await _gather_rca(finding)
            finding["rca"] = rca
            inserted = db.record_watcher_event(
                digest=digest,
                namespace=finding["namespace"],
                pod=finding["pod"],
                container=finding["container"],
                reason=finding["reason"],
                restart_count=finding["restart_count"],
                phase=finding["phase"],
                now=now,
                rca=rca,
            )
            if inserted:
                new_alerts.append(finding)
                logger.warning(
                    "Watcher: new unhealthy pod %s/%s (%s): %s (restarts=%d)",
                    finding["namespace"],
                    finding["pod"],
                    finding["container"],
                    finding["reason"],
                    finding["restart_count"],
                )
                # Notify Google Chat (best-effort, never blocks the check loop)
                try:
                    await _send_google_chat(finding, rca)
                except Exception:
                    logger.exception("Google Chat notification failed")

                # Surface the alert in the webapp chat (best-effort)
                try:
                    conv = db.get_or_create_watcher_conversation()
                    content = (
                        "🚨 **New unhealthy pod detected**\n\n"
                        f"**{finding['namespace']}/{finding['pod']}** — container "
                        f"`{finding['container']}` — **{finding['reason']}** "
                        f"(restarts={finding['restart_count']}, phase={finding['phase']})\n\n"
                        "```\n" + rca + "\n```"
                    )
                    db.add_message(conv["id"], "assistant", content)
                except Exception:
                    logger.exception("Failed to record watcher alert in chat")

        result = {
            "ok": True,
            "checked_at": started,
            "duration_ms": int((time.time() - started) * 1000),
            "pods_checked": item_count,
            "findings": len(findings),
            "new": len(new_alerts),
            "alerts": new_alerts,
        }
        _last_result = result
        return result


async def loop() -> None:
    """Background loop: run immediately, then every WATCHER_INTERVAL_SECONDS."""
    await run_check()
    while True:
        await asyncio.sleep(config.WATCHER_INTERVAL_SECONDS)
        try:
            await run_check()
        except asyncio.CancelledError:
            raise
        except Exception:  # never kill the watcher loop
            logger.exception("Watcher loop iteration failed")


def start() -> None:
    """Load persisted hashes so restarts do not re-alert on old crashes."""
    global _seen
    try:
        _seen.update(db.load_watcher_hashes())
    except Exception as exc:
        logger.warning("Could not load watcher history: %s", exc)


def get_status() -> dict[str, Any]:
    return {
        "enabled": config.WATCHER_ENABLED,
        "interval_seconds": config.WATCHER_INTERVAL_SECONDS,
        "reasons": sorted(config.WATCHER_REASONS),
        "seen_count": len(_seen) or db.count_watcher_events(),
        "last_check_at": _last_check_at,
        "last_result": _last_result or None,
    }
