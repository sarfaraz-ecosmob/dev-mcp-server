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
| `MCP_PORT` | `9998` | Port to listen on when `MCP_TRANSPORT=sse`. |
| `MCP_AUTH_TOKEN` | _(empty)_ | Bearer token required on every SSE request (`/sse` and `/messages`). Unset means “use the shared token file”: SSE mode reads `.mcp-auth-token` in the repository root and generates it (mode `600`) on first run, so the webapp and other local clients authenticate without copying the secret. Set it explicitly to override the file. |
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
               │  http://mcp-server:9998/sse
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

Throughout this section `.venv` is the virtualenv created by `setup.sh`. If the checkout already has a `venv/` directory (as the bundled `kubernetes-mcp-server.service` assumes), substitute that path. Pick one with:

```bash
ls -d .venv venv
```

### 3. Start the Server in SSE Mode

Start bound to loopback first — it proves the transport works without exposing cluster access to the network yet:

```bash
# Generate a token once, then reuse the same value for every client
TOKEN=$(openssl rand -hex 32) && echo "$TOKEN"

MCP_TRANSPORT=sse \
MCP_HOST=127.0.0.1 \
MCP_PORT=9998 \
MCP_AUTH_TOKEN="$TOKEN" \
LOG_LEVEL=INFO \
  .venv/bin/python server.py
```

The server logs `SSE bearer-token authentication enabled`, then `Starting MCP server in SSE mode on 127.0.0.1:9998`, and keeps running (Ctrl+C to stop). Without `MCP_AUTH_TOKEN` it logs `MCP_AUTH_TOKEN is not set - generated a shared token in <repo>/.mcp-auth-token` and still requires a token — that file is what local clients such as the webapp read, so a fresh checkout works with no manual token copying.

With a token set, every HTTP request to the SSE app must carry `Authorization: Bearer <token>`, otherwise the server answers `401` and logs the rejected request with its client IP.

Only the value `sse` selects SSE mode. Any other value (`http`, `streamable-http`, typos) **silently falls back to stdio**, so the process exits instead of listening — always confirm with the check in step 4.

### 4. Verify the Endpoint Locally

With the server still running in another terminal:

```bash
# Is anything listening on the port?
ss -ltnp | grep 9998

# Without a token: expect 401
curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 http://127.0.0.1:9998/sse

# With the token: expect the SSE handshake
curl -sN --max-time 3 -H "Authorization: Bearer $TOKEN" http://127.0.0.1:9998/sse
```

Expected output (the session id changes every run):

```
event: endpoint
data: /messages/?session_id=2f0c9a77a1b34d0e9b6a1e9d4f3c8b21
```

`curl` stays connected because SSE is a long-lived stream — `--max-time` ends it. If you see the `event: endpoint` line, the transport is healthy.

To confirm the tools actually load, call the server with a real MCP client (the same SSE client the web UI uses):

```bash
.venv/bin/python - <<'PY'
import asyncio, os
from mcp import ClientSession
from mcp.client.sse import sse_client

headers = {"Authorization": f"Bearer {os.environ['MCP_AUTH_TOKEN']}"}

async def main():
    async with sse_client("http://127.0.0.1:9998/sse", headers=headers) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(f"{len(tools.tools)} tools:", ", ".join(t.name for t in tools.tools))
            print((await s.call_tool("list_namespaces", {})).content[0].text[:300])

asyncio.run(main())
PY
```

(Run this with `MCP_AUTH_TOKEN` exported in the same shell, or replace the `os.environ[...]` lookup with the literal token.)

A healthy server prints `22 tools: ...` followed by your namespace list.

**If the handshake works but the tool call returns an error**, the MCP server is fine and its Kubernetes credentials are not. Typical output:

```
Error executing tool list_namespaces: HTTPConnectionPool(host='localhost', port=6443):
Max retries exceeded ... Connection refused
```

That means the kubeconfig on the server points at an API server that is not reachable *from that machine* (for example a `localhost:6443` cluster that is not running, or a kubeconfig with client certs that were copied but whose API endpoint is firewalled). Fix it with `kubectl get ns` on the server before involving any clients — the MCP server loads its config once at startup via `load_kube_config()`.

### 5. Run as a systemd Service (recommended for production)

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
Environment=MCP_PORT=9998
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

Notes for a systemd deployment:

