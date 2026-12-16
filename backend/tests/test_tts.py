from __future__ import annotations

import asyncio
import io
import json
import wave

import httpx
import pytest

from plugins.voice.engine.tts import (
    GsviProvider,
    QwenStubProvider,
    TtsError,
    TtsProvider,
    TtsResult,
    get_tts_provider,
    list_providers,
)

BASE = "http://gsvi.test:8000"
AUDIO = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 5000  # ID3-tagged mp3-ish blob


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_tts_env(monkeypatch):
    """No ambient TTS_* env may leak into a test (the real .env points at a live service)."""
    for name in (
        "TTS_PROVIDER",
        "TTS_GSVI_BASE_URL",
        "TTS_GSVI_MODEL",
        "TTS_GSVI_VOICE",
        "TTS_GSVI_TEXT_LANG",
        "TTS_GSVI_EMOTION",
        "TTS_GSVI_APP_KEY",
        "TTS_QWEN_STUB_FORBIDDEN",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch):
    """Hard proof that this module never reaches the network: a client without an injected
    transport raises instead of connecting. Every GSVI test passes an httpx.MockTransport."""
    original = httpx.AsyncClient.__init__

    def guarded(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            raise AssertionError("测试不得访问网络：必须注入 httpx.MockTransport")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", guarded)


def gsvi(handler, **kwargs) -> GsviProvider:
    return GsviProvider(base_url=BASE, transport=httpx.MockTransport(handler), **kwargs)


def audio_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "audio/wav", "x-request-id": "req-abc"},
        content=AUDIO,
    )


# --- GSVI: the happy path -------------------------------------------------------------


def test_200_audio_returns_a_measured_result():
    captured = {}

    def handler(request: httpx.Request):
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return audio_response(request)

    result = run(gsvi(handler).synthesize("您好，我是一段外呼测试语音。"))

    assert isinstance(result, TtsResult)
    assert result.audio == AUDIO
    assert result.mime == "audio/wav"
    assert result.provider == "gsvi"
    assert result.voice == "卡提希娅_ZH"  # measured default speaker
    assert isinstance(result.latency_ms, int) and result.latency_ms >= 0
    assert result.request_id == "req-abc"
    assert captured["url"] == BASE + "/v1/audio/speech"
    body = captured["body"]
    assert body["model"] == "GSVI-v4"
    assert body["input"] == "您好，我是一段外呼测试语音。"
    assert body["voice"] == "卡提希娅_ZH"
    assert body["response_format"] == "mp3"
    assert body["speed"] == 1.0
    assert body["other_params"]["text_lang"] == "中文"
    assert body["other_params"]["emotion"] == "默认"
    assert "app_key" not in body["other_params"]  # unset -> omitted, not empty


