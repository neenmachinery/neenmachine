"""Serialize Kokoro inference, and retain weights only while the service is active."""

import gc
import logging
import platform
import sys
import wave
from collections.abc import Callable
from io import BytesIO
from threading import Lock, Timer
from time import perf_counter

VOICES = {
    "af_heart": "Heart (US English)",
    "am_michael": "Michael (US English)",
    "bf_emma": "Emma (UK English)",
    "bm_george": "George (UK English)",
}
DEFAULT_VOICE = "af_heart"
MODEL_ID = "mlx-community/Kokoro-82M-bf16"
MODEL_REVISION = "a71e4d38b236d968966a2002c4c895dbd12b1c3c"
log = logging.getLogger("nm_core.tts")


class ModelUnavailable(RuntimeError):
    """Kokoro could not be loaded on this host."""


class NoSpeech(ValueError):
    """The text did not produce speech."""


AudioModel = Callable[[str, str, float, str], bytes]


def load_kokoro() -> AudioModel:
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise ModelUnavailable("Synthesis requires Apple silicon macOS")

    from mlx_audio.tts.utils import load_model

    model = load_model(
        MODEL_ID,
        revision=MODEL_REVISION,
        allow_patterns=[
            "config.json",
            "kokoro-v1_0.safetensors",
            *(f"voices/{voice}.safetensors" for voice in VOICES),
        ],
    )

    def synthesize(text: str, voice: str, speed: float, format: str) -> bytes:
        import numpy as np

        chunks = [
            np.asarray(result.audio, dtype=np.float32)
            for result in model.generate(
                text, voice=voice, speed=speed, lang_code=voice[0]
            )
        ]
        if not chunks:
            raise NoSpeech("Text did not produce speech; try English words")
        pcm = (np.concatenate(chunks).clip(-1, 1) * 32767).astype("<i2").tobytes()
        if format == "mp3":
            import lameenc

            encoder = lameenc.Encoder()
            encoder.set_in_sample_rate(model.sample_rate)
            encoder.set_channels(1)
            encoder.set_bit_rate(96)
            encoder.set_quality(2)
            return bytes(encoder.encode(pcm) + encoder.flush())

        buffer = BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setparams((1, 2, model.sample_rate, 0, "NONE", "not compressed"))
            output.writeframes(pcm)
        return buffer.getvalue()

    return synthesize


def release_kokoro() -> None:
    import mlx.core as mx

    # Kokoro's cached pipelines refer back to the model.
    gc.collect()
    mx.clear_cache()


class Synthesizer:
    def __init__(
        self,
        idle_seconds: int,
        load: Callable[[], AudioModel] = load_kokoro,
        release: Callable[[], None] = release_kokoro,
    ) -> None:
        self._idle_seconds = idle_seconds
        self._load = load
        self._release = release
        self._lock = Lock()
        self._model: AudioModel | None = None
        self._timer: Timer | None = None

    @property
    def loaded(self) -> bool:
        # Health is a snapshot, not queued behind synthesis.
        return self._model is not None

    def synthesize(self, text: str, voice: str, speed: float, format: str) -> bytes:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._model is None:
                start = perf_counter()
                try:
                    self._model = self._load()
                except ModelUnavailable:
                    raise
                except Exception as exc:  # noqa: BLE001 (sanitize backend failures)
                    log.error("Kokoro load failed: %s", type(exc).__name__)
                    raise ModelUnavailable("Could not load the speech model") from None
                log.info("Kokoro loaded in %.3f s", perf_counter() - start)
            try:
                start = perf_counter()
                audio = self._model(text, voice, speed, format)
                log.info("Speech generated in %.3f s", perf_counter() - start)
                return audio
            finally:
                timer = Timer(self._idle_seconds, lambda: self._expire(timer))
                timer.daemon = True
                self._timer = timer
                timer.start()

    def _expire(self, timer: Timer) -> None:
        with self._lock:
            if self._timer is timer:
                self._unload()

    def _unload(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._model is not None:
            self._model = None
            self._release()
            log.info("Kokoro unloaded")

    def close(self) -> None:
        with self._lock:
            self._unload()
