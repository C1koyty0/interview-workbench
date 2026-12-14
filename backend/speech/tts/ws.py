from fastapi import APIRouter, WebSocket

from ..unavailable import unavailable_stream


router = APIRouter()


@router.websocket("/tts")
async def stream_synthesis(websocket: WebSocket):
    await unavailable_stream(websocket)
