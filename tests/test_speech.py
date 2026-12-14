import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.api import app


client = TestClient(app)


def test_file_asr_reports_unimplemented_without_fake_transcript():
    response = client.post("/api/speech/asr", files={
        "file": ("sample.wav", b"not-real-audio", "audio/wav"),
    })
    assert response.status_code == 501
    assert response.json()["code"] == "provider_not_implemented"
    assert "text" not in response.json()


@pytest.mark.parametrize("delivery", ["complete", "stream"])
def test_tts_reports_unimplemented_before_starting_audio(delivery):
    response = client.post("/api/speech/tts", json={
        "text": "你好，欢迎开始面试。", "delivery": delivery,
    })
    assert response.status_code == 501
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["code"] == "provider_not_implemented"


@pytest.mark.parametrize("payload", [
    {"text": "   "}, {"text": "你好", "delivery": "unknown"},
    {"text": "你好", "sample_rate": 123}, {"text": "你好", "provider": "arbitrary"},
])
def test_tts_rejects_invalid_contract(payload):
    assert client.post("/api/speech/tts", json=payload).status_code == 422


@pytest.mark.parametrize("path", ["/api/speech/asr", "/api/speech/tts"])
def test_stream_reports_unimplemented_then_closes(path):
    with client.websocket_connect(path) as websocket:
        event = websocket.receive_json()
        assert event == {"type": "error", "code": "provider_not_implemented",
                         "message": "语音供应商尚未实现", "retryable": False}
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()
        assert closed.value.code == 1011


def test_http_contracts_are_in_openapi():
    paths = app.openapi()["paths"]
    assert "501" in paths["/api/speech/asr"]["post"]["responses"]
    response = paths["/api/speech/tts"]["post"]["responses"]["200"]
    assert "audio/pcm" in response["content"]


def test_speech_has_two_paths_with_separate_http_and_ws_handlers():
    # New FastAPI may wrap included routers; verify handlers on the speech router directly.
    from backend.speech.asr.http import router as asr_http
    from backend.speech.asr.ws import router as asr_ws
    from backend.speech.tts.http import router as tts_http
    from backend.speech.tts.ws import router as tts_ws
    from fastapi.routing import APIRoute, APIWebSocketRoute

    assert asr_http.routes[0].path == asr_ws.routes[0].path == "/asr"
    assert tts_http.routes[0].path == tts_ws.routes[0].path == "/tts"
    assert all(isinstance(router.routes[0], APIRoute) for router in [asr_http, tts_http])
    assert all(isinstance(router.routes[0], APIWebSocketRoute) for router in [asr_ws, tts_ws])



def test_tts_input_modes_separate_transport_and_audio_delivery():
    from backend.speech.contracts import SynthesisRequest, TextInput, TtsStart

    assert TtsStart().input_mode == "stream"
    assert TextInput(text=" SQL ").text == " SQL "
    request = SynthesisRequest(text="第一句。第二句。", delivery="stream")
    assert request.input_mode == "segmented"
    assert request.text == "第一句。第二句。"
    assert request.delivery == "stream"
    response = client.post("/api/speech/tts", json=request.model_dump())
    assert response.status_code == 501


@pytest.mark.parametrize("payload", [
    {"input_mode": "native"}, {"input_mode": "auto"},
    {"input_mode": "segmented"},
    {"segmentation": {"max_chars": 80, "max_wait_ms": 300}},
])
def test_tts_stream_rejects_segmented_input_and_splitter_settings(payload):
    from pydantic import ValidationError
    from backend.speech.contracts import TtsStart

    with pytest.raises(ValidationError):
        TtsStart.model_validate(payload)


@pytest.mark.parametrize("extra", [
    {"input_mode": "stream"}, {"input_mode": "native"},
    {"input_mode": "auto"}, {"segmentation": {"max_chars": 80}},
])
def test_tts_segment_rejects_stream_input_and_splitter_settings(extra):
    response = client.post("/api/speech/tts", json={"text": "一段完整文本。", **extra})
    assert response.status_code == 422
