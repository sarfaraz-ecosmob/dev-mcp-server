# Self-Healing DevOps MCP Server

A read-only MCP (Model Context Protocol) server that connects AI assistants to your Kubernetes cluster. Ask your AI to diagnose pods, inspect deployments, find crash-looping containers, check node health, audit PVCs, and query Prometheus — all without leaving your chat interface.

Works with any MCP-compatible client: Claude Code, Cursor, Windsurf, Continue, and any tool that supports the MCP stdio or SSE transport.

---

## Deployment Options

The server supports two transport modes:

| Mode | Use Case | Where to Run |
|------|----------|--------------|
| **stdio** (default) | Local development, single user | Same machine as the AI client |
| **SSE / HTTP** | Shared/remote server, team use | Any Linux server with `kubectl` access |

---

## Requirements

- Python 3.10 or newer
- `kubectl` configured with access to your cluster (kubeconfig or in-cluster service account)
- An MCP-compatible AI client (Claude Code, Cursor, Windsurf, Continue, etc.)
- Optional: a reachable Prometheus endpoint for metric queries

---

## Installation

### Linux / macOS

```bash
git clone <repo-url> devops-mcp-server
cd devops-mcp-server
chmod +x setup.sh
./setup.sh
```

`setup.sh` creates a `.venv` virtual environment and installs all dependencies.

**Debian / Ubuntu** — if `python3 -m venv` fails:
```bash
sudo apt-get install python3-venv
./setup.sh
```

**RHEL / Rocky / AlmaLinux** — if venv is missing:
```bash
sudo dnf install python3.10-venv   # adjust version as needed
./setup.sh
```

**macOS with Homebrew**:
```bash
brew install python@3.11
PYTHON_BIN=python3.11 ./setup.sh
```

### Windows (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

---

## Verify Kubernetes Access

Before connecting an AI client, confirm that the identity running the MCP server can reach your cluster:

```bash
kubectl config current-context
kubectl auth can-i list pods -n default
kubectl auth can-i get pods/log -n default
kubectl auth can-i list events -n default
kubectl auth can-i get deployments -n default
kubectl auth can-i list replicasets -n default
kubectl auth can-i list nodes
kubectl auth can-i list namespaces
```

All should return `yes`. For production clusters, use a dedicated namespace-scoped service account and RoleBinding — do not use `cluster-admin`.

---

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_TRANSPORT` | `stdio` | Transport mode: `stdio` (local) or `sse` (remote/HTTP). |
| `MCP_HOST` | `0.0.0.0` | Host to bind when `MCP_TRANSPORT=sse`. |
| `MCP_PORT` | `8080` | Port to listen on when `MCP_TRANSPORT=sse`. |
| `PROMETHEUS_URL` | _(empty)_ | Prometheus base URL, e.g. `http://127.0.0.1:9090`. Leave unset to disable Prometheus tools. |
| `PROMETHEUS_TIMEOUT` | `10` | Request timeout in seconds for Prometheus queries. |
| `MCP_ENABLE_POD_EXEC` | `true` | Set to `false` to remove pod exec entirely (it then returns a disabled error). |
| `MCP_EXEC_MAX_OUTPUT_CHARS` | `4000` | Per-stream cap on `exec_in_pod` stdout/stderr before truncation. |
| `LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`. Logs go to stderr. |

The server does **not** auto-load `.env` files. Pass variables through your shell or MCP client config (see examples below).

---

## Option 1 — Local Machine (stdio transport)

Run the MCP server on the same machine as your AI client. The client spawns the Python process directly over stdin/stdout. This is the simplest setup and requires no network configuration.

### Run the Server Manually (for testing)

```bash
# Linux / macOS
.venv/bin/python server.py

# Windows
.venv\Scripts\python server.py
```

The server speaks MCP over stdio. You will not see a prompt — it waits for JSON-RPC messages from a client. Use `Ctrl+C` to stop it.

