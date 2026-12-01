"""Runtime configuration for the KubePilot chat webapp.

Every value can be overridden with an environment variable or a line in
``webapp/.env``. Defaults match the local development setup: MCP server on
port 9998 and Ollama on 11434 with the gemma:2b model.
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def _load_dotenv(path: Path) -> None:
    """Tiny .env reader so the app has no hard dependency on python-dotenv."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(BASE_DIR / ".env")

HOST = os.getenv("WEBAPP_HOST", "0.0.0.0")
PORT = int(os.getenv("WEBAPP_PORT", "7381"))

# MCP server (SSE transport) exposed by ../server.py
MCP_SSE_URL = os.getenv("MCP_SSE_URL", "http://127.0.0.1:9998/sse")
MCP_TIMEOUT = float(os.getenv("MCP_TIMEOUT", "20"))
MCP_TOOL_TIMEOUT = float(os.getenv("MCP_TOOL_TIMEOUT", "90"))

# Local Ollama runtime
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma:2b")
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "300"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "4096"))
OLLAMA_TEMPERATURE = float(os.getenv("OLLAMA_TEMPERATURE", "0.2"))
# Bound generation: gemma:2b produces ~2 tokens/s on CPU and rambles without it.
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "350"))

# Provider selection
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openrouter" if os.getenv("OPENROUTER_API_KEY") else "ollama")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_URL = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "google/gemini-2.5-flash-lite")

# Agent behaviour
MAX_TOOL_ROUNDS = int(os.getenv("MAX_TOOL_ROUNDS", "3"))
# Full result size kept for the UI trace.
MAX_TOOL_RESULT_CHARS = int(os.getenv("MAX_TOOL_RESULT_CHARS", "6000"))
# Much smaller excerpt fed back to the model; prefill is the slow part on CPU.
MODEL_RESULT_CHARS = int(os.getenv("MODEL_RESULT_CHARS", "1600"))
HISTORY_TURNS = int(os.getenv("HISTORY_TURNS", "4"))
HISTORY_MESSAGE_CHARS = int(os.getenv("HISTORY_MESSAGE_CHARS", "800"))

# Chat history storage
DATA_DIR = Path(os.getenv("WEBAPP_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "history.db"

# Lightweight background watcher
WATCHER_ENABLED = os.getenv("WATCHER_ENABLED", "true").lower() in ("1", "true", "yes", "on")
WATCHER_INTERVAL_SECONDS = int(os.getenv("WATCHER_INTERVAL_SECONDS", "45"))
WATCHER_TIMEOUT = float(os.getenv("WATCHER_TIMEOUT", "20"))

# Google Chat alerting for newly detected unhealthy pods
GOOGLE_CHAT_WEBHOOK_URL = os.getenv(
    "GOOGLE_CHAT_WEBHOOK_URL",
    os.getenv("GOOGLE_CHAT_SPACE_URL", ""),
).strip()
GOOGLE_CHAT_TIMEOUT = float(os.getenv("GOOGLE_CHAT_TIMEOUT", "15"))
WATCHER_REASONS = {
    r.strip()
    for r in os.getenv(
        "WATCHER_REASONS",
        "CrashLoopBackOff,ImagePullBackOff,OOMKilled,ErrImagePull,"
        "CreateContainerError,CreateContainerConfigError,RunContainerError",
    ).split(",")
    if r.strip()
}
