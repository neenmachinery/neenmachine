"""TTS HTTP interface; all URLs include the /tts prefix.

GET /tts/api/voices -> {"voices": [{"id": "af_heart", "label": "..."}, ...],
    "default_voice": "af_heart"}. This does not load weights.
POST /tts/api/synthesize accepts JSON {"text": "...", "voice": "af_heart",
    "speed": 1.0, "format": "wav"}. Text is non-blank and at most 2,000
    characters. Voice must be an ID from the voice list. Speed (0.5–2.0)
    and format (wav or mp3) are optional and default to 1.0 and wav.
    Success is audio/wav or audio/mpeg with an attachment filename.
    Invalid input returns 422 with a detail field; an unavailable model
    returns 503. Requests synthesize one at a time; the first may download
    weights from Hugging Face. Text and audio are not saved by the service.
GET /tts/healthz -> {"status": "ok", "model": "loaded" | "unloaded"}.
    This reports process health and a model snapshot, not GPU readiness.

Start with `uv run uvicorn nm_svc_tts.app:app --host 127.0.0.1 --port 8110`.
Set NM_TTS_IDLE_SECONDS to change the idle timeout (default 600 seconds).
Synthesis requires Apple silicon; other hosts can use the model-free routes.
"""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from nm_core.logging import configure_logging
from nm_core.web import mount_ui
from pydantic import BaseModel, Field, field_validator

from .model import DEFAULT_VOICE, VOICES, ModelUnavailable, NoSpeech, Synthesizer, log

MAX_TEXT = 2000


class SynthesisRequest(BaseModel):
    text: Annotated[str, Field(max_length=MAX_TEXT)]
    voice: str
    speed: Annotated[float, Field(strict=True, ge=0.5, le=2.0)] = 1.0
    format: Literal["wav", "mp3"] = "wav"

    @field_validator("text")
    @classmethod
    def nonblank_text(cls, text: str) -> str:
        if not (text := text.strip()):
            raise ValueError("Text must not be blank")
        return text

    @field_validator("voice")
    @classmethod
    def known_voice(cls, voice: str) -> str:
        if voice not in VOICES:
            raise ValueError("Unknown voice; see GET /tts/api/voices")
        return voice


@asynccontextmanager
async def lifespan(app: FastAPI):
    idle_seconds = int(os.environ.get("NM_TTS_IDLE_SECONDS", "600"))
    if idle_seconds <= 0:
        raise ValueError("NM_TTS_IDLE_SECONDS must be a positive integer")
    configure_logging("tts")
    app.state.synth = Synthesizer(idle_seconds)
    try:
        yield
    finally:
        app.state.synth.close()


app = FastAPI(
    title="neenmachine tts",
    lifespan=lifespan,
    docs_url="/tts/docs",
    swagger_ui_oauth2_redirect_url=None,
    redoc_url=None,
    openapi_url="/tts/openapi.json",
)
templates = mount_ui(app, "/tts", Path(__file__).with_name("templates"))


@app.exception_handler(RequestValidationError)
async def invalid_request(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Keep submitted text out of validation responses.
    return JSONResponse(
        {"detail": [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]},
        status_code=422,
    )


@app.get("/tts", response_class=HTMLResponse)
def page(request: Request) -> Response:
    return templates.TemplateResponse(
        request,
        "index.html",
        {"max_text": MAX_TEXT, "voices": VOICES, "default_voice": DEFAULT_VOICE},
    )


@app.get("/tts/healthz")
async def health(request: Request) -> dict[str, str]:
    return {
        "status": "ok",
        "model": "loaded" if request.app.state.synth.loaded else "unloaded",
    }


@app.get("/tts/api/voices")
async def voices() -> dict:
    return {
        "voices": [{"id": voice, "label": label} for voice, label in VOICES.items()],
        "default_voice": DEFAULT_VOICE,
    }


@app.post("/tts/api/synthesize", response_class=Response)
def synthesize(body: SynthesisRequest, request: Request) -> Response:
    try:
        audio = request.app.state.synth.synthesize(
            body.text, body.voice, body.speed, body.format
        )
    except ModelUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except NoSpeech as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception as exc:  # noqa: BLE001 (sanitize backend failures)
        log.error("Synthesis failed: %s", type(exc).__name__)
        raise HTTPException(500, "Synthesis failed") from None
    return Response(
        audio,
        media_type="audio/wav" if body.format == "wav" else "audio/mpeg",
        headers={
            "Content-Disposition": f'attachment; filename="speech.{body.format}"',
            "Cache-Control": "no-store",
        },
    )
