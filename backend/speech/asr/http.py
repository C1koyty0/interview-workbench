from fastapi import APIRouter, File, Form, UploadFile

from ..contracts import SpeechError, TranscriptionResult
from ..unavailable import unavailable_response


router = APIRouter()


@router.post("/asr", response_model=TranscriptionResult,
             responses={501: {"model": SpeechError}})
async def transcribe_audio(
    file: UploadFile = File(...),
    language: str = Form(default="zh-CN", min_length=2, max_length=35),
):
    """Complete audio file in, complete transcript out; provider not implemented."""
    await file.close()
    return unavailable_response()
