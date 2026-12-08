"""ElevenLabs voice helpers: speech-to-text and text-to-speech.

The API key stays on the server; the browser only talks to the webapp's
``/api/voice/*`` routes. Both helpers use the same ``httpx`` client dependency
as the rest of the app, so no extra package is required.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from . import config

logger = logging.getLogger("kubepilot.voice")


class VoiceError(RuntimeError):
    """Raised when ElevenLabs rejects a request or is unreachable."""


# Free-plan-safe pre-made voices. Override with ELEVENLABS_VOICES="Name=id,...".
DEFAULT_VOICES: list[dict[str, str]] = [
    {"id": "pNInz6obpgDQGcFmaJgB", "name": "Adam"},
    {"id": "ErXwobaYiN019PkySvjV", "name": "Antoni"},
    {"id": "VR6AewLTigWG4xSOukaG", "name": "Arnold"},
    {"id": "EXAVITQu4vr4xnSDxMaL", "name": "Bella"},
    {"id": "onwK4e9ZLuTAKqWW03F9", "name": "Daniel"},
    {"id": "JBFqnCBsd6RMkjVDRZzb", "name": "George"},
]


def _parse_voices(raw: str) -> list[dict[str, str]]:
    voices: list[dict[str, str]] = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=" in chunk:
            name, voice_id = chunk.split("=", 1)
        else:
            name, voice_id = chunk, chunk
        name, voice_id = name.strip(), voice_id.strip()
        if voice_id:
            voices.append({"id": voice_id, "name": name or voice_id})
    return voices


def voices() -> list[dict[str, str]]:
    configured = _parse_voices(os.getenv("ELEVENLABS_VOICES", ""))
    return configured or DEFAULT_VOICES


def resolve_voice(voice_id: str | None) -> str:
    """Only allow voices the UI offers; fall back to the configured default."""
    candidates = {voice["id"] for voice in voices()}
    if voice_id and voice_id in candidates:
        return voice_id
    if config.ELEVENLABS_VOICE_ID in candidates:
        return config.ELEVENLABS_VOICE_ID
    return voices()[0]["id"] if voices() else config.ELEVENLABS_VOICE_ID


def enabled() -> bool:
    return bool(config.ELEVENLABS_API_KEY)


def status() -> dict[str, Any]:
    return {
        "available": enabled(),
        "stt": enabled(),
        "tts": enabled(),
        "voice_id": config.ELEVENLABS_VOICE_ID,
        "voices": voices() if enabled() else [],
        "speed": config.ELEVENLABS_VOICE_SPEED,
        "stt_model": config.ELEVENLABS_STT_MODEL,
        "tts_model": config.ELEVENLABS_TTS_MODEL,
    }


def _error_body(body: str) -> str:
    import json

    try:
        data = json.loads(body)
        if isinstance(data, dict):
            detail = data.get("detail")
            if isinstance(detail, dict) and detail.get("message"):
                return str(detail["message"])
            if detail:
                return str(detail)
            if data.get("message"):
                return str(data["message"])
    except (json.JSONDecodeError, TypeError):
        pass
    return body.strip()[:300] or "unknown error"


async def transcribe(audio: bytes, content_type: str) -> str:
    """Send recorded audio to ElevenLabs Scribe and return the transcript."""
    if not enabled():
        raise VoiceError("ELEVENLABS_API_KEY is not set.")
    if not audio:
        raise VoiceError("Empty audio recording.")

    headers = {"xi-api-key": config.ELEVENLABS_API_KEY}
    # Browsers send "audio/webm;codecs=opus"; the codec parameter confuses
    # multipart parsers, so forward only the media type with a matching suffix.
    media_type = (content_type or "audio/webm").split(";", 1)[0].strip().lower()
    extension = {
        "audio/webm": "webm",
        "audio/ogg": "ogg",
        "audio/mp4": "mp4",
        "audio/mpeg": "mp3",
        "audio/wav": "wav",
        "audio/x-wav": "wav",
    }.get(media_type, "webm")
    files = {"file": (f"recording.{extension}", audio, media_type)}
    data = {"model_id": config.ELEVENLABS_STT_MODEL}
    timeout = httpx.Timeout(config.ELEVENLABS_TIMEOUT, connect=15.0)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{config.ELEVENLABS_API_URL}/speech-to-text",
                headers=headers,
                files=files,
                data=data,
            )
    except httpx.ConnectError as exc:
        raise VoiceError("Cannot reach ElevenLabs. Check your network.") from exc
    except httpx.TimeoutException as exc:
        raise VoiceError("ElevenLabs speech-to-text timed out.") from exc

    if response.status_code >= 400:
        raise VoiceError(
            f"ElevenLabs transcription failed (HTTP {response.status_code}): "
            f"{_error_body(response.text)}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise VoiceError("ElevenLabs returned an unreadable transcription.") from exc

    return str(payload.get("text") or "").strip()


async def synthesize(
    text: str, voice_id: str | None = None, speed: float | None = None
) -> bytes:
    """Render ``text`` to MP3 bytes with the requested ElevenLabs voice."""
    if not enabled():
        raise VoiceError("ELEVENLABS_API_KEY is not set.")
    cleaned = (text or "").strip()
    if not cleaned:
        raise VoiceError("Nothing to speak.")
    if len(cleaned) > config.ELEVENLABS_MAX_CHARS:
        cleaned = cleaned[: config.ELEVENLABS_MAX_CHARS].rsplit(" ", 1)[0] + "…"

    selected = resolve_voice(voice_id)
    headers = {
        "xi-api-key": config.ELEVENLABS_API_KEY,
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "text": cleaned,
        "model_id": config.ELEVENLABS_TTS_MODEL,
    }
    if speed is not None:
        # ElevenLabs accepts 0.7–1.2; clamp so an odd UI value cannot 422.
        clamped = min(max(float(speed), 0.7), 1.2)
        if abs(clamped - 1.0) > 0.01:
            payload["voice_settings"] = {"speed": round(clamped, 2)}

    params = {"output_format": config.ELEVENLABS_OUTPUT_FORMAT}
    timeout = httpx.Timeout(config.ELEVENLABS_TIMEOUT, connect=15.0)

    async def _call(body: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(
                f"{config.ELEVENLABS_API_URL}/text-to-speech/{selected}",
                headers=headers,
                params=params,
                json=body,
            )

    try:
        response = await _call(payload)
        if response.status_code in (400, 422) and "voice_settings" in payload:
            # Some models reject voice_settings; retry at the default speed.
            logger.info("Retrying TTS without speed settings: %s", response.text[:160])
            payload.pop("voice_settings", None)
            response = await _call(payload)
    except httpx.ConnectError as exc:
        raise VoiceError("Cannot reach ElevenLabs. Check your network.") from exc
    except httpx.TimeoutException as exc:
        raise VoiceError("ElevenLabs text-to-speech timed out.") from exc

    if response.status_code >= 400:
        raise VoiceError(
            f"ElevenLabs speech synthesis failed (HTTP {response.status_code}): "
            f"{_error_body(response.text)}"
        )

    return response.content
