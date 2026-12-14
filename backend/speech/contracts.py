"""Provider-neutral HTTP and WebSocket message contracts."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10000)]


class SpeechModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TranscriptionOptions(SpeechModel):
    language: str = Field(default="zh-CN", min_length=2, max_length=35)


class TranscriptionResult(SpeechModel):
    text: str
    language: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class SynthesisRequest(SpeechModel):
    text: NonBlankText
    input_mode: Literal["segmented"] = "segmented"
    language: str = Field(default="zh-CN", min_length=2, max_length=35)
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    output_format: Literal["pcm_s16le", "wav", "mp3"] = "pcm_s16le"
    sample_rate: Literal[8000, 16000, 24000, 48000] = 24000
    delivery: Literal["complete", "stream"] = "stream"


class AudioFormat(SpeechModel):
    encoding: Literal["pcm_s16le"] = "pcm_s16le"
    sample_rate: Literal[8000, 16000, 24000, 48000] = 16000
    channels: Literal[1] = 1


class AsrStart(SpeechModel):
    type: Literal["start"] = "start"
    audio: AudioFormat = Field(default_factory=AudioFormat)
    language: str = Field(default="zh-CN", min_length=2, max_length=35)


class TtsStart(SpeechModel):
    type: Literal["start"] = "start"
    audio: AudioFormat = Field(default_factory=lambda: AudioFormat(sample_rate=24000))
    language: str = Field(default="zh-CN", min_length=2, max_length=35)
    voice: str | None = Field(default=None, min_length=1, max_length=128)
    input_mode: Literal["stream"] = "stream"


class TextInput(SpeechModel):
    type: Literal["text"] = "text"
    text: Annotated[str, StringConstraints(min_length=1, max_length=10000)]


class StreamControl(SpeechModel):
    type: Literal["flush", "finish", "cancel"]


class StreamReady(SpeechModel):
    type: Literal["ready"] = "ready"
    session_id: str
    audio: AudioFormat
    tts_input_mode: Literal["stream"] | None = None


class TranscriptEvent(SpeechModel):
    type: Literal["transcript"] = "transcript"
    segment_id: str
    text: str
    is_final: bool


class StreamCompleted(SpeechModel):
    type: Literal["completed"] = "completed"


class StreamCancelled(SpeechModel):
    type: Literal["cancelled"] = "cancelled"


class SpeechError(SpeechModel):
    type: Literal["error"] = "error"
    code: Literal["provider_not_implemented", "invalid_request", "invalid_state", "limit_exceeded", "provider_error"]
    message: str
    retryable: bool = False
