import hmac
import logging
import os
import re
import secrets
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.stream import stream as pod_stream
from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("devops-mcp")

# Read host/port early so FastMCP binds correctly in SSE mode.
_host = os.getenv("MCP_HOST", "0.0.0.0")
_port = int(os.getenv("MCP_PORT", "9998"))
mcp = FastMCP("self-healing-devops", host=_host, port=_port)

# Bearer token for SSE mode. `MCP_AUTH_TOKEN` wins; otherwise a shared token
# file is used so the webapp (and any other local client) picks up the same
# value with no manual copying. A fresh server generates the file on first run.
TOKEN_FILE = Path(
    os.getenv("MCP_TOKEN_FILE", str(Path(__file__).resolve().parent / ".mcp-auth-token"))
)


def _resolve_auth_token() -> str:
    """Return the SSE bearer token: environment first, then the shared file."""
    env_token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        if TOKEN_FILE.is_file():
            token = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if token:
                logger.info("Using shared bearer token from %s", TOKEN_FILE)
                return token
        token = secrets.token_hex(32)
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(token + "\n", encoding="utf-8")
        TOKEN_FILE.chmod(0o600)
        logger.warning(
            "MCP_AUTH_TOKEN is not set - generated a shared token in %s; "
            "local clients read the same file automatically",
            TOKEN_FILE,
        )
        return token
    except OSError as exc:
        logger.warning("Cannot read or create token file %s (%s)", TOKEN_FILE, exc)
        return ""


AUTH_TOKEN = _resolve_auth_token()

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "").rstrip("/")
PROMETHEUS_TIMEOUT = int(os.getenv("PROMETHEUS_TIMEOUT", "10"))
DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")

# Pod exec is powerful even when restricted, so it can be switched off entirely.
EXEC_ENABLED = os.getenv("MCP_ENABLE_POD_EXEC", "true").strip().lower() not in {
    "0", "false", "no", "off",
}
# Only read-only inspection binaries may run; there is no shell, so operators
# such as ; | > $ are inert arguments rather than chaining.
EXEC_ALLOWED_COMMANDS = {
    "cat", "head", "tail", "grep", "egrep", "fgrep", "ls", "stat", "file",
    "env", "printenv", "ps", "df", "du", "free", "uptime", "hostname",
    "uname", "id", "whoami", "date", "nslookup", "dig", "host", "getent",
    "ss", "netstat", "ping", "curl", "wget", "openssl", "ip", "route",
    "ifconfig", "lsblk", "lsof", "wc", "sort", "uniq", "tr",
}
# Flags that would turn a read-only client into a writer or file extractor.
EXEC_BLOCKED_CURL_FLAGS = {
    "-o", "--output", "-O", "--remote-name", "-d", "--data", "--data-raw",
    "--data-binary", "--data-urlencode", "-X", "--request", "-T",
    "--upload-file", "-F", "--form", "--post-data", "--post-file",
    "--output-document",
}
EXEC_MAX_OUTPUT_CHARS = int(os.getenv("MCP_EXEC_MAX_OUTPUT_CHARS", "4000"))


def validate_name(value: str, field: str) -> str:
    if not value or len(value) > 253 or not DNS_LABEL.fullmatch(value):
        raise ValueError(f"Invalid Kubernetes {field}: {value!r}")
    return value


def initialize_kubernetes() -> None:
    try:
        config.load_incluster_config()
        logger.info("Loaded in-cluster Kubernetes configuration")
    except config.ConfigException:
        config.load_kube_config()
        logger.info("Loaded local Kubernetes configuration")


initialize_kubernetes()
core_api = client.CoreV1Api()
apps_api = client.AppsV1Api()


@mcp.tool()
def list_unhealthy_pods(namespace: str) -> dict[str, Any]:
    """List pods in a namespace that are not Running or have containers that are not ready."""
    validate_name(namespace, "namespace")
    pods = core_api.list_namespaced_pod(namespace=namespace, limit=500)
    unhealthy = []
    for pod in pods.items:
        statuses = pod.status.container_statuses or []
        reasons = []
        restarts = 0
        for item in statuses:
            restarts += item.restart_count or 0
            if item.state and item.state.waiting and item.state.waiting.reason:
                reasons.append(f"{item.name}: {item.state.waiting.reason}")
        phase = pod.status.phase or "Unknown"
        # Succeeded is a terminal, healthy state for Job/CronJob pods.
        if phase == "Succeeded":
            continue
        ready = bool(statuses) and all(item.ready for item in statuses)
        if phase != "Running" or not ready:
            unhealthy.append({
                "pod": pod.metadata.name,
                "phase": phase,
                "ready": ready,
                "restart_count": restarts,
                "waiting_reasons": reasons,
                "node": pod.spec.node_name,
                "pod_ip": pod.status.pod_ip,
                "creation_timestamp": str(pod.metadata.creation_timestamp or ""),
            })
    return {"namespace": namespace, "unhealthy_count": len(unhealthy), "pods": unhealthy}


