"""GSVI (GPT-SoVITS-Inference) provider — the real one on this host.

Facts this file is built on (measured, not assumed):

* The service is GSVI, not `api_v2.py`: there is no `POST /tts` (405).
* Synthesis is the OpenAI-compatible `POST /v1/audio/speech` (`openaiLikeInfer`).
* A failure comes back as **HTTP 200** with a JSON error body such as
  `{"error":{"message":"请选择说话人",...}}` — so the status code alone proves nothing.
* The audio is returned with `content-type: audio/wav` even when `response_format=mp3`.

Only `/v1/audio/speech`, `/v1/models`, `/models/{version}` and `/version` are ever touched.
`/shutdown`, `/delete_model/*`, `/install_model` and `/upload` are deliberately absent from
this module: calling one would take the shared service down or mutate its model set.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from .base import TtsError, TtsProvider, TtsResult

DEFAULT_BASE_URL = "http://26.10.87.97:8000"
DEFAULT_MODEL = "GSVI-v4"
DEFAULT_VOICE = "卡提希娅_ZH"
DEFAULT_TEXT_LANG = "中文"
DEFAULT_EMOTION = "默认"

SPEECH_PATH = "/v1/audio/speech"
VERSION_PATH = "/version"

AUDIO_PREFIXES = ("audio/", "application/octet-stream")
ERROR_PREFIXES = (b'{"error"', b'{ "error"')


def _env(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip() or default


def _env_opt(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    return raw.strip() or None


def _is_audio_ctype(ctype: str) -> bool:
    return ctype.strip().lower().startswith(AUDIO_PREFIXES)


def _error_message(body: bytes) -> str | None:
    """Return the provider's own error text when `body` is an error envelope.

    This is the "200 but error" trap: GSVI reports failures with a 200 status, sometimes even
    with an audio content-type, so the body itself is the authority.
    """
    stripped = body.lstrip(b"\xef\xbb\xbf \t\r\n")
    looks_like_error = stripped.startswith(ERROR_PREFIXES) or b'"error"' in stripped[:64]
    if not looks_like_error:
        return None  # audio never reaches json.loads: a 1MB body is not worth decoding
    try:
        data = json.loads(stripped.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "GSVI 返回错误体（无法解析）"
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or "GSVI 返回错误")
    if error:
        return str(error)
    if "detail" in data:
        return str(data["detail"])
    return None


class GsviProvider(TtsProvider):
    name = "gsvi"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        voice: str | None = None,
        text_lang: str | None = None,
        emotion: str | None = None,
        app_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or _env("TTS_GSVI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.model = model or _env("TTS_GSVI_MODEL", DEFAULT_MODEL)
        self.voice = voice or _env("TTS_GSVI_VOICE", DEFAULT_VOICE)
        self.text_lang = text_lang or _env("TTS_GSVI_TEXT_LANG", DEFAULT_TEXT_LANG)
        self.emotion = emotion or _env("TTS_GSVI_EMOTION", DEFAULT_EMOTION)
        self.app_key = app_key if app_key is not None else _env_opt("TTS_GSVI_APP_KEY")
        # Tests inject an httpx.MockTransport: same client, no socket.
        self._transport = transport

    def _payload(self, text: str, voice: str, speed: float, fmt: str) -> dict[str, Any]:
        other: dict[str, Any] = {
            "text_lang": self.text_lang,
            "prompt_lang": "中文",
            "emotion": self.emotion,
        }
        if self.app_key:
            other["app_key"] = self.app_key
        return {
            "model": self.model,
            "input": text,
            "voice": voice,
            "response_format": fmt,
            "speed": speed,
            "other_params": other,
        }

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        fmt: str = "mp3",
        timeout: float = 120,
    ) -> TtsResult:
        used_voice = voice or self.voice
        url = f"{self.base_url}{SPEECH_PATH}"
        payload = self._payload(text, used_voice, speed, fmt)
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout), transport=self._transport
            ) as client:
                response = await client.post(url, json=payload)
        except httpx.TimeoutException as exc:
            raise TtsError(
                f"GSVI 请求超时（{timeout}s）：{url}",
                base_url=self.base_url,
            ) from exc
        except httpx.HTTPError as exc:
            raise TtsError(
                f"GSVI 连接失败：{url}（{type(exc).__name__}: {exc}）",
                base_url=self.base_url,
            ) from exc
        latency_ms = int(round((time.perf_counter() - started) * 1000))

        body = response.content
        ctype = response.headers.get("content-type", "")
        request_id = response.headers.get("x-request-id") or response.headers.get("x-tts-request-id")

        if response.status_code != 200:
            raise TtsError(
                f"GSVI 返回 HTTP {response.status_code}",
                raw=body[:200],
                base_url=self.base_url,
                status=response.status_code,
            )
        # The success gate: audio content-type AND no error envelope in the body. A 200 alone
        # is not success — see _error_message for the measured failure shape.
        if not _is_audio_ctype(ctype):
            detail = _error_message(body)
            raise TtsError(
                detail or f"GSVI 返回的 content-type 不是音频：{ctype!r}",
                raw=body[:200],
                base_url=self.base_url,
                status=response.status_code,
            )
        detail = _error_message(body)
        if detail is not None:
            raise TtsError(detail, raw=body[:200], base_url=self.base_url, status=response.status_code)
        if not body:
            raise TtsError("GSVI 返回了空音频", raw=b"", base_url=self.base_url, status=200)

        return TtsResult(
            audio=body,
            mime=ctype.split(";")[0].strip() or "application/octet-stream",
            provider=self.name,
            voice=used_voice,
            latency_ms=latency_ms,
            request_id=request_id,
        )

    async def health(self) -> dict[str, Any]:
        url = f"{self.base_url}{VERSION_PATH}"
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10.0), transport=self._transport
            ) as client:
                response = await client.get(url)
            data: Any = response.json()
            versions = data.get("support_versions") if isinstance(data, dict) else None
            return {
                "ok": response.status_code == 200,
                "base_url": self.base_url,
                "versions": list(versions or []),
                "status": response.status_code,
            }
        except Exception as exc:  # health never raises: an unreachable backend is data
            return {
                "ok": False,
                "base_url": self.base_url,
                "versions": [],
                "error": f"{type(exc).__name__}: {exc}",
            }

    def describe(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "stub": False,
            "base_url": self.base_url,
            "endpoint": SPEECH_PATH,
            "model": self.model,
            "voice": self.voice,
            "text_lang": self.text_lang,
            "emotion": self.emotion,
            "app_key_set": bool(self.app_key),
        }
