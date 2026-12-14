from fastapi import APIRouter

from ..contracts import SpeechError, SynthesisRequest
from ..unavailable import unavailable_response


router = APIRouter()


@router.post("/tts", response_model=None, responses={
    200: {"description": "Binary audio; streamed or complete according to delivery", "content": {
        "audio/pcm": {}, "audio/wav": {}, "audio/mpeg": {},
    }},
    501: {"model": SpeechError},
})
async def synthesize_audio(request: SynthesisRequest):
    """Complete text in, binary audio out; provider not implemented."""
    return unavailable_response()