To test it directly from the terminal:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  | .venv/bin/python server.py 2>/dev/null
```

Use the built-in MCP inspector for interactive testing:

```bash
.venv/bin/mcp dev server.py
```

This opens a browser UI where you can call tools and inspect responses without writing JSON.

### Connect to an AI Client (stdio)

The server uses **stdio transport** — the client launches the Python process and communicates over its stdin/stdout. You configure this with an absolute path to the Python binary inside `.venv` and the absolute path to `server.py`.

Find your absolute path:

```bash
pwd   # prints something like /home/sarfaraz/devops-mcp-server
```

#### Claude Code

1. Copy the example config to your project root:
   ```bash
   cp .mcp.json.example .mcp.json
   ```

2. Edit `.mcp.json` and replace the placeholder paths:
   ```json
   {
     "mcpServers": {
       "self-healing-devops": {
         "type": "stdio",
         "command": "/home/youruser/devops-mcp-server/.venv/bin/python",
         "args": ["/home/youruser/devops-mcp-server/server.py"],
         "env": {
           "LOG_LEVEL": "INFO",
           "PROMETHEUS_URL": "http://127.0.0.1:9090",
           "PROMETHEUS_TIMEOUT": "10"
         }
       }
     }
   }
   ```

3. From the project directory, run `claude`.

4. Inside Claude Code, run `/mcp` to verify the connection and approve the server if prompted.

5. Ask Claude: *"List all pods in the default namespace"* or *"Is my cluster healthy?"*

> **Windows path example:**
> ```json
> "command": "C:\\Users\\youruser\\devops-mcp-server\\.venv\\Scripts\\python.exe"
> ```

#### Cursor

1. Open **Cursor Settings** → **MCP** (or edit `~/.cursor/mcp.json`).

2. Add the server under `mcpServers`:
   ```json
   {
     "mcpServers": {
       "self-healing-devops": {
         "command": "/home/youruser/devops-mcp-server/.venv/bin/python",
         "args": ["/home/youruser/devops-mcp-server/server.py"],
         "env": {
           "LOG_LEVEL": "INFO"
         }
       }
     }
   }
   ```

3. Restart Cursor. The MCP indicator in the status bar should show the server as connected.

4. Use the Agent or Composer panel and ask: *"Show me unhealthy pods across all namespaces"*.

#### Windsurf

1. Edit `~/.codeium/windsurf/mcp_config.json` (create it if it does not exist):
   ```json
   {
     "mcpServers": {
       "self-healing-devops": {
         "command": "/home/youruser/devops-mcp-server/.venv/bin/python",
         "args": ["/home/youruser/devops-mcp-server/server.py"],
         "env": {
           "LOG_LEVEL": "INFO"
         }
       }
     }
   }
   ```

2. Restart Windsurf. The Cascade panel will show available MCP tools.

#### Continue (VS Code / JetBrains extension)

1. Open `~/.continue/config.json` and add to the `mcpServers` array:
   ```json
   {
     "mcpServers": [
       {
         "name": "self-healing-devops",
         "command": "/home/youruser/devops-mcp-server/.venv/bin/python",
         "args": ["/home/youruser/devops-mcp-server/server.py"],
         "env": {
           "LOG_LEVEL": "INFO"
         }
       }
     ]
   }
   ```

2. Reload the Continue extension. Tools will be available in the chat panel.

#### Any other MCP stdio client

All MCP stdio clients follow the same pattern. The required fields are:

| Field | Value |
|-------|-------|
| `command` | Absolute path to `.venv/bin/python` (or `.venv\Scripts\python.exe` on Windows) |
| `args` | `["/absolute/path/to/server.py"]` |
| `env` | Optional: `LOG_LEVEL`, `PROMETHEUS_URL`, `PROMETHEUS_TIMEOUT` |

---

## Option 2 — Remote / Dedicated Server (SSE/HTTP transport)

Run the MCP server on a dedicated Linux server that has `kubectl` access to your cluster. Any number of AI clients on any machine can then connect to it over HTTP. This is the recommended setup for teams or when you want a single always-on MCP endpoint.

### Architecture

```
  Your laptop / workstation
  ┌──────────────────────────────┐
  │  AI Client (Cursor / Claude) │
  │  connects via HTTP SSE       │
  └────────────┬─────────────────┘
               │  http://mcp-server:8080/sse
               ▼
  Dedicated server (e.g. jump host / bastion)
  ┌──────────────────────────────────────────┐
  │  devops-mcp-server  (SSE mode)           │
  │  kubectl configured → Kubernetes cluster │
  └──────────────────────────────────────────┘
