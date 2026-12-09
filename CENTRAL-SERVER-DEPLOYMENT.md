# Central Server Deployment & Testing Guide

Run the Kubernetes MCP server once on a central Linux server, then let every user connect to it from their own laptop with the Claude CLI (or any other SSE-capable MCP client). No user needs the repository, Python, or a kubeconfig locally.

This guide is the step-by-step version of [README.md](README.md#option-2--remote--dedicated-server-ssehttp-transport) "Option 2", with the exact commands and expected output to verify each stage.

---

## Architecture

```
  User laptop                          Central server
  ┌───────────────────────┐            ┌──────────────────────────────────────┐
  │ Claude CLI            │  SSE/HTTP  │ kubernetes-mcp-server (SSE, :9998)   │
  │ http://127.0.0.1:9998 │ ─────────► │ kubectl → Kubernetes API             │
  │   (via SSH tunnel)    │            │ (kubeconfig or in-cluster SA)        │
  └───────────────────────┘            └──────────────────────────────────────┘
```

The server is a single process. Each client opens its own SSE session against `/sse` and posts requests to `/messages`; sessions are independent, so any number of users can connect at once.

---

## Server-Side Setup

### 1. Check prerequisites

```bash
python3 --version          # must be 3.10 or newer
kubectl config current-context
kubectl auth can-i list pods -n default
kubectl auth can-i get pods/log -n default
kubectl auth can-i list nodes
kubectl auth can-i list namespaces
```

All `auth can-i` checks must return `yes`, run as the same user that will run the service. For production, use a namespace-scoped Role/RoleBinding instead of `cluster-admin`.

### 2. Install

```bash
git clone <repo-url> devops-mcp-server
cd devops-mcp-server
chmod +x setup.sh
./setup.sh
```

`setup.sh` creates a `.venv` virtualenv. If this checkout already has a `venv/` directory (as the bundled `kubernetes-mcp-server.service` assumes), use that path instead — check with:

```bash
ls -d .venv venv
```

The rest of this guide writes `.venv`; substitute `venv` if that is what you have.

### 3. Create the bearer token

Every SSE request is gated by a shared bearer token when `MCP_AUTH_TOKEN` is set. Generate it once on the server and keep it in a password manager (or your secret store) — users will need it:

```bash
openssl rand -hex 32
```

Leaving `MCP_AUTH_TOKEN` unset makes the endpoint completely open; that is only acceptable while the server is bound to loopback.

### 4. Smoke-test over stdio (no networking yet)

```bash
MCP_TRANSPORT=stdio .venv/bin/python server.py
```

Expected: a `Starting MCP server in stdio mode` log line, then the process waits for JSON-RPC on stdin. `Ctrl+C` to stop. If this fails, fix it here before touching ports or clients.

### 5. Start SSE mode on loopback

Binding to `127.0.0.1` first proves the transport works without exposing cluster access to the network.

```bash
TOKEN='paste-the-generated-token-here'

MCP_TRANSPORT=sse \
MCP_HOST=127.0.0.1 \
MCP_PORT=9998 \
MCP_AUTH_TOKEN="$TOKEN" \
LOG_LEVEL=INFO \
  .venv/bin/python server.py
```

Expected log:

```
INFO devops-mcp Loaded local Kubernetes configuration
INFO devops-mcp SSE bearer-token authentication enabled
INFO devops-mcp Starting MCP server in SSE mode on 127.0.0.1:9998
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:9998 (Press CTRL+C to quit)
```

Without `MCP_AUTH_TOKEN` the second line is `MCP_AUTH_TOKEN is not set - the SSE endpoint accepts unauthenticated clients` instead, and anyone who can reach the port can use every tool.

> Only the literal value `sse` enables SSE. Any other value (`http`, `streamable-http`, a typo) **silently falls back to stdio**, so the process exits instead of listening. Always confirm with step 6.

### 6. Verify the endpoint and the token gate

In a second terminal on the server:

```bash
# Is anything listening?
ss -ltnp | grep 9998

# No token: the gate must reject it
curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 http://127.0.0.1:9998/sse
# → 401

# Wrong token: also rejected
curl -s -o /dev/null -w '%{http_code}\n' --max-time 3 -H 'Authorization: Bearer wrong' http://127.0.0.1:9998/sse
# → 401

# Correct token: SSE handshake
curl -sN --max-time 3 -H "Authorization: Bearer $TOKEN" http://127.0.0.1:9998/sse
```

A 401 response body is:

```json
{"error":"unauthorized","detail":"Send 'Authorization: Bearer <token>'."}
```

The server log records each rejection with the client IP:

```
WARNING devops-mcp Rejected unauthenticated GET request to /sse from 10.0.0.24
```

Expected handshake output (session id changes every run):

```
event: endpoint
data: /messages/?session_id=2f0c9a77a1b34d0e9b6a1e9d4f3c8b21
```

`curl` stays connected because SSE is a long-lived stream; `--max-time` closes it. Seeing the `event: endpoint` line means the transport is healthy.

### 7. Verify the tools load

Same virtualenv, a real MCP client (the one the bundled web UI uses). Forgetting the header here fails the same way a misconfigured user would:

```bash
MCP_AUTH_TOKEN="$TOKEN" .venv/bin/python - <<'PY'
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

Healthy output starts with `22 tools: ...` followed by your namespace list.

**Handshake works but the tool call errors?** The MCP server is fine and its Kubernetes credentials are not:

```
Error executing tool list_namespaces: HTTPConnectionPool(host='localhost', port=6443):
Max retries exceeded ... Connection refused
```

That means the kubeconfig on the server points at an API server that is unreachable *from that machine* (e.g. a `localhost:6443` cluster that is not running, or a firewalled endpoint). Fix it with `kubectl get ns` before involving clients — the server loads its kubeconfig once at startup via `load_kube_config()`.

### 8. Run as a systemd service

```bash
sudo tee /etc/systemd/system/devops-mcp.service > /dev/null <<EOF
[Unit]
Description=DevOps MCP Server
After=network.target

[Service]
Type=simple
User=youruser
Group=youruser
WorkingDirectory=/home/youruser/devops-mcp-server
ExecStart=/home/youruser/devops-mcp-server/.venv/bin/python server.py
Restart=on-failure
RestartSec=5

Environment=MCP_TRANSPORT=sse
Environment=MCP_HOST=127.0.0.1
Environment=MCP_PORT=9998
Environment=MCP_AUTH_TOKEN=replace-with-the-generated-token
Environment=LOG_LEVEL=INFO
Environment=KUBECONFIG=/home/youruser/.kube/config
# Environment=PROMETHEUS_URL=http://prometheus.monitoring.svc:9090

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now devops-mcp
sudo systemctl status devops-mcp
journalctl -u devops-mcp -f
```

Notes:

- Any user who can run `systemctl show devops-mcp` (or read the unit file) can read `Environment=MCP_AUTH_TOKEN`. Prefer `EnvironmentFile=/etc/devops-mcp.env` with `chmod 600` ownership by root, and keep that file out of the repo.
- `ExecStart` must point at the interpreter *inside* the venv, with an absolute `WorkingDirectory`; the unit does not inherit your shell `PATH` or exports.
- The server never reads `.env` files. Every variable (`KUBECONFIG`, `PROMETHEUS_URL`, …) needs an `Environment=` line, and `%h` is **not** expanded there — write literal paths.
- `MCP_HOST=127.0.0.1` is deliberate: it forces the SSH-tunnel access model ("User Access", Option A). Switch to `0.0.0.0` only for the direct-network model (Option B).
- Starting a second copy gives `ERROR: [Errno 98] error while attempting to bind on address ('0.0.0.0', 9998): address already in use` — that is a duplicate instance, not a crash. Check `ss -ltnp | grep 9998` and `systemctl status devops-mcp`.

---

## User Access

Pick one model for how laptops reach port 9998.

### Option A — SSH tunnel (strongest, no token sharing over the network)

Set `MCP_HOST=127.0.0.1` in the unit and let each user forward the port over their existing SSH access. The token still applies if configured, but it never crosses the network unencrypted.

On each user's machine, in its own terminal:

```bash
ssh -N -L 9998:127.0.0.1:9998 user@central-node
```

Their MCP URL is then `http://127.0.0.1:9998/sse`. If the tunnel is down, Claude reports a connection error — a red status usually means "tunnel closed", not "server broken".

Tip: add this to `~/.ssh/config` so users just run `ssh -N mcp-tunnel`:

```
Host mcp-tunnel
    HostName central-node
    User youruser
    LocalForward 9998 127.0.0.1:9998
```

### Option B — direct network access with the bearer token (no tunnel)

- Set `MCP_HOST=0.0.0.0` and `MCP_AUTH_TOKEN=<token>` in the unit, then restart.
- Restrict the port to networks that need it:
  ```bash
  sudo ufw allow from 10.0.0.0/8 to any port 9998 proto tcp
  ```
  or use the equivalent cloud security group.
- Users connect to `http://central-node:9998/sse` with `Authorization: Bearer <token>`.

The token is a shared secret: distribute it via a password manager or secret store, never in the repo or chat, and rotate it (change `MCP_AUTH_TOKEN`, restart, redistribute) when someone leaves. Everyone holding it can call every tool, including `exec_in_pod` and `restart_deployment`.

Add TLS before the traffic crosses an untrusted network — a bearer token over plain HTTP is reusable by anyone who captures it. Simplest options: nginx as in `README.md` (`proxy_buffering off;`, `proxy_read_timeout 3600s;`, `proxy_pass http://127.0.0.1:9998;`), or a WireGuard tunnel between laptop and server.

---

## Client-Side Setup (Claude CLI)

Each user runs this on their own laptop:

```bash
# direct route (Option B): token header required
claude mcp add --transport sse kubernetes-mcp-server http://central-node:9998/sse \
  --header "Authorization: Bearer <token>" \
  --scope user

# tunnel route (Option A): same header if the server enforces a token, URL on loopback
# claude mcp add --transport sse kubernetes-mcp-server http://127.0.0.1:9998/sse \
#   --header "Authorization: Bearer <token>" --scope user
```

Quote the header so the shell keeps it as one argument, and do not put the token in a shell history you share — `<token>` above is a placeholder.

Verify:

```bash
claude mcp list
```

Expected line:

```
kubernetes-mcp-server: http://127.0.0.1:9998/sse (SSE) - ✔ Connected
```

Then inside `claude`:

1. Run `/mcp` — the server and its 22 tools should be listed.
2. Ask a read-only question to test the whole path:
   ```
   List the namespaces in the cluster, then run a cluster health summary.
   ```

Useful commands:

```bash
claude mcp get kubernetes-mcp-server      # URL and connection status
claude mcp remove kubernetes-mcp-server   # unregister
```

A wrong or missing token shows up as a failed connection, and the server log gets a `Rejected unauthenticated ... from <client-ip>` line — that is the fastest way to tell an auth problem from a network problem.

Scopes matter: Claude Code resolves `local` > `project` (`.mcp.json`) > `user`. If an older `local` entry with the same name exists — typically from an earlier `claude mcp add` run inside the repo folder — it shadows the `user` entry and its missing header makes the connection fail with `401` no matter how often you re-add the header. Remove the shadowing entry from the project directory:

```bash
cd /path/to/kubernetes-mcp-server
claude mcp remove kubernetes-mcp-server --scope local
claude mcp list
```

### Alternative: project `.mcp.json`

For users who have the repository checked out, commit or create:

```json
{
  "mcpServers": {
    "kubernetes-mcp-server": {
      "type": "sse",
      "url": "http://127.0.0.1:9998/sse",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

`type` must be `sse`. This server publishes the legacy SSE endpoint (`/sse` + `/messages`), not streamable HTTP, so `--transport http` will not work.

---

## Rollout Checklist

- [ ] `kubectl get ns` succeeds as the service user
- [ ] `MCP_AUTH_TOKEN` set in the unit (or `EnvironmentFile`) and stored in the team secret store
- [ ] `curl` without a token returns `401`; with the token it emits `event: endpoint`
- [ ] Client snippet prints `22 tools: ...` **and** real namespace output
- [ ] `systemctl status devops-mcp` is `active (running)`; `Restart=on-failure` set
- [ ] Port 9998 not reachable from untrusted networks (`nmap`/`nc -vz` from outside)
- [ ] Tunnel documented for users; `claude mcp list` shows `✔ Connected`
- [ ] `/mcp` inside Claude lists tools; a namespace query returns data
- [ ] RBAC scoped to required namespaces; `exec_in_pod` disabled (`MCP_ENABLE_POD_EXEC=false`) if unused

---

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Client fails with `401 Unauthorized` | `MCP_AUTH_TOKEN` set on the server, but the client sends no/incorrect bearer header | Re-run `claude mcp add` with `--header "Authorization: Bearer <token>"`; for the web UI set `MCP_AUTH_TOKEN` in its env |
| `claude mcp list` keeps showing `401` after adding `--header` | A `local`-scope entry with the same name shadows the `user`-scope one | From the project dir: `claude mcp remove kubernetes-mcp-server --scope local`, then re-check `claude mcp list` |
| `curl` with the token still returns 401 | Token mismatch — stray whitespace, quotes, or a rotated value | Compare with `systemctl show devops-mcp -p Environment`, restart after changes |
| Server exits immediately instead of listening | `MCP_TRANSPORT` is not exactly `sse` | Use `MCP_TRANSPORT=sse`; the other branch runs stdio |
| `address already in use` on 9998 | Another instance is bound (often the systemd unit) | `ss -ltnp \| grep 9998`, then `systemctl status` and stop one |
| `curl` gets no `event: endpoint` | Server in stdio mode, wrong port, or bound elsewhere | Check the startup log and `ss -ltnp` |
| Client cannot connect from a laptop | Port firewalled or tunnel closed | Confirm tunnel, then `curl` the URL from the laptop |
| Claude shows `✔ Connected` but every tool errors | Server's Kubernetes credentials are broken | `kubectl get ns` as the service user; fix `KUBECONFIG`/RBAC; restart the unit |
| `Forbidden` (403) in tool results | Missing RBAC | Add the read verbs/namespaces to the Role |
| SSE drops after idle | Reverse proxy timeout | `proxy_read_timeout 3600s; proxy_buffering off;` |
| `ModuleNotFoundError` at startup | Dependencies missing in the venv | `./setup.sh` or `.venv/bin/pip install -r requirements.txt` |
| `PROMETHEUS_URL is not configured` | Prometheus tools used without config | Set `PROMETHEUS_URL` in `Environment=` and restart |

---

## Security Notes

- **Bearer token is the only authentication.** `MCP_AUTH_TOKEN` gates `/sse` and `/messages`. When it is unset, SSE mode generates `<repo>/.mcp-auth-token` (mode `600`, git-ignored) and logs the path, so co-located clients — the webapp reads the same file — work without copying the secret; set `MCP_TOKEN_FILE` to relocate it, or `MCP_AUTH_TOKEN` to override it entirely. The endpoint is only fully open if the file cannot be created. The token is shared, not per-user: no per-identity audit trail, so rotate it when someone leaves and combine it with network restrictions (and TLS) rather than relying on it alone.
- **Bound the exposure anyway.** Even with a token, prefer `MCP_HOST=127.0.0.1` + SSH tunnel, or a firewall allowlist, or nginx with TLS. A bearer token sent over plain HTTP can be replayed by anyone who captures it.
- `restart_deployment` patches deployments and `exec_in_pod` runs commands in containers (allowlisted binaries only, no shell). Set `MCP_ENABLE_POD_EXEC=false` to disable exec, and scope RBAC so `deployments/patch` is absent where restarts must not happen.
- Do not run the service as a personal admin account with a `cluster-admin` kubeconfig; use a dedicated service user with a namespace-scoped Role.
- Pod logs surfaced by the tools may contain secrets or personal data — review before sending production clusters through an AI client.
- Keep dependencies pinned (`requirements.txt`) and run the service behind a firewall you control.

---

## Verified Reference Run

The steps above were executed against a checkout of this repository:

- `MCP_TRANSPORT=sse MCP_HOST=127.0.0.1 MCP_PORT=9998` started and logged `Starting MCP server in SSE mode on 127.0.0.1:9998`.
- `curl -sN --max-time 3 http://127.0.0.1:9998/sse` returned `event: endpoint` with a `/messages/?session_id=...` payload.
- The `sse_client` snippet listed **22 tools**.
- `claude mcp add --transport sse <name> http://127.0.0.1:9998/sse` was accepted and `claude mcp list` reported `✔ Connected` for the endpoint.

With `MCP_AUTH_TOKEN=s3cret-test` on port 9997:

- `GET /sse` without a header → `401 {"error":"unauthorized",...}`; with `Bearer wrong` → `401`; `Authorization: Basic …` → `401`; `POST /messages/` without a header → `401`.
- With `Authorization: Bearer s3cret-test` → `event: endpoint`, and the `sse_client` snippet listed **22 tools**.
- The same client without the header was rejected.
- `claude mcp add --transport sse … --header "Authorization: Bearer s3cret-test"` → `claude mcp list` reported `✔ Connected`.

Against a live cluster, with the token set on the systemd unit and the service restarted:

- Tool calls over authenticated SSE returned real data: `list_namespaces` (14 namespaces), `cluster_health_summary` (5 nodes, 65 Running pods), `list_nodes`, `get_crashlooping_pods` (3 containers), `get_pvc_status` (2 bound PVCs).
- `claude -p "…use list_namespaces…"` through the CLI produced the correct namespace list, so the full path server → token → tool → cluster works.
- Rejected clients appear in the journal as `WARNING devops-mcp Rejected unauthenticated GET request to /sse from <ip>` next to `"GET /sse HTTP/1.1" 401 Unauthorized`.

Not covered by that run: the SSH tunnel from a separate machine, TLS termination, and an unreachable/timing-out cluster (see the troubleshooting row for `✔ Connected` with failing tools).