@mcp.tool()
def get_pod_diagnostics(namespace: str, pod_name: str, tail_lines: int = 100) -> dict[str, Any]:
    """Read pod status, container states, recent events and logs (up to 200 lines per container)."""
    validate_name(namespace, "namespace")
    validate_name(pod_name, "pod name")
    if not 1 <= tail_lines <= 200:
        raise ValueError("tail_lines must be between 1 and 200")

    pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
    containers = []
    # Init and ephemeral containers are frequent failure sources (missing config,
    # failed migrations), so report their states and logs too.
    specs = [
        (spec, "container", pod.status.container_statuses or [])
        for spec in pod.spec.containers
    ]
    specs += [
        (spec, "init_container", pod.status.init_container_statuses or [])
        for spec in (pod.spec.init_containers or [])
    ]
    specs += [
        (spec, "ephemeral_container", pod.status.ephemeral_container_statuses or [])
        for spec in (pod.spec.ephemeral_containers or [])
    ]
    for spec, container_type, statuses in specs:
        status = next((x for x in statuses if x.name == spec.name), None)
        current_state = None
        previous_state = None
        restart_count = 0
        ready = False
        if status:
            restart_count = status.restart_count or 0
            ready = status.ready
            if status.state:
                if status.state.waiting:
                    current_state = {
                        "waiting_reason": status.state.waiting.reason,
                        "message": status.state.waiting.message,
                    }
                elif status.state.terminated:
                    current_state = {
                        "terminated_reason": status.state.terminated.reason,
                        "exit_code": status.state.terminated.exit_code,
                        "started_at": str(status.state.terminated.started_at or ""),
                        "finished_at": str(status.state.terminated.finished_at or ""),
                    }
            if status.last_state and status.last_state.terminated:
                previous_state = {
                    "reason": status.last_state.terminated.reason,
                    "exit_code": status.last_state.terminated.exit_code,
                    "started_at": str(status.last_state.terminated.started_at or ""),
                    "finished_at": str(status.last_state.terminated.finished_at or ""),
                }
        try:
            logs = core_api.read_namespaced_pod_log(
                name=pod_name, namespace=namespace, container=spec.name,
                tail_lines=tail_lines, timestamps=True, _request_timeout=10,
            )
            # Strip the leading nanosecond-precision timestamp from each log line.
            # Each line starts with an RFC3339Nano timestamp followed by a space, e.g.:
            #   2026-10-12T07:18:34.590145062-04:00 <actual log>
            # We keep only the actual log content to reduce token usage.
            cleaned_lines = []
            for line in logs.splitlines():
                # Timestamps are 25-40 chars and always contain 'T' and either 'Z' or '+'/'-'
                # Split on first space; if the first token looks like a timestamp, drop it
                parts = line.split(" ", 1)
                if len(parts) == 2 and "T" in parts[0] and len(parts[0]) >= 20:
                    cleaned_lines.append(parts[1])
                else:
                    cleaned_lines.append(line)
            logs = "\n".join(cleaned_lines)
        except ApiException as exc:
            logs = f"Log retrieval failed: HTTP {exc.status}"
        containers.append({
            "name": spec.name, "type": container_type,
            "ready": ready, "restart_count": restart_count,
            "current_state": current_state, "previous_state": previous_state,
            "recent_logs": logs,
        })

    event_result = core_api.list_namespaced_event(
        namespace=namespace,
        field_selector=f"involvedObject.name={pod_name}",
        limit=20,
    )
    events = [{
        "type": event.type,
        "reason": event.reason,
        "message": event.message,
        "count": event.count,
        "last_timestamp": str(event.last_timestamp or event.event_time or ""),
    } for event in event_result.items]

    return {
        "namespace": namespace, "pod": pod_name, "phase": pod.status.phase,
        "node": pod.spec.node_name, "pod_ip": pod.status.pod_ip,
        "conditions": [{
            "type": c.type, "status": c.status, "reason": c.reason, "message": c.message,
        } for c in (pod.status.conditions or [])],
        "containers": containers, "events": events,
    }


@mcp.tool()
def get_deployment_status(namespace: str, deployment_name: str) -> dict[str, Any]:
    """Read deployment health and ReplicaSet revision history; does not change resources."""
    validate_name(namespace, "namespace")
    validate_name(deployment_name, "deployment name")
    deployment = apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    selector = deployment.spec.selector.match_labels or {}
    selector_string = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
    history = []
    if selector_string:
        replicasets = apps_api.list_namespaced_replica_set(
            namespace=namespace, label_selector=selector_string, limit=500
        )
        for rs in replicasets.items:
            owners = rs.metadata.owner_references or []
            if any(o.kind == "Deployment" and o.uid == deployment.metadata.uid for o in owners):
                annotations = rs.metadata.annotations or {}
                history.append({
                    "replica_set": rs.metadata.name,
                    "revision": annotations.get("deployment.kubernetes.io/revision"),
                    "image_names": [c.image for c in rs.spec.template.spec.containers],
                    "desired_replicas": rs.spec.replicas,
                    "ready_replicas": rs.status.ready_replicas or 0,
                    "creation_timestamp": str(rs.metadata.creation_timestamp or ""),
                })
    history.sort(key=lambda item: int(item["revision"] or 0), reverse=True)
    status = deployment.status
    return {
        "namespace": namespace, "deployment": deployment_name,
        "generation": deployment.metadata.generation,
        "observed_generation": status.observed_generation,
        "desired_replicas": deployment.spec.replicas,
        "ready_replicas": status.ready_replicas or 0,
        "updated_replicas": status.updated_replicas or 0,
        "available_replicas": status.available_replicas or 0,
        "conditions": [{
            "type": c.type, "status": c.status, "reason": c.reason, "message": c.message,
        } for c in (status.conditions or [])],
        "revision_history": history[:20],
    }