```

### 1. Set Up the Server

SSH into your dedicated server and install the MCP server:

```bash
git clone <repo-url> devops-mcp-server
cd devops-mcp-server
chmod +x setup.sh
./setup.sh
```

### 2. Copy Kubeconfig to the Server

The MCP server needs `kubectl` access. Copy your kubeconfig from wherever it currently works:

```bash
# From your local machine — copy kubeconfig to the remote server
scp ~/.kube/config user@mcp-server:/home/user/.kube/config

# Then on the remote server, verify access
kubectl config current-context
kubectl auth can-i list pods -n default
```

Alternatively, if the server is running inside the Kubernetes cluster, the in-cluster service account is used automatically (no kubeconfig needed).

### 3. Start the Server in SSE Mode

```bash
# Basic start
MCP_TRANSPORT=sse .venv/bin/python server.py

# With all options
MCP_TRANSPORT=sse \
MCP_HOST=0.0.0.0 \
MCP_PORT=8080 \
PROMETHEUS_URL=http://prometheus.monitoring.svc:9090 \
LOG_LEVEL=INFO \
  .venv/bin/python server.py
```

The server will log: `Starting MCP server in SSE mode on 0.0.0.0:8080`

### 4. Run as a systemd Service (recommended for production)

Create a service file so the server starts automatically and restarts on failure:

```bash
sudo tee /etc/systemd/system/devops-mcp.service > /dev/null <<EOF
[Unit]
Description=DevOps MCP Server
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/home/youruser/devops-mcp-server
ExecStart=/home/youruser/devops-mcp-server/.venv/bin/python server.py
Restart=on-failure
RestartSec=5

Environment=MCP_TRANSPORT=sse
Environment=MCP_HOST=0.0.0.0
Environment=MCP_PORT=8080
Environment=LOG_LEVEL=INFO
Environment=PROMETHEUS_URL=http://prometheus.monitoring.svc:9090
Environment=KUBECONFIG=/home/youruser/.kube/config

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable devops-mcp
sudo systemctl start devops-mcp
sudo systemctl status devops-mcp
```

Check logs:
```bash
journalctl -u devops-mcp -f
```

### 5. (Optional) Put Behind nginx with TLS

For secure remote access, proxy the server behind nginx with HTTPS:

```nginx
server {
    listen 443 ssl;
    server_name mcp.yourcompany.com;

    ssl_certificate     /etc/letsencrypt/live/mcp.yourcompany.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.yourcompany.com/privkey.pem;

    location / {
        proxy_pass         http://127.0.0.1:8080;
        proxy_http_version 1.1;

        # Required for SSE (Server-Sent Events) streaming
        proxy_set_header   Connection "";
        proxy_buffering    off;
        proxy_cache        off;
        proxy_read_timeout 3600s;

        proxy_set_header   Host $host;
        proxy_set_header   X-Real-IP $remote_addr;
    }
}
```

### 6. Connect AI Clients to the Remote Server

Once the server is running, point your AI clients at the SSE endpoint. Replace `http://mcp-server:8080` with your server's actual IP/hostname (or HTTPS URL if behind nginx).

#### Claude Code

Edit `.mcp.json`:
```json
{
  "mcpServers": {
    "self-healing-devops": {
      "type": "sse",
      "url": "http://mcp-server:8080/sse"
    }
  }
}
```

#### Cursor

Edit `~/.cursor/mcp.json`:
```json
{
  "mcpServers": {
    "self-healing-devops": {
      "type": "sse",
      "url": "http://mcp-server:8080/sse"
    }
  }
}
```

#### Windsurf

