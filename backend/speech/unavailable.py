from fastapi import WebSocket
from fastapi.responses import JSONResponse

from .contracts import SpeechError


def unavailable_error() -> SpeechError:
    return SpeechError(code="provider_not_implemented", message="语音供应商尚未实现")


def unavailable_response() -> JSONResponse:
    return JSONResponse(status_code=501, content=unavailable_error().model_dump())


async def unavailable_stream(websocket: WebSocket) -> None:
    # Do not pretend to negotiate a working session before a provider exists.
    await websocket.accept()
    try:
        await websocket.send_json(unavailable_error().model_dump())
    finally:
        await websocket.close(code=1011, reason="Speech provider not implemented")