def test_app_key_is_forwarded_only_when_set(monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        return audio_response(request)

    monkeypatch.setenv("TTS_GSVI_APP_KEY", "secret-key")
    run(gsvi(handler).synthesize("x"))
    assert seen["body"]["other_params"]["app_key"] == "secret-key"


def test_env_overrides_reach_the_provider(monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        return audio_response(request)

    monkeypatch.setenv("TTS_GSVI_BASE_URL", BASE)
    monkeypatch.setenv("TTS_GSVI_MODEL", "GSVI-v3")
    monkeypatch.setenv("TTS_GSVI_VOICE", "原神-中文-纳西妲_ZH")
    monkeypatch.setenv("TTS_GSVI_EMOTION", "中立")
    provider = GsviProvider(transport=httpx.MockTransport(handler))

    assert provider.base_url == BASE
    assert provider.describe()["model"] == "GSVI-v3"
    assert provider.describe()["stub"] is False
    run(provider.synthesize("你好"))
    assert seen["body"]["model"] == "GSVI-v3"
    assert seen["body"]["voice"] == "原神-中文-纳西妲_ZH"
    assert seen["body"]["other_params"]["emotion"] == "中立"


# --- GSVI: HTTP 200 is NOT success ----------------------------------------------------


ERROR_ENVELOPE = {"error": {"message": "请选择说话人", "type": "processing_error"}}


def test_200_with_error_json_raises_with_the_chinese_message():
    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=json.dumps(ERROR_ENVELOPE, ensure_ascii=False).encode("utf-8"),
        )

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好"))

    assert excinfo.value.message == "请选择说话人"
    assert str(excinfo.value) == "请选择说话人"
    assert excinfo.value.status == 200
    assert excinfo.value.base_url == BASE
    assert b'"error"' in excinfo.value.raw


def test_error_body_wins_even_when_content_type_claims_audio():
    """The measured trap: GSVI answers failures with a 200 *and* an audio content-type."""

    def handler(request: httpx.Request):
        return httpx.Response(
            200,
            headers={"content-type": "audio/wav"},
            content=json.dumps(
                {"error": {"message": "参数错误", "type": "processing_error"}},
                ensure_ascii=False,
            ).encode("utf-8"),
        )

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好"))

    assert excinfo.value.message == "参数错误"
    assert len(excinfo.value.raw) <= 200


def test_non_audio_content_type_is_a_failure():
    def handler(request: httpx.Request):
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>oops</html>")

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好"))

    assert "content-type" in excinfo.value.message
    assert excinfo.value.raw == b"<html>oops</html>"


def test_non_200_status_is_a_failure():
    def handler(request: httpx.Request):
        return httpx.Response(405, content=b"Method Not Allowed")

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好"))

    assert "405" in excinfo.value.message
    assert excinfo.value.status == 405


# --- GSVI: transport failures ---------------------------------------------------------


def test_timeout_carries_the_base_url():
    def handler(request: httpx.Request):
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好", timeout=1))

    assert "超时" in excinfo.value.message
    assert BASE in excinfo.value.message
    assert excinfo.value.base_url == BASE


def test_connection_failure_carries_the_base_url():
    def handler(request: httpx.Request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(TtsError) as excinfo:
        run(gsvi(handler).synthesize("你好"))

    assert "连接失败" in excinfo.value.message
    assert BASE in excinfo.value.message


# --- GSVI: health never raises --------------------------------------------------------


def test_health_ok_reports_the_supported_versions():
    def handler(request: httpx.Request):
        assert request.url.path == "/version"
        return httpx.Response(200, json={"support_versions": ["v2", "v2Pro", "v2ProPlus", "v3", "v4"]})

    report = run(gsvi(handler).health())

    assert report["ok"] is True
    assert report["base_url"] == BASE
    assert "v4" in report["versions"]


def test_health_degrades_to_ok_false_when_the_backend_is_down():
    def handler(request: httpx.Request):
        raise httpx.ConnectError("down", request=request)

    report = run(gsvi(handler).health())

    assert report["ok"] is False
    assert report["versions"] == []
    assert "error" in report


# --- one shape for every provider -----------------------------------------------------


def test_both_providers_implement_the_same_interface():
    assert issubclass(GsviProvider, TtsProvider)
    assert issubclass(QwenStubProvider, TtsProvider)
    for provider in (GsviProvider(base_url=BASE), QwenStubProvider()):
        assert set(TtsProvider.__abstractmethods__) <= set(dir(provider))
        assert isinstance(provider.describe(), dict)
        assert provider.name in ("gsvi", "qwen-stub")


# --- qwen stub: silent, playable, and honest ------------------------------------------


def test_stub_emits_a_playable_wav_and_admits_it_is_a_stub():
    provider = QwenStubProvider()
    result = run(provider.synthesize("这一句不会有声音"))

    assert result.provider == "qwen-stub"
    assert result.mime == "audio/wav"
    assert result.audio[:4] == b"RIFF"
    with wave.open(io.BytesIO(result.audio), "rb") as handle:
        assert handle.getnchannels() == 1
        assert handle.getframerate() == 16000
        assert handle.getsampwidth() == 2
        assert handle.getnframes() == 8000  # 0.5s @ 16 kHz
    assert provider.describe()["stub"] is True
    health = run(provider.health())
    assert health["stub"] is True


def test_stub_refuses_to_run_when_forbidden(monkeypatch):
    monkeypatch.setenv("TTS_QWEN_STUB_FORBIDDEN", "1")
    provider = QwenStubProvider()

    assert provider.describe()["forbidden"] is True
    with pytest.raises(TtsError) as excinfo:
        run(provider.synthesize("x"))
    assert "TTS_QWEN_STUB_FORBIDDEN" in excinfo.value.message


# --- factory --------------------------------------------------------------------------


def test_factory_defaults_to_gsvi_and_is_a_singleton():
    provider = get_tts_provider()
    assert isinstance(provider, GsviProvider)
    assert provider is get_tts_provider()
    assert provider.describe()["stub"] is False


def test_factory_follows_the_env_switch(monkeypatch):
    monkeypatch.setenv("TTS_PROVIDER", "qwen-stub")
    provider = get_tts_provider()
    assert isinstance(provider, QwenStubProvider)
    assert provider.describe()["stub"] is True

    monkeypatch.setenv("TTS_PROVIDER", "gsvi")
    monkeypatch.setenv("TTS_GSVI_BASE_URL", "http://other.test:9")
    switched = get_tts_provider()
    assert isinstance(switched, GsviProvider)
    assert switched.base_url == "http://other.test:9"


def test_factory_rejects_an_unknown_provider():
    with pytest.raises(ValueError) as excinfo:
        get_tts_provider("elevenlabs")
    assert "TTS_PROVIDER" in str(excinfo.value)


def test_list_providers_exposes_describe_for_each():
    catalog = list_providers()

    assert catalog["default"] == "gsvi"
    assert catalog["available"] == ["gsvi", "qwen-stub"]
    by_name = {entry["name"]: entry for entry in catalog["providers"]}
    assert by_name["gsvi"]["stub"] is False
    assert by_name["qwen-stub"]["stub"] is True


def test_network_guard_is_active():
    """Sanity check of the autouse `no_real_client` fixture above."""

    with pytest.raises(AssertionError) as excinfo:
        httpx.AsyncClient()
    assert "MockTransport" in str(excinfo.value)