Edit `~/.codeium/windsurf/mcp_config.json`:
```json
{
  "mcpServers": {
    "self-healing-devops": {
      "type": "sse",
      "url": "http://mcp-server:8080/sse"
    }
  }
}
```

#### Continue

Edit `~/.continue/config.json`:
```json
{
  "mcpServers": [
    {
      "name": "self-healing-devops",
      "url": "http://mcp-server:8080/sse"
    }
  ]
}
```

#### Any other MCP SSE client

| Field | Value |
|-------|-------|
| `type` | `sse` |
| `url` | `http://<server-ip>:<port>/sse` (or `https://` if behind TLS proxy) |

---

## Available Tools

### Discovery

| Tool | Arguments | Description |
|------|-----------|-------------|
| `list_namespaces` | — | List all namespaces in the cluster. Start here on an unknown cluster. |
| `list_nodes` | `verbose=false` | List all nodes with roles, readiness, taints, and k8s version. Set `verbose=true` for capacity and addresses. |
| `list_pods` | `namespace`, `phase=""` | List all pods in a namespace. Filter by phase: `Running`, `Pending`, `Failed`, `Succeeded`, `Unknown`. |
| `list_services` | `namespace` | List services with type, ports, cluster IP, and selectors. |
| `get_service_endpoints` | `namespace`, `service_name=""` | Trace a Service to its pods: selector matches, ready/not-ready endpoint IPs, port mapping, and the likely cause of missing endpoints. Leave `service_name` empty to check every Service in the namespace (unhealthy ones only). |
| `list_config_maps` | `namespace` | List ConfigMaps with key names (values omitted for security). |

### Diagnostics

| Tool | Arguments | Description |
|------|-----------|-------------|
| `cluster_health_summary` | — | Top-level cluster snapshot: node readiness, pod phases, crash-looping containers, warning events. |
| `diagnose_namespace` | `namespace` | Full health check of a namespace: pods, deployments, statefulsets, daemonsets, PVCs, warning events. |
| `diagnose_node` | `node_name` | Deep node diagnostic: conditions, pressure, capacity vs allocatable, pods on node, node events. |
| `list_unhealthy_pods` | `namespace` | Pods that are not Running or have unready containers. |
| `get_pod_diagnostics` | `namespace`, `pod_name`, `tail_lines=100` | Pod status, container states, recent events, and logs (up to 200 lines). |
| `get_crashlooping_pods` | `namespace=""` | All crash-looping containers (restarts ≥ 5 or CrashLoopBackOff). Leave namespace empty for cluster-wide scan. |
| `get_pending_pods` | `namespace=""` | All Pending pods with scheduling failure reasons. Leave namespace empty for cluster-wide scan. |
| `exec_in_pod` | `namespace`, `pod_name`, `command`, `container=""`, `timeout_seconds=20` | **Executes** one read-only diagnostic command inside a running container, with no shell. Only an allowlist of inspection binaries is permitted; output is truncated. Approval-gated clients must confirm it first. |

### Workloads

| Tool | Arguments | Description |
|------|-----------|-------------|
| `get_deployment_status` | `namespace`, `deployment_name` | Deployment health and ReplicaSet revision history. |
| `get_workload_status` | `namespace` | Replica health for Deployments, StatefulSets, DaemonSets, Jobs, and CronJobs. |
| `restart_deployment` | `namespace`, `deployment_name`, `reason=""` | **Mutating.** Rolling restart (same as `kubectl rollout restart`) by stamping the pod template. Approval-gated clients must confirm it first. |

### Resources

| Tool | Arguments | Description |
|------|-----------|-------------|
| `get_resource_usage` | `namespace` | CPU and memory requests/limits for every running pod. |
| `get_pod_resource_limits_summary` | `namespace` | Pods missing CPU or memory requests/limits — catches misconfigured workloads. |
| `get_pvc_status` | `namespace` | PersistentVolumeClaims with phase, storage class, capacity, and access modes. Flags non-Bound PVCs. |

### Observability

