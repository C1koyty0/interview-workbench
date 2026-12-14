from fastapi import APIRouter, WebSocket

from ..unavailable import unavailable_stream


router = APIRouter()


@router.websocket("/asr")
async def stream_transcription(websocket: WebSocket):
    await unavailable_stream(websocket)
