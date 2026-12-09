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
    """Tiny .env reader — strips inline comments and surrounding quotes."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        # Strip inline comment: a space/tab followed by # is treated as comment start
        value = value.split(" #")[0].split("\t#")[0]
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


_load_dotenv(BASE_DIR / ".env")

HOST = os.getenv("WEBAPP_HOST", "0.0.0.0")
PORT = int(os.getenv("WEBAPP_PORT", "7381"))

# MCP server (SSE transport) exposed by ../server.py
MCP_SSE_URL = os.getenv("MCP_SSE_URL", "http://127.0.0.1:9998/sse")
# Bearer token for the MCP server. `MCP_AUTH_TOKEN` (env or .env) wins; otherwise
# the token file written by server.py in the repository root is used, so a fresh
# checkout connects without copying the secret into two places.
MCP_TOKEN_FILE = Path(
    os.getenv("MCP_TOKEN_FILE", str(BASE_DIR.parent / ".mcp-auth-token"))
)


def mcp_token() -> str:
    """Return the bearer token to send: environment/.env first, then the token file."""
    env_token = os.getenv("MCP_AUTH_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        if MCP_TOKEN_FILE.is_file():
            return MCP_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return ""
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

# Tool approvals: tools whose name matches this pattern are paused for an
# explicit approve/deny from the user before they run.
MUTATING_TOOL_REGEX = os.getenv(
    "MUTATING_TOOL_REGEX",
    r"delete|apply|patch|scale|restart|rollout|drain|cordon|uncordon|evict|"
    r"remove|create|update|edit|exec|kill|terminate|suspend|resume",
)
TOOL_APPROVAL_TIMEOUT = float(os.getenv("TOOL_APPROVAL_TIMEOUT", "180"))

# ElevenLabs voice (speech-to-text + text-to-speech)
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "").strip()
ELEVENLABS_API_URL = os.getenv("ELEVENLABS_API_URL", "https://api.elevenlabs.io/v1").rstrip("/")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "pNInz6obpgDQGcFmaJgB")
ELEVENLABS_TTS_MODEL = os.getenv("ELEVENLABS_TTS_MODEL", "eleven_turbo_v2_5")
ELEVENLABS_STT_MODEL = os.getenv("ELEVENLABS_STT_MODEL", "scribe_v1")
ELEVENLABS_OUTPUT_FORMAT = os.getenv("ELEVENLABS_OUTPUT_FORMAT", "mp3_44100_128")
ELEVENLABS_TIMEOUT = float(os.getenv("ELEVENLABS_TIMEOUT", "60"))
# ElevenLabs caps a single TTS request; keep a margin below it.
ELEVENLABS_MAX_CHARS = int(os.getenv("ELEVENLABS_MAX_CHARS", "4500"))
# Hard cap for an uploaded recording (browser enforces a shorter limit).
VOICE_MAX_UPLOAD_BYTES = int(os.getenv("VOICE_MAX_UPLOAD_BYTES", str(15 * 1024 * 1024)))
# Speak-aloud choices exposed to the UI: "Name=voice_id" pairs.
ELEVENLABS_VOICE_SPEED = float(os.getenv("ELEVENLABS_VOICE_SPEED", "1.0"))

# Default mute window when a watcher alert is muted from the UI.
ALERT_MUTE_HOURS = float(os.getenv("ALERT_MUTE_HOURS", "4"))
# Escalate a repeated crash to critical after this many restarts.
ALERT_CRITICAL_RESTARTS = int(os.getenv("ALERT_CRITICAL_RESTARTS", "5"))

# Lightweight background watcher
WATCHER_ENABLED = os.getenv("WATCHER_ENABLED", "true").lower() in ("1", "true", "yes", "on")
WATCHER_INTERVAL_SECONDS = int(os.getenv("WATCHER_INTERVAL_SECONDS", "45"))
WATCHER_TIMEOUT = float(os.getenv("WATCHER_TIMEOUT", "20"))

# Node health monitoring (feature #3)
NODE_WATCHER_ENABLED = os.getenv("NODE_WATCHER_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# PVC alert monitoring (feature #4)
PVC_WATCHER_ENABLED = os.getenv("PVC_WATCHER_ENABLED", "true").lower() in ("1", "true", "yes", "on")
PVC_ALERT_PHASES = {
    p.strip()
    for p in os.getenv("PVC_ALERT_PHASES", "Pending,Lost").split(",")
    if p.strip()
}

# Google Chat alerting for newly detected unhealthy pods
GOOGLE_CHAT_WEBHOOK_URL = os.getenv(
    "GOOGLE_CHAT_WEBHOOK_URL",
    os.getenv("GOOGLE_CHAT_SPACE_URL", ""),
).strip()
GOOGLE_CHAT_TIMEOUT = float(os.getenv("GOOGLE_CHAT_TIMEOUT", "15"))

# Scheduled cluster digest posted to Google Chat (and the digest conversation)
DIGEST_ENABLED = os.getenv("DIGEST_ENABLED", "true").lower() in ("1", "true", "yes", "on")
DIGEST_INTERVAL_SECONDS = int(os.getenv("DIGEST_INTERVAL_SECONDS", "86400"))
# Optional fixed time-of-day for the digest, e.g. "09:00". If set, the digest
# fires at that local time each day regardless of when the service started.
# Leave blank to use the interval-based schedule (legacy behaviour).
DIGEST_TIME = os.getenv("DIGEST_TIME", "").strip()

# Deployment rollout tracking (feature #11)
ROLLOUT_TRACKING_ENABLED = os.getenv("ROLLOUT_TRACKING_ENABLED", "true").lower() in ("1", "true", "yes", "on")
# Seconds to wait after restart_deployment before checking rollout status.
ROLLOUT_CHECK_DELAY = int(os.getenv("ROLLOUT_CHECK_DELAY", "120"))
# Total seconds to keep retrying before giving up.
ROLLOUT_CHECK_TIMEOUT = int(os.getenv("ROLLOUT_CHECK_TIMEOUT", "600"))

# Multi-cluster support (feature #15)
# Comma-separated list of kubectl context names to monitor.
# Leave blank to use the current default context only.
KUBECONFIG_CONTEXTS_RAW = os.getenv("KUBECONFIG_CONTEXTS", "").strip()
KUBECONFIG_CONTEXTS: list[str] = (
    [c.strip() for c in KUBECONFIG_CONTEXTS_RAW.split(",") if c.strip()]
    if KUBECONFIG_CONTEXTS_RAW
    else []
)

# Chat history archiving — conversations older than this are auto-archived on startup.
ARCHIVE_AFTER_DAYS = int(os.getenv("ARCHIVE_AFTER_DAYS", "15"))

WATCHER_REASONS = {
    r.strip()
    for r in os.getenv(
        "WATCHER_REASONS",
        "CrashLoopBackOff,ImagePullBackOff,OOMKilled,ErrImagePull,"
        "CreateContainerError,CreateContainerConfigError,RunContainerError",
    ).split(",")
    if r.strip()
}
