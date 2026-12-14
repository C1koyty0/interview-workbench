"""ASR and TTS interfaces, each with HTTP and WebSocket transports."""

from fastapi import APIRouter

from .asr import router as asr_router
from .tts import router as tts_router


router = APIRouter(prefix="/api/speech", tags=["speech"])
router.include_router(asr_router)
router.include_router(tts_router)
