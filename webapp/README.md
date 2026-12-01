# KubePilot — AI chat for your Kubernetes MCP server

A small, self-contained chat webapp that talks to the Kubernetes MCP server in
the parent directory (`server.py`, SSE on `http://0.0.0.0:9998`) and answers
with a hosted OpenRouter model by default (`nvidia/nemotron-3.5-lightning:free`,
native tool calling) or a local Ollama model (`gemma:2b`) if you prefer.

Chats and the full tool trace of every answer are stored in SQLite under
`webapp/data/`.

## Features

- **Streaming chat UI** — dark, responsive interface with a live typing answer.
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

## Requirements

- Python 3.10+ (the repo's `venv` works, or make a fresh one)
- The MCP server running in SSE mode on port 9998
- Either an OpenRouter API key (free tier works) or a local Ollama install

## 1. Make sure the MCP server is running

From the repository root:

```bash
MCP_TRANSPORT=sse MCP_HOST=0.0.0.0 MCP_PORT=9998 .venv/bin/python server.py
```

Confirm it answers:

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
| `GET /api/conversations` | Conversation list |
| `POST /api/conversations` | Create a conversation |
| `GET /api/conversations/{id}` | Conversation with messages and tool traces |
| `PATCH /api/conversations/{id}` | Rename |
| `DELETE /api/conversations/{id}` | Delete |
| `POST /api/chat` | NDJSON event stream: `meta`, `status`, `token`, `reset`, `step`, `final`, `error`, `done` |

## Notes

- Free OpenRouter models are rate limited; the fallback chain absorbs most of
  it, and `MAX_TOOL_ROUNDS` keeps a turn to a handful of model calls.
- The MCP server needs working kubeconfig access. If every tool returns
  `Max retries exceeded … :6443`, the cluster is unreachable — the UI shows that
  error inside the step timeline.
- `.env` holds your API key and is git-ignored; never commit it.