| Tool | Arguments | Description |
|------|-----------|-------------|
| `list_recent_events` | `namespace`, `warning_only=false`, `limit=50` | Recent cluster events. Set `warning_only=true` to focus on problems. |
| `query_prometheus` | `promql` | Run a read-only Prometheus instant query. Requires `PROMETHEUS_URL`. |

---

## Example Prompts for AI Clients

```
Is the cluster healthy?
List all namespaces and their status.
Show me all pods in the qtivity namespace.
Find any crash-looping containers across the cluster.
Why is pod <name> in the <namespace> namespace failing?
Show me the deployment history for <deployment> in <namespace>.
Are there any pending pods and why are they stuck?
Which pods are missing resource limits in the monitoring namespace?
Show me node ofs-qtt-webb01 diagnostics.
Query Prometheus: rate(http_requests_total[5m])
```

---

## Security Notes

- **19 of the 22 tools are read-only.** Three can act on the cluster:
  - `restart_deployment` patches the Deployment's pod template (a rolling restart).
  - `exec_in_pod` runs a command inside a live container.
  - Both are matched by the bundled web UI's `MUTATING_TOOL_REGEX`, so that client pauses and asks the user before running them.
- **`exec_in_pod` safety:** no shell is involved, so `;`, `|`, `>`, `$` are inert arguments. Only an allowlist of read-only binaries is accepted (`cat`, `tail`, `grep`, `env`, `ps`, `df`, `ss`, `netstat`, `curl`/`wget` GET only, `dig`, `nslookup`, `ip ... show` …). `curl`/`wget` upload/output flags and `ip` mutation subcommands are rejected, newlines are rejected, and output is truncated. Set `MCP_ENABLE_POD_EXEC=false` to disable it entirely.
- Other MCP clients have no approval gate of their own: the allowlist and `MCP_ENABLE_POD_EXEC` are the only in-process guards. Restrict RBAC accordingly (`pods/exec` and `deployments/patch` are separate permissions) and keep `restart_deployment` off production contexts you do not want touched.
- **SSE mode exposes Kubernetes access over the network.** Restrict the port with a firewall to trusted IPs, or put it behind an authenticating reverse proxy (nginx + TLS + basic auth / OAuth).
- Pod logs may contain passwords, tokens, or personal data. Add log redaction before sending production logs to an AI model.
- Restrict Kubernetes RBAC to the required namespaces and resources. Do not use `cluster-admin`.
- Protect Prometheus with TLS, authentication, and network controls in production.
- Do not store credentials in source control. Use a secrets manager or environment injection.
- Review all AI-generated diagnoses before acting. Add explicit approval gates before implementing any write actions.
- Pin dependency versions for production (`requirements.txt`) rather than allowing unreviewed upgrades.

---

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `ConfigException` | No kubeconfig or in-cluster config found | Run `kubectl config current-context` and ensure kubeconfig is present, or run inside a pod with a valid service account |
| `Forbidden` (403) | Missing RBAC permissions | Adjust the namespace-scoped Role and RoleBinding to include the required read operations |
| `PROMETHEUS_URL is not configured` | Environment variable not set | Set `PROMETHEUS_URL` in your shell or MCP client `env` block |
| Prometheus connection error | URL unreachable from MCP process | Verify URL is reachable from the machine running the MCP server; check TLS/auth settings |
| MCP client shows server disconnected (stdio) | Wrong path in config | Check that both the Python binary path and `server.py` path are correct absolute paths; run `server.py` manually to confirm it starts |
| MCP client cannot connect (SSE) | Wrong URL or port not open | Verify `MCP_TRANSPORT=sse` is set, check the port with `curl http://mcp-server:8080/sse`, check firewall rules |
| SSE connection drops after idle | Reverse proxy timeout | Set `proxy_read_timeout 3600s` in nginx; SSE requires a long-lived connection |
| `ModuleNotFoundError` | Dependencies not installed | Run `./setup.sh` again or `.venv/bin/pip install -r requirements.txt` |
| Tools not appearing in client | Server not approved | In Claude Code run `/mcp`; in Cursor check MCP settings; restart the client after config changes |