- `ExecStart` must point at the interpreter *inside* the venv (`.../.venv/bin/python`) and use an absolute `WorkingDirectory`; the unit does not inherit your shell's `PATH` or exports.
- The server does **not** read `.env` files, so every variable it needs (`PROMETHEUS_URL`, `KUBECONFIG`, …) must be an `Environment=` line. Leave out `KUBECONFIG` only if the service user's `~/.kube/config` resolves correctly — `%h` is **not** expanded inside `Environment=`, so write the literal path.
- A running instance holds the port: starting a second copy gives `ERROR: [Errno 98] error while attempting to bind on address ('0.0.0.0', 9998): address already in use`. Check with `ss -ltnp | grep 9998` and `systemctl status <unit>` before assuming the new process is serving.

### 6. (Optional) Put Behind nginx with TLS

For secure remote access, proxy the server behind nginx with HTTPS:

```nginx
server {
    listen 443 ssl;
    server_name mcp.yourcompany.com;

    ssl_certificate     /etc/letsencrypt/live/mcp.yourcompany.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.yourcompany.com/privkey.pem;

    location / {
        proxy_pass         http://127.0.0.1:9998;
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

### 7. Connect Users to the Central Server

Decide how users reach port 9998. The endpoint now supports bearer-token authentication, but the token is only as private as the channel that carries it — plain HTTP over a shared network can be sniffed — and any holder of the token gets `exec_in_pod` and `restart_deployment` as the server's kubeconfig identity.

**Option A — SSH tunnel per user (still the strongest).** Keep the server bound to `127.0.0.1` — set `Environment=MCP_HOST=127.0.0.1` in the systemd unit — and let each user forward it over their existing SSH access:

```bash
# On each user's machine — keep this running in its own terminal
ssh -N -L 9998:127.0.0.1:9998 user@central-node
```

The MCP URL is then their own machine:

```
http://127.0.0.1:9998/sse
```

If the tunnel is not up, the client fails with a connection-refused error, so a red status in Claude Code usually means "tunnel closed", not "server broken".

**Option B — direct access with a bearer token (no tunnel).** Bind to `MCP_HOST=0.0.0.0`, set `MCP_AUTH_TOKEN` to a long random value, and open 9998 only to the subnets that need it (`ufw allow from 10.0.0.0/8 to any port 9998 proto tcp`, or your cloud security group). Users connect to `http://central-node:9998/sse` and pass the token as a header.

For clients on the same host (the webapp), nothing needs copying: the generated `.mcp-auth-token` file in the repository root is read by both `server.py` and the webapp, and `MCP_AUTH_TOKEN` from the environment or `webapp/.env` overrides it. Remote users still need the value from the file. Distribute it through a password manager or secret store — never in the repo, chat, or `.mcp.json`; the token file itself is git-ignored. Rotate it by changing `MCP_AUTH_TOKEN` and restarting the unit; every client then needs the new value. Add TLS (nginx from the previous step, or `stunnel`/WireGuard) if traffic crosses any untrusted network, since a bearer token over plain HTTP is reusable by anyone who captures it.

### 8. Connect Claude Code (CLI) per User

Each user runs this on **their own machine** — Claude CLI talks to the central server over SSE, so nobody needs the repo, Python, or a kubeconfig locally:

```bash
# Verified against Claude Code 2.x; --scope user makes it available in every project
claude mcp add --transport sse kubernetes-mcp-server http://central-node:9998/sse \
  --header "Authorization: Bearer $MCP_AUTH_TOKEN" \
  --scope user
```

Drop the `--header` line for the SSH-tunnel model (Option A) if the server runs without a token, or keep both if you want a token on top of the tunnel. Use `http://127.0.0.1:9998/sse` as the URL when tunnelling.

Use `http://central-node:9998/sse` instead of `127.0.0.1` when going the direct-network route (Option B). Confirm the connection:

```bash
claude mcp list
```

A working line looks like:

```
kubernetes-mcp-server: http://127.0.0.1:9998/sse (SSE) - ✔ Connected
```

Then, inside `claude`, run `/mcp` to see the server and its tools, and ask a read-only question to test the whole path:

```
List the namespaces in the cluster, then run a cluster health summary.
```

`✔ Connected` with failing tool calls points at the server's Kubernetes access (step 4), not at the client config.

Other Claude Code commands:

```bash
claude mcp get kubernetes-mcp-server      # show URL and connection status
claude mcp remove kubernetes-mcp-server   # unregister
```

Scopes matter: Claude Code resolves `local` > `project` (`.mcp.json`) > `user`. If an older `local` entry for the same name exists — typically created by a previous `claude mcp add` run inside this repo — it silently wins and the new header is ignored, so `claude mcp list` keeps showing `✘ Failed to connect … 401` even though you just added `--header`. Remove the shadowing entry where the project directory is the working directory:

```bash
cd /path/to/kubernetes-mcp-server
claude mcp remove kubernetes-mcp-server --scope local
claude mcp list        # the --scope user entry with the header now takes effect
```

#### Claude Code via project file (alternative)

A repo-committed `.mcp.json` gives the same result for users who open the repository locally:

```json
{
  "mcpServers": {
    "kubernetes-mcp-server": {
      "type": "sse",
      "url": "http://127.0.0.1:9998/sse"
    }
  }
}
```

Only `sse` is supported by this server — it publishes the legacy SSE endpoint at `/sse` plus `/messages`, not streamable HTTP.

#### Cursor

Edit `~/.cursor/mcp.json`:
```json
{
  "mcpServers": {
    "self-healing-devops": {
      "type": "sse",
      "url": "http://127.0.0.1:9998/sse"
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
      "url": "http://127.0.0.1:9998/sse"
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
      "url": "http://127.0.0.1:9998/sse"
    }
  ]
}
```

#### Any other MCP SSE client

| Field | Value |
|-------|-------|
| `type` | `sse` |
| `url` | `http://<server-ip>:<port>/sse` (or `https://` if behind TLS proxy) |
| `transport` | SSE only; this server does not implement streamable HTTP |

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
- **SSE mode exposes Kubernetes access over the network.** Set `MCP_AUTH_TOKEN` to require a bearer token on every request, restrict the port with a firewall to trusted IPs, and add TLS before the traffic leaves a trusted network. Without `MCP_AUTH_TOKEN` the endpoint is completely open — bind it to `127.0.0.1` and tunnel in that case.
- **The bearer token is a shared secret, not per-user identity.** Every client that knows it can call every tool, and there is no audit trail of who did what. Rotate it when someone leaves, and revoke access at the network or reverse-proxy layer as well.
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
| MCP client cannot connect (SSE) | Wrong URL, port not open, or server in stdio mode | Verify `MCP_TRANSPORT=sse` is set, check the port with `curl -sN --max-time 3 http://mcp-server:9998/sse`, check firewall rules and that the SSH tunnel is up |
| Server exits immediately instead of listening | `MCP_TRANSPORT` is anything other than `sse` (e.g. `http`) | Use `MCP_TRANSPORT=sse`; the fallback branch runs stdio mode |
| `address already in use` on port 9998 | Another instance (often the systemd unit) is already bound | `ss -ltnp \| grep 9998`, then `systemctl status <unit>` and stop one of them |
| Client shows `✔ Connected` but every tool call errors | Server's Kubernetes credentials are broken | Run `kubectl get ns` as the service user on the server; fix `KUBECONFIG`/RBAC and restart the unit |
| Dashboard widgets stay on `checking…` / `connecting…` | A JavaScript error aborted `app.js` init, so `/api/health` was never called (the browser makes no request; check the console) | Hard-reload with Ctrl+Shift+R; scripts must stay after all markup in `index.html` |
| Client fails with `401 Unauthorized` | `MCP_AUTH_TOKEN` is set on the server but the client sends no/incorrect `Authorization` header | Add `--header "Authorization: Bearer <token>"` to `claude mcp add` (and set `MCP_AUTH_TOKEN` for the web UI) |
| `claude mcp list` still shows 401 after adding `--header` | A `local`-scope entry with the same name shadows the `user`-scope one (precedence `local` > `project` > `user`) | `cd` into the project dir and run `claude mcp remove kubernetes-mcp-server --scope local` |
| SSE connection drops after idle | Reverse proxy timeout | Set `proxy_read_timeout 3600s` in nginx; SSE requires a long-lived connection |
| `ModuleNotFoundError` | Dependencies not installed | Run `./setup.sh` again or `.venv/bin/pip install -r requirements.txt` |
| Tools not appearing in client | Server not approved | In Claude Code run `/mcp`; in Cursor check MCP settings; restart the client after config changes |
