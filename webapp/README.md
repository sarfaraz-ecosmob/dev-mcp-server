# KubePilot — AI chat for your Kubernetes MCP server

A small, self-contained chat webapp that talks to the Kubernetes MCP server in
the parent directory (`server.py`, SSE on `http://0.0.0.0:9998`) and answers
with a hosted OpenRouter model by default (`nvidia/nemotron-3.5-lightning:free`,
native tool calling) or a local Ollama model (`gemma:2b`) if you prefer.

Chats and the full tool trace of every answer are stored in SQLite under
`webapp/data/`.

## Features

- **Streaming chat UI** — dark, responsive interface with a live typing answer.
- **Action confirmations** — tools that change cluster state (`delete`, `scale`,
  `restart`, `apply`, `drain`, …) pause mid-answer and show an Approve/Deny card.
  Denied calls are never executed and the model is told so; unanswered approvals
  time out as a denial. The bundled MCP server's `restart_deployment` and
  `exec_in_pod` both match the default pattern, so they always ask first.
- **Voice input** — click the mic in the composer, ask your question out loud, and
  the transcript is sent automatically. Recording uses the browser's MediaRecorder
  and is transcribed by ElevenLabs Scribe on the server.
- **Read aloud** — every assistant answer has a speaker button that plays the
  answer through ElevenLabs text-to-speech. Voice and speed are picked in the
  voice settings popover; **speak as it streams** plays complete sentences while
  the answer is still being generated.
- **Follow-up suggestions** — every answer ends with up to three clickable
  prompts derived from the tools that ran (pod logs, restarts, namespace
  diagnosis) so the next question is one click away.
- **Model picker** — choose the model per answer from the top bar; the choice is
  remembered in the browser. OpenRouter fallbacks are listed too.
- **Namespace scope** — pick a namespace in the top bar and the agent uses it
  when a question does not name one. The current kubeconfig context is shown
  next to the composer.
- **Markdown export** — download any conversation, including its tool traces, as
  a Markdown file for a ticket or incident channel.
- **Visible request processing** — every answer shows a timeline of the MCP
  tools that were called, their arguments, latency and full (expandable) result,
  including errors.
- **Conversation history** — chats are persisted in SQLite, listed in a sidebar,
  and can be reopened, renamed by first message, or deleted. Reopened chats
  replay their tool traces.
- **Grounded answers** — the model must call a tool before talking about cluster
  state, so it does not invent pods or nodes.
- **Graceful degradation** — if the MCP server is down, the app says so and
  answers from general knowledge; if the model is unavailable, it points at the fix.
- **Tool inspector** — the *Tools* button lists all MCP tools with their schemas.
- **Background watcher** — a lightweight loop (every 45 s by default) runs
  `kubectl get pods -A` and records newly detected crash-looping, image-pull or
  OOM-killed containers, deduplicated by `namespace + pod + restartCount` so an
  ongoing crash is reported once. Results are available at `/api/watcher` and
  `/api/watcher/events`.
- **Google Chat alerts** — when a new unhealthy pod is detected, an RCA (reason,
  events, logs) is posted to the Google Chat webhook configured via
  `GOOGLE_CHAT_WEBHOOK_URL` (alias `GOOGLE_CHAT_SPACE_URL`). Leave unset to
  disable.
- **In-app alerts** — the same RCA is appended to a dedicated *Watcher alerts*
  conversation and a toast + badge notify you of new alerts while the page is
  open. The **Alerts** button opens an alert drawer with severity badges
  (critical / warning / info), an **Investigate** action that starts a scoped
  chat for that pod, and a **Mute 4h** action that silences a workload.
- **Cluster digest** — once a day (configurable) a health summary of pods and
  nodes is posted to Google Chat and stored in a *Cluster digest* conversation.
  **Run digest now** in the alerts drawer builds one on demand.

## Requirements