@mcp.tool()
def query_prometheus(promql: str) -> dict[str, Any]:
    """Run a read-only Prometheus instant query. Requires PROMETHEUS_URL."""
    if not PROMETHEUS_URL:
        return {"error": "PROMETHEUS_URL is not configured"}
    if not promql or len(promql) > 2000:
        raise ValueError("PromQL must contain 1 to 2000 characters")
    try:
        response = requests.get(
            f"{PROMETHEUS_URL}/api/v1/query",
            params={"query": promql},
            timeout=PROMETHEUS_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        return {"error": f"Prometheus request failed: {exc}"}
    except ValueError:
        return {"error": "Prometheus returned a non-JSON response"}
    if payload.get("status") != "success":
        return {"error": "Prometheus query was unsuccessful", "details": payload.get("error", "Unknown error")}
    results = payload.get("data", {}).get("result", [])
    return {
        "status": "success",
        "result_type": payload["data"].get("resultType"),
        "results": results[:100],
        "truncated": len(results) > 100,
    }


@mcp.tool()
def list_nodes(verbose: bool = False) -> dict[str, Any]:
    """List all cluster nodes with their status, roles, taints, and resource capacity."""
    nodes = core_api.list_node()
    result = []
    for node in nodes.items:
        labels = node.metadata.labels or {}
        roles = [
            key.split("/")[1]
            for key in labels
            if key.startswith("node-role.kubernetes.io/")
        ] or ["worker"]
        conditions = node.status.conditions or []
        ready_condition = next((c for c in conditions if c.type == "Ready"), None)
        ready = ready_condition.status == "True" if ready_condition else False
        unschedulable = bool(node.spec.unschedulable)
        taints = [
            {"key": t.key, "effect": t.effect, "value": t.value}
            for t in (node.spec.taints or [])
        ]
        capacity = node.status.capacity or {}
        allocatable = node.status.allocatable or {}
        entry: dict[str, Any] = {
            "name": node.metadata.name,
            "roles": roles,
            "ready": ready,
            "unschedulable": unschedulable,
            "taints": taints,
            "kubernetes_version": (node.status.node_info.kubelet_version if node.status.node_info else None),
            "os_image": (node.status.node_info.os_image if node.status.node_info else None),
        }
        if verbose:
            entry["capacity"] = {"cpu": capacity.get("cpu"), "memory": capacity.get("memory")}
            entry["allocatable"] = {"cpu": allocatable.get("cpu"), "memory": allocatable.get("memory")}
            entry["addresses"] = [
                {"type": a.type, "address": a.address}
                for a in (node.status.addresses or [])
            ]
            not_ready = [
                {"type": c.type, "reason": c.reason, "message": c.message}
                for c in conditions
                if c.status != "False" and c.type != "Ready"
            ]
            entry["problem_conditions"] = not_ready
        result.append(entry)
    return {"node_count": len(result), "nodes": result}


@mcp.tool()
def list_services(namespace: str) -> dict[str, Any]:
    """List all services in a namespace with their type, cluster IP, ports, and selector."""
    validate_name(namespace, "namespace")
    services = core_api.list_namespaced_service(namespace=namespace)
    result = []
    for svc in services.items:
        ports = [
            {
                "name": p.name,
                "protocol": p.protocol,
                "port": p.port,
                "target_port": str(p.target_port),
                "node_port": p.node_port,
            }
            for p in (svc.spec.ports or [])
        ]
        result.append({
            "name": svc.metadata.name,
            "type": svc.spec.type,
            "cluster_ip": svc.spec.cluster_ip,
            "external_ips": svc.spec.external_ips or [],
            "load_balancer_ip": (svc.status.load_balancer.ingress[0].ip
                                 if svc.status.load_balancer
                                 and svc.status.load_balancer.ingress
                                 else None),
            "ports": ports,
            "selector": svc.spec.selector or {},
            "creation_timestamp": str(svc.metadata.creation_timestamp or ""),
        })
    return {"namespace": namespace, "service_count": len(result), "services": result}


@mcp.tool()
def get_resource_usage(namespace: str) -> dict[str, Any]:
    """Show CPU and memory requests/limits for every running pod in a namespace."""
    validate_name(namespace, "namespace")
    pods = core_api.list_namespaced_pod(namespace=namespace)
    result = []
    for pod in pods.items:
        if pod.status.phase not in ("Running", "Pending"):
            continue
        containers = []
        for c in pod.spec.containers:
            resources = c.resources or {}
            requests = (resources.requests or {}) if resources.requests else {}
            limits = (resources.limits or {}) if resources.limits else {}
            containers.append({
                "name": c.name,
                "requests": {"cpu": requests.get("cpu"), "memory": requests.get("memory")},
                "limits": {"cpu": limits.get("cpu"), "memory": limits.get("memory")},
            })
        result.append({
            "pod": pod.metadata.name,
            "phase": pod.status.phase,
            "node": pod.spec.node_name,
            "containers": containers,
        })
    return {"namespace": namespace, "pod_count": len(result), "pods": result}


@mcp.tool()
def list_config_maps(namespace: str) -> dict[str, Any]:
    """List ConfigMaps in a namespace with their keys (values are omitted to avoid leaking secrets)."""
    validate_name(namespace, "namespace")
    cms = core_api.list_namespaced_config_map(namespace=namespace)
    result = []
    for cm in cms.items:
        result.append({
            "name": cm.metadata.name,
            "keys": sorted((cm.data or {}).keys()),
            "binary_keys": sorted((cm.binary_data or {}).keys()),
            "creation_timestamp": str(cm.metadata.creation_timestamp or ""),
        })
    return {"namespace": namespace, "configmap_count": len(result), "configmaps": result}


@mcp.tool()
def list_recent_events(namespace: str, warning_only: bool = False, limit: int = 50) -> dict[str, Any]:
    """List recent Kubernetes events for a namespace, optionally filtered to Warning events only."""
    validate_name(namespace, "namespace")
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    # The API returns events in storage order, not by recency, so read a wider
    # window and keep only the newest `limit` after sorting.
    kwargs: dict[str, Any] = {"namespace": namespace, "limit": max(limit, 500)}
    if warning_only:
        kwargs["field_selector"] = "type=Warning"
    event_list = core_api.list_namespaced_event(**kwargs)
    events = []
    for e in event_list.items:
        events.append({
            "type": e.type,
            "reason": e.reason,
            "object": f"{e.involved_object.kind}/{e.involved_object.name}",
            "message": e.message,
            "count": e.count,
            "first_timestamp": str(e.first_timestamp or e.event_time or ""),
            "last_timestamp": str(e.last_timestamp or e.event_time or ""),
            "source": e.source.component if e.source else None,
        })
    events.sort(key=lambda x: x["last_timestamp"], reverse=True)
    events = events[:limit]
    return {
        "namespace": namespace,
        "warning_only": warning_only,
        "event_count": len(events),
        "events": events,
    }


@mcp.tool()
def get_pod_resource_limits_summary(namespace: str) -> dict[str, Any]:
    """
    Summarise pods in a namespace that have missing CPU or memory requests/limits.
    Useful for spotting misconfigured workloads before they cause node pressure.
    """
    validate_name(namespace, "namespace")
    pods = core_api.list_namespaced_pod(namespace=namespace)
    missing_requests = []
    missing_limits = []
    for pod in pods.items:
        if pod.status.phase not in ("Running", "Pending"):
            continue
        for c in pod.spec.containers:
            resources = c.resources or {}
            req = (resources.requests or {}) if resources.requests else {}
            lim = (resources.limits or {}) if resources.limits else {}
            ref = f"{pod.metadata.name}/{c.name}"
            if not req.get("cpu") or not req.get("memory"):
                missing_requests.append({"pod_container": ref, "requests": req})
            if not lim.get("cpu") or not lim.get("memory"):
                missing_limits.append({"pod_container": ref, "limits": lim})
    return {
        "namespace": namespace,
        "missing_requests_count": len(missing_requests),
        "missing_limits_count": len(missing_limits),
        "missing_requests": missing_requests,
        "missing_limits": missing_limits,
    }


@mcp.tool()
def list_pods(namespace: str, phase: str = "", verbose: bool = False) -> dict[str, Any]:
    """
    List all pods in a namespace with their phase, ready status, restart count,
    node, and container images. Optionally filter by phase (Running, Pending,
    Failed, Succeeded, Unknown). Leave phase empty to list all pods.
    Set verbose=true to include pod_ip and creation_timestamp.
    """
    validate_name(namespace, "namespace")
    valid_phases = {"Running", "Pending", "Failed", "Succeeded", "Unknown", ""}
    if phase not in valid_phases:
        raise ValueError(
            "phase must be one of: Running, Pending, Failed, Succeeded, Unknown, or empty"
        )

    kwargs: dict[str, Any] = {"namespace": namespace, "limit": 500}
    if phase:
        kwargs["field_selector"] = f"status.phase={phase}"

    pods = core_api.list_namespaced_pod(**kwargs)
    result = []
    for pod in pods.items:
        statuses = pod.status.container_statuses or []
        restarts = sum(cs.restart_count or 0 for cs in statuses)
        ready_count = sum(1 for cs in statuses if cs.ready)
        total_count = len(pod.spec.containers)
        waiting_reasons = [
            f"{cs.name}: {cs.state.waiting.reason}"
            for cs in statuses
            if cs.state and cs.state.waiting and cs.state.waiting.reason
        ]
        entry: dict[str, Any] = {
            "name": pod.metadata.name,
            "phase": pod.status.phase or "Unknown",
            "ready": f"{ready_count}/{total_count}",
            "restarts": restarts,
            "node": pod.spec.node_name,
            "images": [c.image for c in pod.spec.containers],
            "waiting_reasons": waiting_reasons,
        }
        if verbose:
            entry["pod_ip"] = pod.status.pod_ip
            entry["creation_timestamp"] = str(pod.metadata.creation_timestamp or "")
        result.append(entry)
    return {
        "namespace": namespace,
        "phase_filter": phase or "all",
        "pod_count": len(result),
        "pods": result,
    }


# ---------------------------------------------------------------------------
# Cluster-wide diagnostics (work on ANY cluster, no hardcoded assumptions)
# ---------------------------------------------------------------------------

@mcp.tool()
def cluster_health_summary() -> dict[str, Any]:
    """
    Top-level health snapshot of the entire cluster.
    Returns node readiness, namespace count, total pod counts by phase,
    and any cluster-wide warning events.
    Useful as the first call when diagnosing an unknown cluster.
    """
    # Nodes
    nodes = core_api.list_node()
    node_summary = []
    not_ready_nodes = []
    for node in nodes.items:
        conditions = node.status.conditions or []
        ready_cond = next((c for c in conditions if c.type == "Ready"), None)
        ready = ready_cond.status == "True" if ready_cond else False
        pressure = [c.type for c in conditions if c.type != "Ready" and c.status == "True"]
        labels = node.metadata.labels or {}
        roles = [k.split("/")[1] for k in labels if k.startswith("node-role.kubernetes.io/")] or ["worker"]
        entry = {
            "name": node.metadata.name,
            "roles": roles,
            "ready": ready,
            "unschedulable": bool(node.spec.unschedulable),
            "pressure_conditions": pressure,
        }
        node_summary.append(entry)
        if not ready or pressure or node.spec.unschedulable:
            not_ready_nodes.append(entry)

    # Pods across all namespaces
    all_pods = core_api.list_pod_for_all_namespaces(limit=1000)
    phase_counts: dict[str, int] = {}
    crash_looping = []
    for pod in all_pods.items:
        phase = pod.status.phase or "Unknown"
        phase_counts[phase] = phase_counts.get(phase, 0) + 1
        for cs in (pod.status.container_statuses or []):
            if cs.restart_count and cs.restart_count >= 5:
                last_exit = None
                if cs.last_state and cs.last_state.terminated:
                    last_exit = {
                        "exit_code": cs.last_state.terminated.exit_code,
                        "reason": cs.last_state.terminated.reason,
                        "finished_at": str(cs.last_state.terminated.finished_at or ""),
                    }
                crash_looping.append({
                    "namespace": pod.metadata.namespace,
                    "pod": pod.metadata.name,
                    "container": cs.name,
                    "restarts": cs.restart_count,
                    "waiting_reason": cs.state.waiting.reason if cs.state and cs.state.waiting else None,
                    "last_termination": last_exit,
                })

    # Namespaces — names only, no labels needed in a summary
    namespaces = sorted(ns.metadata.name for ns in core_api.list_namespace().items)

    # Cluster-wide warning events (sample, newest 20)
    try:
        warn_events = core_api.list_event_for_all_namespaces(
            field_selector="type=Warning", limit=200
        )
        warnings = [{
            "namespace": e.metadata.namespace,
            "object": f"{e.involved_object.kind}/{e.involved_object.name}",
            "reason": e.reason,
            "message": (e.message or "")[:200],
            "count": e.count,
            "last_timestamp": str(e.last_timestamp or e.event_time or ""),
        } for e in warn_events.items]
        warnings.sort(key=lambda x: x["last_timestamp"], reverse=True)
        warnings = warnings[:20]
    except ApiException:
        warnings = []

    return {
        "node_count": len(node_summary),
        "nodes_not_ready": not_ready_nodes,
        "namespaces": namespaces,
        "pod_phase_counts": phase_counts,
        "crash_looping_containers": sorted(crash_looping, key=lambda x: x["restarts"], reverse=True)[:20],
        "recent_warning_events": warnings,
    }


@mcp.tool()
def diagnose_node(node_name: str) -> dict[str, Any]:
    """
    Deep diagnostic for a single node: conditions, pressure, capacity vs allocatable,
    taints, running pod count, and any Warning events targeting that node.
    Works on any cluster; pass any node name returned by list_nodes.
    """
    validate_name(node_name, "node name")
    node = core_api.read_node(name=node_name)
    conditions = node.status.conditions or []
    condition_details = [{
        "type": c.type,
        "status": c.status,
        "reason": c.reason,
        "message": c.message,
        "last_transition": str(c.last_transition_time or ""),
    } for c in conditions]

    # Only surface conditions that are actually problematic — removes duplicate
    # full-list / filtered-list pattern that doubled token usage.
    problem_conditions = [
        c for c in condition_details
        if (c["type"] == "Ready" and c["status"] != "True")
        or (c["type"] != "Ready" and c["status"] == "True")
    ]

    capacity = node.status.capacity or {}
    allocatable = node.status.allocatable or {}

    # Pods scheduled on this node
    pods_on_node = core_api.list_pod_for_all_namespaces(
        field_selector=f"spec.nodeName={node_name}", limit=500
    )
    pod_phases: dict[str, int] = {}
    non_running = []
    for pod in pods_on_node.items:
        phase = pod.status.phase or "Unknown"
        pod_phases[phase] = pod_phases.get(phase, 0) + 1
        if phase not in ("Running", "Succeeded"):
            non_running.append({
                "namespace": pod.metadata.namespace,
                "pod": pod.metadata.name,
                "phase": phase,
            })

    # Node-level events
    try:
        events = core_api.list_event_for_all_namespaces(
            field_selector=f"involvedObject.name={node_name},involvedObject.kind=Node",
            limit=20,
        )
        node_events = [{
            "type": e.type,
            "reason": e.reason,
            "message": (e.message or "")[:300],
            "count": e.count,
            "last_timestamp": str(e.last_timestamp or e.event_time or ""),
        } for e in events.items]
        node_events.sort(key=lambda x: x["last_timestamp"], reverse=True)
    except ApiException:
        node_events = []

    labels = node.metadata.labels or {}
    roles = [k.split("/")[1] for k in labels if k.startswith("node-role.kubernetes.io/")] or ["worker"]

    return {
        "name": node_name,
        "roles": roles,
        "unschedulable": bool(node.spec.unschedulable),
        "taints": [{"key": t.key, "effect": t.effect, "value": t.value} for t in (node.spec.taints or [])],
        "kubernetes_version": node.status.node_info.kubelet_version if node.status.node_info else None,
        "os_image": node.status.node_info.os_image if node.status.node_info else None,
        "container_runtime": node.status.node_info.container_runtime_version if node.status.node_info else None,
        "capacity": {k: capacity.get(k) for k in ("cpu", "memory", "pods", "ephemeral-storage")},
        "allocatable": {k: allocatable.get(k) for k in ("cpu", "memory", "pods", "ephemeral-storage")},
        # Only emit full conditions when there are problems; otherwise just the problem summary.
        "conditions": condition_details if problem_conditions else [],
        "problem_conditions": problem_conditions,
        "addresses": [{"type": a.type, "address": a.address} for a in (node.status.addresses or [])],
        "pod_count_by_phase": pod_phases,
        "non_running_pods": non_running,
        "recent_events": node_events,
    }


@mcp.tool()
def diagnose_namespace(namespace: str) -> dict[str, Any]:
    """
    Full health snapshot of a namespace: pod phases, unhealthy pods,
    deployment/statefulset/daemonset rollout status, PVC issues, and Warning events.
    One call gives a complete picture of any namespace on any cluster.
    """
    validate_name(namespace, "namespace")

    # Pods
    pods = core_api.list_namespaced_pod(namespace=namespace, limit=500)
    phase_counts: dict[str, int] = {}
    unhealthy_pods = []
    crash_looping = []
    for pod in pods.items:
        phase = pod.status.phase or "Unknown"
        phase_counts[phase] = phase_counts.get(phase, 0) + 1
        statuses = pod.status.container_statuses or []
        restarts = sum(cs.restart_count or 0 for cs in statuses)
        ready = bool(statuses) and all(cs.ready for cs in statuses)
        waiting_reasons = [
            f"{cs.name}: {cs.state.waiting.reason}"
            for cs in statuses
            if cs.state and cs.state.waiting and cs.state.waiting.reason
        ]
        # Completed (Succeeded) Job pods are healthy even though nothing is ready.
        if phase != "Succeeded" and (phase != "Running" or not ready):
            unhealthy_pods.append({
                "pod": pod.metadata.name,
                "phase": phase,
                "ready": ready,
                "restarts": restarts,
                "waiting_reasons": waiting_reasons,
                "node": pod.spec.node_name,
                "pod_ip": pod.status.pod_ip,
                "creation_timestamp": str(pod.metadata.creation_timestamp or ""),
            })
        for cs in statuses:
            if (cs.restart_count or 0) >= 5:
                last_exit = None
                if cs.last_state and cs.last_state.terminated:
                    last_exit = {
                        "exit_code": cs.last_state.terminated.exit_code,
                        "reason": cs.last_state.terminated.reason,
                        "finished_at": str(cs.last_state.terminated.finished_at or ""),
                    }
                crash_looping.append({
                    "pod": pod.metadata.name,
                    "container": cs.name,
                    "restarts": cs.restart_count,
                    "waiting_reason": cs.state.waiting.reason if cs.state and cs.state.waiting else None,
                    "last_termination": last_exit,
                })

    # Deployments
    deployments = apps_api.list_namespaced_deployment(namespace=namespace)
    deployment_issues = []
    for d in deployments.items:
        desired = d.spec.replicas or 0
        ready_r = d.status.ready_replicas or 0
        if ready_r < desired:
            deployment_issues.append({
                "name": d.metadata.name,
                "desired": desired,
                "ready": ready_r,
                "unavailable": d.status.unavailable_replicas or 0,
                "creation_timestamp": str(d.metadata.creation_timestamp or ""),
                "conditions": [
                    {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
                    for c in (d.status.conditions or [])
                ],
            })

    # StatefulSets
    sts_api = apps_api.list_namespaced_stateful_set(namespace=namespace)
    statefulset_issues = []
    for s in sts_api.items:
        desired = s.spec.replicas or 0
        ready_r = s.status.ready_replicas or 0
        if ready_r < desired:
            statefulset_issues.append({
                "name": s.metadata.name,
                "desired": desired,
                "ready": ready_r,
                "creation_timestamp": str(s.metadata.creation_timestamp or ""),
            })

    # DaemonSets
    ds_list = apps_api.list_namespaced_daemon_set(namespace=namespace)
    daemonset_issues = []
    for ds in ds_list.items:
        desired = ds.status.desired_number_scheduled or 0
        ready_r = ds.status.number_ready or 0
        if ready_r < desired:
            daemonset_issues.append({
                "name": ds.metadata.name,
                "desired": desired,
                "ready": ready_r,
                "unavailable": ds.status.number_unavailable or 0,
                "creation_timestamp": str(ds.metadata.creation_timestamp or ""),
            })

    # PVCs
    pvcs = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    pvc_issues = []
    for pvc in pvcs.items:
        if pvc.status.phase != "Bound":
            pvc_issues.append({
                "name": pvc.metadata.name,
                "phase": pvc.status.phase,
                "storage_class": pvc.spec.storage_class_name,
                "requested": pvc.spec.resources.requests.get("storage") if pvc.spec.resources and pvc.spec.resources.requests else None,
            })

    # Warning events
    try:
        event_list = core_api.list_namespaced_event(
            namespace=namespace, field_selector="type=Warning", limit=200
        )
        warning_events = [{
            "object": f"{e.involved_object.kind}/{e.involved_object.name}",
            "reason": e.reason,
            "message": (e.message or "")[:200],
            "count": e.count,
            "last_timestamp": str(e.last_timestamp or e.event_time or ""),
        } for e in event_list.items]
        warning_events.sort(key=lambda x: x["last_timestamp"], reverse=True)
        warning_events = warning_events[:30]
    except ApiException:
        warning_events = []

    return {
        "namespace": namespace,
        "pod_phase_counts": phase_counts,
        "unhealthy_pods": unhealthy_pods,
        "crash_looping_containers": crash_looping,
        "deployment_issues": deployment_issues,
        "statefulset_issues": statefulset_issues,
        "daemonset_issues": daemonset_issues,
        "pvc_issues": pvc_issues,
        "warning_events": warning_events,
        "is_healthy": not any([
            unhealthy_pods, crash_looping, deployment_issues,
            statefulset_issues, daemonset_issues, pvc_issues,
        ]),
    }


@mcp.tool()
def get_workload_status(namespace: str) -> dict[str, Any]:
    """
    List all workloads (Deployments, StatefulSets, DaemonSets, Jobs, CronJobs)
    in a namespace with their replica counts and rollout health.
    Works on any namespace in any cluster.
    """
    validate_name(namespace, "namespace")
    batch_api = client.BatchV1Api()

    deployments = []
    for d in apps_api.list_namespaced_deployment(namespace=namespace).items:
        desired = d.spec.replicas or 0
        ready_r = d.status.ready_replicas or 0
        deployments.append({
            "name": d.metadata.name,
            "desired": desired,
            "ready": ready_r,
            "updated": d.status.updated_replicas or 0,
            "available": d.status.available_replicas or 0,
            "healthy": ready_r == desired,
            "creation_timestamp": str(d.metadata.creation_timestamp or ""),
            "conditions": [
                {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
                for c in (d.status.conditions or [])
            ],
        })

    statefulsets = []
    for s in apps_api.list_namespaced_stateful_set(namespace=namespace).items:
        desired = s.spec.replicas or 0
        ready_r = s.status.ready_replicas or 0
        statefulsets.append({
            "name": s.metadata.name,
            "desired": desired,
            "ready": ready_r,
            "current_revision": s.status.current_revision,
            "update_revision": s.status.update_revision,
            "healthy": ready_r == desired,
            "creation_timestamp": str(s.metadata.creation_timestamp or ""),
        })

    daemonsets = []
    for ds in apps_api.list_namespaced_daemon_set(namespace=namespace).items:
        desired = ds.status.desired_number_scheduled or 0
        ready_r = ds.status.number_ready or 0
        daemonsets.append({
            "name": ds.metadata.name,
            "desired": desired,
            "ready": ready_r,
            "misscheduled": ds.status.number_misscheduled or 0,
            "healthy": ready_r == desired,
            "creation_timestamp": str(ds.metadata.creation_timestamp or ""),
        })

    jobs = []
    for j in batch_api.list_namespaced_job(namespace=namespace).items:
        conditions = j.status.conditions or []
        failed = any(c.type == "Failed" and c.status == "True" for c in conditions)
        complete = any(c.type == "Complete" and c.status == "True" for c in conditions)
        jobs.append({
            "name": j.metadata.name,
            "active": j.status.active or 0,
            "succeeded": j.status.succeeded or 0,
            "failed": j.status.failed or 0,
            "complete": complete,
            "failed_condition": failed,
            "start_time": str(j.status.start_time or ""),
            "completion_time": str(j.status.completion_time or ""),
            "creation_timestamp": str(j.metadata.creation_timestamp or ""),
        })

    cronjobs = []
    for cj in batch_api.list_namespaced_cron_job(namespace=namespace).items:
        last_schedule = str(cj.status.last_schedule_time or "never")
        cronjobs.append({
            "name": cj.metadata.name,
            "schedule": cj.spec.schedule,
            "suspended": cj.spec.suspend or False,
            "last_schedule": last_schedule,
            "last_successful_time": str(cj.status.last_successful_time or ""),
            "active_jobs": len(cj.status.active or []),
            "creation_timestamp": str(cj.metadata.creation_timestamp or ""),
        })

    return {
        "namespace": namespace,
        "deployments": deployments,
        "statefulsets": statefulsets,
        "daemonsets": daemonsets,
        "jobs": jobs,
        "cronjobs": cronjobs,
    }


@mcp.tool()
def get_pvc_status(namespace: str) -> dict[str, Any]:
    """
    List all PersistentVolumeClaims in a namespace with their phase, storage class,
    capacity, access modes, and bound PV name. Flags any PVC not in Bound state.
    """
    validate_name(namespace, "namespace")
    pvcs = core_api.list_namespaced_persistent_volume_claim(namespace=namespace)
    result = []
    issues = []
    for pvc in pvcs.items:
        capacity = (pvc.status.capacity or {}).get("storage") if pvc.status.capacity else None
        entry = {
            "name": pvc.metadata.name,
            "phase": pvc.status.phase,
            "storage_class": pvc.spec.storage_class_name,
            "access_modes": pvc.spec.access_modes or [],
            "requested_storage": pvc.spec.resources.requests.get("storage") if pvc.spec.resources and pvc.spec.resources.requests else None,
            "actual_capacity": capacity,
            "bound_volume": pvc.spec.volume_name,
            "creation_timestamp": str(pvc.metadata.creation_timestamp or ""),
        }
        result.append(entry)
        if pvc.status.phase != "Bound":
            issues.append(entry)
    return {
        "namespace": namespace,
        "pvc_count": len(result),
        "issue_count": len(issues),
        "pvcs": result,
        "issues": issues,
    }


@mcp.tool()
def list_namespaces() -> dict[str, Any]:
    """
    List all namespaces in the cluster with their status and age.
    Use this first on an unknown cluster to discover what namespaces exist
    before calling namespace-scoped tools.
    """
    namespaces = core_api.list_namespace()
    result = []
    for ns in namespaces.items:
        labels = ns.metadata.labels or {}
        # Strip internal kubernetes.io metadata labels — they're noise for diagnosis
        useful_labels = {k: v for k, v in labels.items() if not k.startswith("kubernetes.io/")}
        result.append({
            "name": ns.metadata.name,
            "status": ns.status.phase,
            "labels": useful_labels,
            "creation_timestamp": str(ns.metadata.creation_timestamp or ""),
        })
    result.sort(key=lambda x: x["name"])
    return {"namespace_count": len(result), "namespaces": result}


@mcp.tool()
def get_crashlooping_pods(namespace: str = "") -> dict[str, Any]:
    """
    Find all crash-looping containers across the cluster or within a specific namespace.
    A container is flagged if restarts >= 5 or its state is CrashLoopBackOff.
    Leave namespace empty to scan the entire cluster.
    """
    if namespace:
        validate_name(namespace, "namespace")
        pods = core_api.list_namespaced_pod(namespace=namespace, limit=500)
    else:
        pods = core_api.list_pod_for_all_namespaces(limit=1000)

    result = []
    for pod in pods.items:
        ns = pod.metadata.namespace
        for cs in (pod.status.container_statuses or []):
            waiting_reason = (
                cs.state.waiting.reason if cs.state and cs.state.waiting else None
            )
            is_crashloop = (
                waiting_reason == "CrashLoopBackOff" or (cs.restart_count or 0) >= 5
            )
            if is_crashloop:
                last_exit = None
                if cs.last_state and cs.last_state.terminated:
                    last_exit = {
                        "exit_code": cs.last_state.terminated.exit_code,
                        "reason": cs.last_state.terminated.reason,
                        "finished_at": str(cs.last_state.terminated.finished_at or ""),
                    }
                result.append({
                    "namespace": ns,
                    "pod": pod.metadata.name,
                    "container": cs.name,
                    "restart_count": cs.restart_count or 0,
                    "waiting_reason": waiting_reason,
                    "last_termination": last_exit,
                    "node": pod.spec.node_name,
                })
    result.sort(key=lambda x: x["restart_count"], reverse=True)
    return {
        "scope": namespace or "cluster-wide",
        "crashlooping_count": len(result),
        "containers": result,
    }


@mcp.tool()
def get_pending_pods(namespace: str = "") -> dict[str, Any]:
    """
    Find all Pending pods across the cluster or in a specific namespace.
    Includes scheduling failure reasons from pod conditions and events,
    which pinpoints node affinity mismatches, resource exhaustion, or missing PVCs.
    Leave namespace empty to scan the entire cluster.
    """
    if namespace:
        validate_name(namespace, "namespace")
        pods = core_api.list_namespaced_pod(namespace=namespace, limit=500)
    else:
        pods = core_api.list_pod_for_all_namespaces(limit=1000)

    result = []
    for pod in pods.items:
        if pod.status.phase != "Pending":
            continue
        ns = pod.metadata.namespace
        unschedulable_msg = None
        for cond in (pod.status.conditions or []):
            if cond.type == "PodScheduled" and cond.status == "False":
                unschedulable_msg = cond.message
        # Fetch scheduling events for this pod
        try:
            events = core_api.list_namespaced_event(
                namespace=ns,
                field_selector=f"involvedObject.name={pod.metadata.name},type=Warning",
                limit=5,
            )
            event_messages = list({
                e.message for e in events.items if e.message
            })
        except ApiException:
            event_messages = []

        result.append({
            "namespace": ns,
            "pod": pod.metadata.name,
            "node": pod.spec.node_name,
            "unschedulable_reason": unschedulable_msg,
            "warning_events": event_messages,
            "creation_timestamp": str(pod.metadata.creation_timestamp or ""),
            "resource_requests": {
                c.name: {
                    "cpu": (c.resources.requests or {}).get("cpu") if c.resources and c.resources.requests else None,
                    "memory": (c.resources.requests or {}).get("memory") if c.resources and c.resources.requests else None,
                }
                for c in pod.spec.containers
            },
        })
    return {
        "scope": namespace or "cluster-wide",
        "pending_count": len(result),
        "pods": result,
    }


# ---------------------------------------------------------------------------
# Service -> endpoint tracing (read-only)
# ---------------------------------------------------------------------------

@mcp.tool()
def get_service_endpoints(namespace: str, service_name: str = "") -> dict[str, Any]:
    """
    Trace Services to the pods behind them: selector matches, ready and
    not-ready endpoint addresses, and port mappings. Pass service_name for one
    Service; leave it empty to check every Service in the namespace (only the
    unhealthy ones are returned in that mode).
    Flags the usual causes of connection failures: a selector matching no pods,
    pods that are not Ready, or a Service whose endpoints are missing entirely.
    """
    validate_name(namespace, "namespace")
    if service_name:
        validate_name(service_name, "service name")
        services = [core_api.read_namespaced_service(name=service_name, namespace=namespace)]
    else:
        services = core_api.list_namespaced_service(namespace=namespace).items

    pods = core_api.list_namespaced_pod(namespace=namespace, limit=500).items
    result = []
    for svc in services:
        selector = svc.spec.selector or {}
        matching_pods = [
            pod for pod in pods
            if selector
            and all((pod.metadata.labels or {}).get(k) == v for k, v in selector.items())
        ]
        ready_pods = []
        for pod in matching_pods:
            statuses = pod.status.container_statuses or []
            if pod.status.phase == "Running" and statuses and all(cs.ready for cs in statuses):
                ready_pods.append(pod.metadata.name)

        ready_endpoints = []
        not_ready_endpoints = []
        try:
            endpoint_sets = core_api.read_namespaced_endpoints(
                name=svc.metadata.name, namespace=namespace
            )
            for subset in endpoint_sets.subsets or []:
                for addr in subset.addresses or []:
                    ready_endpoints.append({
                        "ip": addr.ip,
                        "pod": addr.target_ref.name if addr.target_ref else None,
                    })
                for addr in subset.not_ready_addresses or []:
                    not_ready_endpoints.append({
                        "ip": addr.ip,
                        "pod": addr.target_ref.name if addr.target_ref else None,
                    })
        except ApiException:
            # Endpoints may be absent on very new clusters; report what we know.
            pass

        ports = [
            {
                "port": p.port,
                "protocol": p.protocol,
                "target_port": str(p.target_port),
                "node_port": p.node_port,
            }
            for p in (svc.spec.ports or [])
        ]

        if svc.spec.type == "ExternalName":
            likely_cause = (
                "ExternalName Service: it resolves through DNS and has no pods or "
                "endpoints; failures come from DNS or the external target."
            )
        elif not selector:
            likely_cause = None if ready_endpoints else (
                "Service has no selector and no manually managed endpoints, so no "
                "traffic can reach a backend."
            )
        elif not matching_pods:
            likely_cause = (
                f"Selector {selector} matches no pods in {namespace}: traffic has "
                "nowhere to go. Check for a namespace or label mismatch."
            )
        elif not ready_endpoints:
            likely_cause = (
                "Pods match the selector but none are Ready, so the Service has no "
                "ready endpoints."
                if not ready_pods else
                "Pods are Ready but the Service has no endpoints: check targetPort "
                "and publishedNotReadyAddresses/readiness gates."
            )
        else:
            likely_cause = None

        result.append({
            "service": svc.metadata.name,
            "type": svc.spec.type,
            "cluster_ip": svc.spec.cluster_ip,
            "external_name": svc.spec.external_name,
            "selector": selector,
            "ports": ports,
            "matching_pods": [pod.metadata.name for pod in matching_pods],
            "ready_pods": ready_pods,
            "ready_endpoint_count": len(ready_endpoints),
            "not_ready_endpoint_count": len(not_ready_endpoints),
            "ready_endpoints": ready_endpoints[:50],
            "not_ready_endpoints": not_ready_endpoints[:50],
            "healthy": bool(ready_endpoints) or svc.spec.type == "ExternalName",
            "likely_cause": likely_cause,
        })

    unhealthy = [entry for entry in result if not entry["healthy"]]
    return {
        "namespace": namespace,
        "service_count": len(result),
        "unhealthy_count": len(unhealthy),
        "checked": service_name or "all services in namespace",
        "services": result if service_name else unhealthy,
    }


# ---------------------------------------------------------------------------
# Approved mutation: rolling restart of a Deployment
# ---------------------------------------------------------------------------

@mcp.tool()
def restart_deployment(namespace: str, deployment_name: str, reason: str = "") -> dict[str, Any]:
    """
    Trigger a rolling restart of a Deployment by stamping the pod template, the
    same effect as `kubectl rollout restart`. Pods are replaced gradually using
    the Deployment's existing rollout strategy, so the Service keeps serving.
    This CHANGES the cluster: MCP clients that support approval must confirm it
    before it runs. Use it only after the diagnosis points at stale pods.
    """
    validate_name(namespace, "namespace")
    validate_name(deployment_name, "deployment name")
    reason = (reason or "").strip()
    if len(reason) > 200:
        raise ValueError("reason must be 200 characters or fewer")

    restarted_at = datetime.now(timezone.utc).isoformat()
    annotations = {"kubectl.kubernetes.io/restartedAt": restarted_at}
    if reason:
        annotations["kubernetes-mcp-server/restart-reason"] = reason
    try:
        apps_api.patch_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
            body={"spec": {"template": {"metadata": {"annotations": annotations}}}},
        )
    except ApiException as exc:
        return {"namespace": namespace, "deployment": deployment_name, "restarted": False,
                "error": f"Restart failed: HTTP {exc.status} {exc.reason}"}

    deployment = apps_api.read_namespaced_deployment(name=deployment_name, namespace=namespace)
    status = deployment.status
    return {
        "namespace": namespace,
        "deployment": deployment_name,
        "restarted": True,
        "restarted_at": restarted_at,
        "reason": reason or None,
        "generation": deployment.metadata.generation,
        "observed_generation": status.observed_generation,
        "desired_replicas": deployment.spec.replicas,
        "ready_replicas": status.ready_replicas or 0,
        "available_replicas": status.available_replicas or 0,
        "message": (
            f"Rollout started for {namespace}/{deployment_name}; new pods roll out "
            "gradually. Watch ready_replicas to confirm it settles."
        ),
    }


# ---------------------------------------------------------------------------
# Guarded pod exec (read-only commands, no shell)
# ---------------------------------------------------------------------------

def _validate_exec_command(command: str) -> list[str]:
    """Parse one command and reject anything outside the safe diagnostic set."""
    if not command or not command.strip():
        raise ValueError("command must not be empty")
    if len(command) > 500:
        raise ValueError("command must be 500 characters or fewer")
    if "\n" in command or "\r" in command:
        raise ValueError("only one command per call; newlines are not supported")
    try:
        args = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"Could not parse command: {exc}") from exc
    if not args:
        raise ValueError("command must not be empty")

    binary = os.path.basename(args[0])
    if binary not in EXEC_ALLOWED_COMMANDS:
        raise ValueError(
            f"{binary!r} is not an allowed diagnostic command. Allowed: "
            f"{', '.join(sorted(EXEC_ALLOWED_COMMANDS))}"
        )
    if len(args) > 12:
        raise ValueError("command has too many arguments (max 12)")

    if binary in {"curl", "wget"}:
        for arg in args[1:]:
            if arg.split("=", 1)[0] in EXEC_BLOCKED_CURL_FLAGS:
                raise ValueError(
                    f"{arg} is blocked: HTTP clients may only fetch (GET/HEAD), "
                    "not upload, write files, or change methods"
                )
    if binary == "openssl":
        if any(arg in {"-out", "-keyout", "-CAfile"} for arg in args[1:]):
            raise ValueError("openssl may only be used for connection checks (no -out/-keyout)")
    if binary == "ip":
        subcommands = [arg for arg in args[1:] if not arg.startswith("-")]
        allowed = {"addr", "a", "address", "route", "r", "neigh", "n", "neighbor", "link", "l"}
        if not subcommands or subcommands[0] not in allowed:
            raise ValueError(
                f"ip subcommand must be one of: {', '.join(sorted(allowed))} (read-only views)"
            )
        if any(arg in {"set", "add", "del", "delete", "flush", "change", "replace", "append"}
               for arg in args[1:]):
            raise ValueError("ip changes are blocked; only show/list views are allowed")
    return args


@mcp.tool()
def exec_in_pod(
    namespace: str,
    pod_name: str,
    command: str,
    container: str = "",
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    """
    Run ONE read-only diagnostic command inside a running container, without a
    shell. Only inspection binaries are allowed (cat, tail, grep, env, ps, df,
    ss, netstat, curl/wget GET, dig, nslookup, ip ...); anything else is refused,
    and output is truncated. Use it to check in-container DNS, environment,
    config files, listening ports or outbound connectivity.
    This EXECUTES inside a live pod: approval-gated clients must confirm it first.
    """
    if not EXEC_ENABLED:
        return {"error": "pod exec is disabled (MCP_ENABLE_POD_EXEC=false)"}
    validate_name(namespace, "namespace")
    validate_name(pod_name, "pod name")
    if not 1 <= timeout_seconds <= 60:
        raise ValueError("timeout_seconds must be between 1 and 60")

    args = _validate_exec_command(command)
    pod = core_api.read_namespaced_pod(name=pod_name, namespace=namespace)
    if pod.status.phase != "Running":
        raise ValueError(f"Pod {pod_name} is {pod.status.phase}; exec needs a Running pod")
    container_names = [spec.name for spec in pod.spec.containers]
    if container:
        if container not in container_names:
            raise ValueError(f"container must be one of: {', '.join(container_names)}")
    else:
        container = container_names[0]

    try:
        response = pod_stream(
            core_api.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container=container,
            command=args,
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            _preload_content=False,
        )
    except ApiException as exc:
        return {"namespace": namespace, "pod": pod_name, "command": " ".join(args),
                "error": f"Could not open exec session: HTTP {exc.status} {exc.reason}"}

    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    timed_out = False
    deadline = time.monotonic() + timeout_seconds
    try:
        while response.is_open():
            if time.monotonic() > deadline:
                timed_out = True
                break
            response.update(timeout=1)
            if response.peek_stdout():
                stdout_parts.append(response.read_stdout())
            if response.peek_stderr():
                stderr_parts.append(response.read_stderr())
    except Exception as exc:  # websocket/SPDY errors surface as many types
        return {"namespace": namespace, "pod": pod_name, "container": container,
                "command": " ".join(args), "error": f"exec session failed: {exc}"}
    finally:
        try:
            response.close()
        except Exception:
            pass

    stdout = "".join(stdout_parts)
    stderr = "".join(stderr_parts)
    return {
        "namespace": namespace,
        "pod": pod_name,
        "container": container,
        "command": " ".join(args),
        "stdout": stdout[:EXEC_MAX_OUTPUT_CHARS],
        "stderr": stderr[:EXEC_MAX_OUTPUT_CHARS],
        "stdout_truncated": len(stdout) > EXEC_MAX_OUTPUT_CHARS,
        "stderr_truncated": len(stderr) > EXEC_MAX_OUTPUT_CHARS,
        "timed_out": timed_out,
    }


class BearerAuthMiddleware:
    """Require `Authorization: Bearer <token>` on every HTTP request.

    Wraps the whole SSE app, so both the `/sse` stream and the `/messages`
    POST endpoint reject unauthenticated clients. Implemented as raw ASGI
    middleware so SSE responses keep streaming unbuffered.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), self.token):
            await self.app(scope, receive, send)
            return

        client = scope.get("client") or ("unknown", 0)
        logger.warning(
            "Rejected unauthenticated %s request to %s from %s",
            scope.get("method", "?"), scope.get("path", "?"), client[0],
        )
        response = JSONResponse(
            {"error": "unauthorized", "detail": "Send 'Authorization: Bearer <token>'."},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="devops-mcp"'},
        )
        await response(scope, receive, send)


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "stdio").lower()
    if transport == "sse":
        import uvicorn

        host = os.getenv("MCP_HOST", "0.0.0.0")
        port = int(os.getenv("MCP_PORT", "9998"))
        app = mcp.sse_app()
        if AUTH_TOKEN:
            app = BearerAuthMiddleware(app, AUTH_TOKEN)
            logger.info("SSE bearer-token authentication enabled")
        else:
            logger.warning(
                "No bearer token available - the SSE endpoint accepts unauthenticated clients"
            )
        logger.info("Starting MCP server in SSE mode on %s:%s", host, port)
        uvicorn.run(app, host=host, port=port, log_level="info")
    else:
        logger.info("Starting MCP server in stdio mode")
        mcp.run(transport="stdio")
