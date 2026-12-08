"""Lightweight background watcher for unhealthy pods, nodes, and PVCs.

Runs a periodic check and records newly detected issues. Each finding is
deduplicated by a hash so an ongoing problem is reported once instead of
on every check cycle.

Multi-cluster support: set KUBECONFIG_CONTEXTS to a comma-separated list of
kubectl context names. Each context is checked independently.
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


CRITICAL_REASONS = {
    "CrashLoopBackOff",
    "OOMKilled",
    "RunContainerError",
    "CreateContainerError",
    "Error",
}
WARNING_REASONS = {
    "ImagePullBackOff",
    "ErrImagePull",
    "CreateContainerConfigError",
    "ContainerCreating",
}
SEVERITY_EMOJI = {"critical": "🔴", "warning": "🟠", "info": "🔵"}


def severity_for(reason: str, restart_count: int) -> str:
    """Classify a finding so alerts can be triaged and coloured."""
    if reason in CRITICAL_REASONS:
        return "critical"
    if restart_count >= config.ALERT_CRITICAL_RESTARTS:
        return "critical"
    if reason in WARNING_REASONS:
        return "warning"
    return "info"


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


async def _kubectl_pods(context: str = "") -> dict[str, Any]:
    args = ["kubectl"]
    if context:
        args += ["--context", context]
    args += ["get", "pods", "-A", "-o", "json"]
    proc = await asyncio.create_subprocess_exec(
        *args,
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


async def _run_kubectl(args: list[str], timeout: float | None = None, context: str = "") -> tuple[int, str, str]:
    """Run a kubectl command and return (rc, stdout, stderr)."""
    timeout = timeout or config.WATCHER_TIMEOUT
    full_args = ["kubectl"]
    if context:
        full_args += ["--context", context]
    full_args += args
    proc = await asyncio.create_subprocess_exec(
        *full_args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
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


async def _gather_rca(finding: dict[str, Any], context: str = "") -> str:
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
        context=context,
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
        rc, out, err = await _run_kubectl(args, timeout=10, context=context)
        label = "previous container logs" if flag_set else "current container logs"
        text = (out or err or "").strip()
        if text:
            log_chunks.append(f"--- {label} ---\n" + "\n".join(text.splitlines()[-40:]))
    if log_chunks:
        lines.append("")
        lines.append("Logs:")
        lines.append("\n".join(log_chunks))

    rca = "\n".join(lines).strip()
    if len(rca) > 3500:
        rca = rca[:3500] + "\n…(truncated)"
    return rca


# ---------------------------------------------------------------------------
# Feature #3 — Node health checks
# ---------------------------------------------------------------------------

NODE_PROBLEM_CONDITIONS = {"MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable"}


def _check_nodes_data(data: dict[str, Any], cluster: str = "") -> list[dict[str, Any]]:
    """Parse kubectl get nodes -o json and return unhealthy node findings."""
    findings: list[dict[str, Any]] = []
    for item in (data.get("items") or []):
        if not isinstance(item, dict):
            continue
        name = (item.get("metadata") or {}).get("name") or ""
        conditions = ((item.get("status") or {}).get("conditions") or [])
        problems: list[str] = []
        for cond in conditions:
            ctype  = (cond.get("type") or "").strip()
            status = (cond.get("status") or "").strip()
            msg    = (cond.get("message") or "").strip()
            if ctype == "Ready" and status != "True":
                problems.append(f"NotReady: {msg or 'node is not ready'}")
            elif ctype in NODE_PROBLEM_CONDITIONS and status == "True":
                problems.append(f"{ctype}: {msg or ctype}")
        if not problems:
            continue
        reason = problems[0].split(":")[0]
        findings.append({
            "namespace": "",
            "pod": name,          # reuse pod field for node name
            "container": "",
            "reason": reason,
            "restart_count": 0,
            "phase": "node",
            "message": "; ".join(problems),
            "exit_code": None,
            "last_terminated_reason": None,
            "last_terminated_exit_code": None,
            "last_terminated_message": "",
            "image": "",
            "resource_type": "node",
            "cluster": cluster,
        })
    return findings


async def _check_nodes(context: str = "") -> list[dict[str, Any]]:
    if not config.NODE_WATCHER_ENABLED:
        return []
    rc, out, err = await _run_kubectl(["get", "nodes", "-o", "json"], timeout=config.WATCHER_TIMEOUT, context=context)
    if rc != 0:
        logger.warning("Node check failed (%s): %s", context or "default", err.strip()[:120])
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    cluster = context or ""
    return _check_nodes_data(data, cluster)


# ---------------------------------------------------------------------------
# Feature #4 — PVC health checks
# ---------------------------------------------------------------------------

def _check_pvcs_data(data: dict[str, Any], cluster: str = "") -> list[dict[str, Any]]:
    """Parse kubectl get pvc -A -o json and return unhealthy PVC findings."""
    findings: list[dict[str, Any]] = []
    alert_phases = config.PVC_ALERT_PHASES
    for item in (data.get("items") or []):
        if not isinstance(item, dict):
            continue
        meta   = item.get("metadata") or {}
        ns     = meta.get("namespace") or ""
        name   = meta.get("name") or ""
        phase  = ((item.get("status") or {}).get("phase") or "Unknown").strip()
        if phase not in alert_phases:
            continue
        storage = ((item.get("spec") or {}).get("resources") or {}).get("requests", {}).get("storage", "?")
        sc      = (item.get("spec") or {}).get("storageClassName") or "—"
        findings.append({
            "namespace": ns,
            "pod": name,          # reuse pod field for PVC name
            "container": "",
            "reason": f"PVC{phase}",
            "restart_count": 0,
            "phase": phase,
            "message": f"PVC {ns}/{name} is {phase} (storage={storage}, storageClass={sc})",
            "exit_code": None,
            "last_terminated_reason": None,
            "last_terminated_exit_code": None,
            "last_terminated_message": "",
            "image": "",
            "resource_type": "pvc",
            "cluster": cluster,
        })
    return findings


async def _check_pvcs(context: str = "") -> list[dict[str, Any]]:
    if not config.PVC_WATCHER_ENABLED:
        return []
    rc, out, err = await _run_kubectl(["get", "pvc", "-A", "-o", "json"], timeout=config.WATCHER_TIMEOUT, context=context)
    if rc != 0:
        logger.warning("PVC check failed (%s): %s", context or "default", err.strip()[:120])
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    cluster = context or ""
    return _check_pvcs_data(data, cluster)


def _build_google_chat_alert(finding: dict[str, Any], rca: str) -> dict[str, Any]:
    """Build a Google Chat Cards V2 payload for a pod alert."""
    ns        = finding["namespace"]
    pod       = finding["pod"]
    container = finding["container"] or "—"
    reason    = finding["reason"]
    severity  = finding.get("severity") or severity_for(reason, finding.get("restart_count", 0))
    emoji     = SEVERITY_EMOJI.get(severity, "🔵")
    restarts  = finding.get("restart_count", 0)
    phase     = finding.get("phase") or "—"
    image     = finding.get("image") or "—"
    exit_code = finding.get("exit_code") if finding.get("exit_code") is not None \
                else finding.get("last_terminated_exit_code")
    when      = time.strftime("%Y-%m-%d %H:%M", time.localtime())

    # Header colour per severity
    header_color = {"critical": "#fb7185", "warning": "#fbbf24"}.get(severity, "#38d3d0")

    # Key metrics row
    metric_cols = [
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
            {"decoratedText": {"topLabel": "SEVERITY", "text": f"<b>{severity.upper()}</b>",
                               "startIcon": {"knownIcon": "WARNING" if severity != "info" else "INFO"}}}
        ]},
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
            {"decoratedText": {"topLabel": "RESTARTS", "text": f"<b>{restarts}</b>",
                               "startIcon": {"knownIcon": "REFRESH"}}}
        ]},
        {"horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
            {"decoratedText": {"topLabel": "PHASE", "text": f"<b>{phase}</b>",
                               "startIcon": {"knownIcon": "PENDING"}}}
        ]},
    ]
    if exit_code is not None:
        metric_cols.append({
            "horizontalSizeStyle": "FILL_AVAILABLE_SPACE", "widgets": [
                {"decoratedText": {"topLabel": "EXIT CODE", "text": f"<b>{exit_code}</b>",
                                   "startIcon": {"knownIcon": "DESCRIPTION"}}}
            ]
        })

    # RCA section — truncate for card display
    rca_lines = rca.splitlines()
    # Strip the first two lines (Pod: / Container:) since they're in the header
    display_lines = [l for l in rca_lines if not l.startswith("Pod:") and not l.startswith("Container:")]
    rca_text = "\n".join(display_lines[:40]).strip()
    if len(rca_text) > 2800:
        rca_text = rca_text[:2800] + "\n…(truncated)"
    # Escape for Google Chat text paragraph
    rca_safe = rca_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    card = {
        "cardsV2": [
            {
                "cardId": f"alert-{ns}-{pod}-{int(time.time())}",
                "card": {
                    "header": {
                        "title": f"{emoji}  Pod Alert · {severity.upper()}",
                        "subtitle": f"{ns} / {pod}",
                        "imageUrl": "https://fonts.gstatic.com/s/i/googlematerialicons/warning/v12/white-24dp/1x/gm_warning_white_24dp.png",
                        "imageType": "CIRCLE",
                    },
                    "sections": [
                        {
                            "header": f"<font color='{header_color}'>{reason}  ·  {when}</font>",
                            "collapsible": False,
                            "widgets": [
                                {"columns": {"columnItems": metric_cols}},
                                {"divider": {}},
                                {"decoratedText": {
                                    "topLabel": "CONTAINER",
                                    "text": f"<b>{container}</b>",
                                    "bottomLabel": f"image: {image}",
                                    "startIcon": {"knownIcon": "DESCRIPTION"},
                                }},
                            ],
                        },
                        {
                            "header": "Root Cause Analysis",
                            "collapsible": True,
                            "uncollapsibleWidgetsCount": 1,
                            "widgets": [
                                {"textParagraph": {"text": f"<pre>{rca_safe}</pre>"}},
                            ],
                        },
                    ],
                },
            }
        ]
    }
    return card


async def _send_google_chat(finding: dict[str, Any], rca: str) -> bool:
    """Post a Cards V2 alert to Google Chat. Falls back to plain text."""
    url = config.GOOGLE_CHAT_WEBHOOK_URL
    if not url:
        return False
    card_payload = _build_google_chat_alert(finding, rca)
    try:
        async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
            resp = await client.post(url, json=card_payload)
        if resp.status_code >= 400:
            logger.warning(
                "Google Chat card failed (HTTP %s), retrying with plain text: %s",
                resp.status_code, resp.text[:200],
            )
            # Plain-text fallback
            ns        = finding["namespace"]
            pod       = finding["pod"]
            container = finding["container"] or "-"
            reason    = finding["reason"]
            severity  = finding.get("severity") or severity_for(reason, finding.get("restart_count", 0))
            emoji     = SEVERITY_EMOJI.get(severity, "🔵")
            text = (
                f"{emoji} *KubePilot pod alert · {severity.upper()}*\n"
                f"*{ns}/{pod}* (container `{container}`) — {reason}\n"
                f"Restarts: {finding.get('restart_count', 0)} | Phase: {finding.get('phase') or '-'}\n\n"
                f"```\n{rca[:1800]}\n```"
            )
            async with httpx.AsyncClient(timeout=config.GOOGLE_CHAT_TIMEOUT) as client:
                resp = await client.post(url, json={"text": text})
            if resp.status_code >= 400:
                logger.warning("Google Chat plain fallback failed: HTTP %s", resp.status_code)
                return False
        return True
    except Exception as exc:
        logger.warning("Google Chat webhook error: %s", exc)
        return False


async def _run_check_one(context: str = "") -> dict[str, Any]:
    """Run one full check cycle for a single kubectl context."""
    started = time.time()
    cluster_label = context or "default"
    try:
        data = await _kubectl_pods(context=context)
    except Exception as exc:
        logger.warning("Watcher pod check failed (%s): %s", cluster_label, exc)
        return {
            "ok": False, "cluster": cluster_label,
            "error": str(exc), "checked_at": started,
            "duration_ms": int((time.time() - started) * 1000),
            "findings": 0, "new": 0, "alerts": [],
        }

    pod_findings = _parse_pods(data)
    item_count   = len(data.get("items", [])) if isinstance(data, dict) else 0

    # Feature #3 — node health
    node_findings = await _check_nodes(context=context)

    # Feature #4 — PVC health
    pvc_findings = await _check_pvcs(context=context)

    all_findings = pod_findings + node_findings + pvc_findings
    new_alerts: list[dict[str, Any]] = []
    muted = 0
    now = time.time()
    db.purge_expired_mutes()

    for finding in all_findings:
        # Attach cluster and resource_type defaults
        finding.setdefault("resource_type", "pod")
        finding.setdefault("cluster", context or "")

        rtype = finding["resource_type"]
        # Hash includes resource_type and cluster so events across clusters/types don't collide
        h = _hash(
            f"{rtype}:{finding['cluster']}:{finding['namespace']}",
            finding["pod"],
            finding["restart_count"],
        )
        finding["hash"] = h
        finding["severity"] = severity_for(finding["reason"], finding["restart_count"])

        if h in _seen:
            db.touch_watcher_event(h, now)
            continue
        _seen.add(h)

        # Only pod alerts are mutable
        if rtype == "pod" and db.is_alert_muted(finding["namespace"], finding["pod"]):
            muted += 1
            logger.info("Watcher: %s/%s is muted, skipping alert", finding["namespace"], finding["pod"])
            continue

        # RCA: pods only (nodes/PVCs use the message field directly)
        if rtype == "pod":
            rca = await _gather_rca(finding, context=context)
        else:
            rca = finding.get("message") or f"{rtype} {finding['pod']} is {finding['reason']}"
        finding["rca"] = rca

        inserted = db.record_watcher_event(
            digest=h,
            namespace=finding["namespace"],
            pod=finding["pod"],
            container=finding["container"],
            reason=finding["reason"],
            restart_count=finding["restart_count"],
            phase=finding["phase"],
            now=now,
            rca=rca,
            severity=finding["severity"],
            resource_type=rtype,
            cluster=finding["cluster"],
        )
        if not inserted:
            continue

        new_alerts.append(finding)
        cluster_tag = f" [{finding['cluster']}]" if finding["cluster"] else ""
        logger.warning(
            "Watcher: new %s alert%s %s/%s: %s",
            rtype, cluster_tag, finding["namespace"], finding["pod"], finding["reason"],
        )

        # Google Chat (best-effort)
        try:
            await _send_google_chat(finding, rca)
        except Exception:
            logger.exception("Google Chat notification failed")

        # Webapp chat (best-effort)
        try:
            conv  = db.get_or_create_watcher_conversation()
            emoji = SEVERITY_EMOJI.get(finding["severity"], "🔵")
            sev   = finding["severity"].upper()
            ns    = finding["namespace"]
            pod   = finding["pod"]
            ctr   = finding["container"] or "—"
            reason_str = finding["reason"]
            restarts   = finding["restart_count"]
            phase_str  = finding["phase"] or "—"
            image_str  = finding.get("image") or "—"
            exit_c     = finding.get("exit_code") if finding.get("exit_code") is not None \
                         else finding.get("last_terminated_exit_code")
            when  = time.strftime("%Y-%m-%d %H:%M", time.localtime())
            exit_row = f"\n| Exit code | `{exit_c}` |" if exit_c is not None else ""
            cluster_row = f"\n| Cluster | `{finding['cluster']}` |" if finding["cluster"] else ""

            if rtype == "node":
                content = (
                    f"## {emoji} Node Alert · {sev}\n\n"
                    f"**Node `{pod}`** — {reason_str}\n\n"
                    f"| Field | Value |\n|-------|-------|\n"
                    f"| Node | `{pod}` |\n"
                    f"| Reason | **{reason_str}** |\n"
                    f"| Severity | {emoji} **{sev}** |{cluster_row}\n"
                    f"| Detected | {when} |\n\n"
                    f"### Details\n\n```\n{rca}\n```"
                )
            elif rtype == "pvc":
                content = (
                    f"## {emoji} PVC Alert · {sev}\n\n"
                    f"**PVC `{ns}/{pod}`** — {reason_str}\n\n"
                    f"| Field | Value |\n|-------|-------|\n"
                    f"| Namespace | `{ns}` |\n"
                    f"| PVC | `{pod}` |\n"
                    f"| Phase | **{phase_str}** |\n"
                    f"| Severity | {emoji} **{sev}** |{cluster_row}\n"
                    f"| Detected | {when} |\n\n"
                    f"### Details\n\n```\n{rca}\n```"
                )
            else:
                content = (
                    f"## {emoji} Pod Alert · {sev}\n\n"
                    f"**`{ns}/{pod}`** — {reason_str}\n\n"
                    f"| Field | Value |\n|-------|-------|\n"
                    f"| Namespace | `{ns}` |\n"
                    f"| Pod | `{pod}` |\n"
                    f"| Container | `{ctr}` |\n"
                    f"| Reason | **{reason_str}** |\n"
                    f"| Severity | {emoji} **{sev}** |\n"
                    f"| Restarts | **{restarts}** |\n"
                    f"| Phase | {phase_str} |\n"
                    f"| Image | `{image_str}` |{exit_row}{cluster_row}\n"
                    f"| Detected | {when} |\n\n"
                    f"### Root Cause Analysis\n\n```\n{rca}\n```"
                )
            db.add_message(conv["id"], "assistant", content)
        except Exception:
            logger.exception("Failed to record watcher alert in chat")

    return {
        "ok": True,
        "cluster": cluster_label,
        "checked_at": started,
        "duration_ms": int((time.time() - started) * 1000),
        "pods_checked": item_count,
        "findings": len(all_findings),
        "new": len(new_alerts),
        "muted": muted,
        "alerts": new_alerts,
    }


async def run_check() -> dict[str, Any]:
    """Run one check across all configured contexts. Returns a combined summary."""
    global _last_check_at, _last_result
    started = time.time()
    async with _lock:
        _last_check_at = started
        contexts = config.KUBECONFIG_CONTEXTS or [""]  # "" = default context
        if len(contexts) == 1:
            result = await _run_check_one(context=contexts[0])
        else:
            results = await asyncio.gather(
                *[_run_check_one(context=ctx) for ctx in contexts],
                return_exceptions=False,
            )
            # Merge results
            result = {
                "ok": all(r.get("ok") for r in results),
                "checked_at": started,
                "duration_ms": int((time.time() - started) * 1000),
                "pods_checked": sum(r.get("pods_checked", 0) for r in results),
                "findings": sum(r.get("findings", 0) for r in results),
                "new": sum(r.get("new", 0) for r in results),
                "muted": sum(r.get("muted", 0) for r in results),
                "alerts": [a for r in results for a in r.get("alerts", [])],
                "clusters": [r.get("cluster") for r in results],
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
        "node_watcher_enabled": config.NODE_WATCHER_ENABLED,
        "pvc_watcher_enabled": config.PVC_WATCHER_ENABLED,
        "clusters": config.KUBECONFIG_CONTEXTS or ["(default)"],
        "seen_count": len(_seen) or db.count_watcher_events(),
        "last_check_at": _last_check_at,
        "last_result": _last_result or None,
    }