- Python 3.10+ (the repo's `venv` works, or make a fresh one)
- The MCP server running in SSE mode on port 9998
- Either an OpenRouter API key (free tier works) or a local Ollama install

## 1. Make sure the MCP server is running

From the repository root:

```bash
MCP_TRANSPORT=sse MCP_HOST=0.0.0.0 MCP_PORT=9998 .venv/bin/python server.py
```

Bearer auth needs no manual copying on the same host: `server.py` generates a
shared `.mcp-auth-token` file in the repository root (mode `600`, git-ignored)
when `MCP_AUTH_TOKEN` is unset, and the webapp reads that same file. If the
server is started with an explicit token, give the web UI the same value in
`webapp/.env` as `MCP_AUTH_TOKEN=...` (that always wins over the file):

```bash
MCP_TRANSPORT=sse MCP_HOST=0.0.0.0 MCP_PORT=9998 \
  MCP_AUTH_TOKEN="$MCP_AUTH_TOKEN" .venv/bin/python server.py
```

Confirm it answers (add `-H "Authorization: Bearer $MCP_AUTH_TOKEN"` when a token
is set, otherwise the server replies `401`):

```bash
curl -sN http://127.0.0.1:9998/sse   # prints an `event: endpoint` line
```

## 2. Choose a model provider

### OpenRouter (default)

Put your key in `webapp/.env`:

```bash
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-v1-...
OPENROUTER_MODEL=nvidia/nemotron-3.5-lightning:free
OPENROUTER_FALLBACK_MODELS=google/gemma-4-26b-a4b-it:free,baidu/ernie-5.5-flash-preview:free
```

The fallback list is tried in order when a free model returns `429`/`402`/`5xx`,
so rate limits do not take the app down. Any OpenRouter model that supports
tools works; paid models are a drop-in replacement.

### Local Ollama

```bash
LLM_PROVIDER=ollama
OLLAMA_MODEL=gemma:2b
```

`gemma:2b` has no native function calling, so the backend uses a text protocol
(see below). It is much slower and less reliable at tool routing than a hosted
model — keep questions narrow.

## 3. Start the webapp

```bash
cd webapp
./run.sh
```

`run.sh` creates `webapp/.venv` on first run and installs the dependencies.
Open <http://127.0.0.1:7381>.

Manual equivalent:

```bash
cd webapp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m app.main
```

## Configuration

Copy `.env.example` to `.env` and edit as needed; environment variables also work.

| Variable | Default | Meaning |
|----------|---------|---------|
| `WEBAPP_HOST` | `0.0.0.0` | Bind address for the webapp |
| `WEBAPP_PORT` | `7381` | Port for the webapp |
| `MCP_SSE_URL` | `http://127.0.0.1:9998/sse` | MCP server SSE endpoint |
| `LLM_PROVIDER` | `openrouter` if a key is set, else `ollama` | Model backend |
| `OPENROUTER_API_KEY` | — | OpenRouter key (free tier is fine) |
| `OPENROUTER_MODEL` | `nvidia/nemotron-3.5-lightning:free` | Default model |
| `OPENROUTER_FALLBACK_MODELS` | — | Comma-separated models tried on 402/429/5xx |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama base URL |
| `OLLAMA_MODEL` | `gemma:2b` | Local model used when `LLM_PROVIDER=ollama` |
| `MAX_TOOL_ROUNDS` | `3` | Max tool calls per user message |
| `MAX_TOOL_RESULT_CHARS` | `6000` | Tool output truncated to this size |
| `HISTORY_TURNS` | `4` | Prior messages sent to the model |
| `WEBAPP_DATA_DIR` | `webapp/data` | Where `history.db` lives |
| `WATCHER_ENABLED` | `true` | Enable the background pod watcher |
| `WATCHER_INTERVAL_SECONDS` | `45` | Seconds between watcher checks |
| `WATCHER_TIMEOUT` | `20` | Timeout for `kubectl get pods` |
| `ELEVENLABS_API_KEY` | — | ElevenLabs key; unset disables voice input/output |
| `ELEVENLABS_VOICE_ID` | `pNInz6obpgDQGcFmaJgB` | Default voice for read-aloud (Adam; free-plan safe) |
| `ELEVENLABS_VOICES` | built-in list | Voices offered in the UI as `Name=id` pairs |
| `ELEVENLABS_VOICE_SPEED` | `1.0` | Default speaking speed (0.7–1.2) |
| `MUTATING_TOOL_REGEX` | delete/scale/restart/… | Tool names that require approval |
| `TOOL_APPROVAL_TIMEOUT` | `180` | Seconds to wait for an approval before denying |
| `ALERT_CRITICAL_RESTARTS` | `5` | Restarts that escalate an alert to critical |
| `ALERT_MUTE_HOURS` | `4` | Default mute window from the alerts drawer |
| `DIGEST_ENABLED` | `true` | Enable the scheduled cluster digest |
| `DIGEST_INTERVAL_SECONDS` | `86400` | Seconds between digests |
| `ELEVENLABS_TTS_MODEL` | `eleven_turbo_v2_5` | ElevenLabs text-to-speech model |
| `ELEVENLABS_STT_MODEL` | `scribe_v1` | ElevenLabs speech-to-text model |
| `ELEVENLABS_OUTPUT_FORMAT` | `mp3_44100_128` | Audio format requested for read-aloud |
| `ELEVENLABS_TIMEOUT` | `60` | Timeout (seconds) for ElevenLabs calls |
| `GOOGLE_CHAT_WEBHOOK_URL` | — | Google Chat space webhook URL for RCA alerts (alias `GOOGLE_CHAT_SPACE_URL`) |
| `GOOGLE_CHAT_TIMEOUT` | `15` | Timeout for the Google Chat webhook POST |

## How the model calls tools

With `LLM_PROVIDER=openrouter` the app uses the provider's native function
calling: MCP tool schemas are passed as OpenAI-style `tools`, the model returns
`tool_calls`, the backend executes them through the MCP session and feeds the
results back until the model answers (up to `MAX_TOOL_ROUNDS` calls).

With `LLM_PROVIDER=ollama` and a model without function calling, the backend
teaches a compact text protocol instead:

```
TOOL: {"tool": "list_pods", "args": {"namespace": "default"}}
ANSWER: …
```

The parser also accepts fenced JSON and bare JSON objects, ignores trailing
prose, validates tool names and argument keys against the MCP schema, and retries
with a correction prompt if the model invents a tool. Every call, its duration
and its raw result are streamed to the UI and saved with the answer.

## API (used by the frontend)

| Method & path | Purpose |
|---------------|---------|
| `GET /api/health` | MCP + model status |
| `GET /api/tools` | Tool list with JSON schemas |
| `GET /api/models` | Models the picker can offer |
| `GET /api/cluster/info` | Current kubeconfig context and namespaces |
| `GET /api/conversations/{id}/export` | Conversation as a Markdown download |
| `POST /api/chat/confirm` | Approve or deny a pending mutating tool call |
| `GET /api/conversations` | Conversation list |
| `POST /api/conversations` | Create a conversation |
| `GET /api/conversations/{id}` | Conversation with messages and tool traces |
| `PATCH /api/conversations/{id}` | Rename |
| `DELETE /api/conversations/{id}` | Delete |
| `POST /api/chat` | NDJSON event stream: `meta`, `status`, `token`, `reset`, `step`, `confirm`, `final`, `error`, `done` |
| `POST /api/voice/transcribe` | Raw audio body → `{"text": "…"}` via ElevenLabs Scribe |
| `POST /api/voice/speak` | `{"text": "…"}` → MP3 audio via ElevenLabs TTS |
| `GET /api/watcher` | Watcher status and last check result |
| `GET /api/watcher/events` | Recorded watcher alerts with severity |
| `GET/POST/DELETE /api/watcher/mute` | List, add or remove workload alert mutes |
| `POST /api/digest/run` | Build and deliver a cluster digest now |
| `POST /api/watcher/check` | Run a watcher check now |
| `GET /api/watcher/conversation` | Get (or create) the dedicated watcher-alerts conversation |

## Notes

- Free OpenRouter models are rate limited; the fallback chain absorbs most of
  it, and `MAX_TOOL_ROUNDS` keeps a turn to a handful of model calls.
- The MCP server needs working kubeconfig access. If every tool returns
  `Max retries exceeded … :6443`, the cluster is unreachable — the UI shows that
  error inside the step timeline.
- `.env` holds your API key and is git-ignored; never commit it. `MCP_AUTH_TOKEN`
  is optional: leave it out and the webapp uses `.mcp-auth-token` from the
  repository root, written by `server.py` on first run.
- If `/api/health` reports `"mcp": {"connected": false, "error": "… 401 Unauthorized"}`
  and the MCP server journal logs `Rejected unauthenticated GET request to /sse`
  on every watcher poll, the server has `MCP_AUTH_TOKEN` set but the webapp does
  not. Add the same value to `webapp/.env` and restart the service — the token is
  read once at startup.
