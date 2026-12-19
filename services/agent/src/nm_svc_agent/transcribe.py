"""Local speech-to-text for iMessage voice notes (NM-257 A3).

`Transcriber.transcribe(path)` turns one saved voice note into text on this host:
faster-whisper (CTranslate2, int8 on the CPU) with the pinned `small` multilingual
model, and PyAV (bundled FFmpeg libraries) to decode the M4A. No network call is
made at transcription time.

Each note runs in its own short-lived child process, one at a time: the model
loads when a note arrives and all of its memory returns to the system when the
child exits (CTranslate2 keeps about 400 MB after an in-process unload). The
child stops itself at twice the heard audio plus 30 s, checked between segments,
and the parent kills it at HARD_SECONDS whatever happens, or at once when the
caller's cancel event is set (shutdown).

The weights are never in git or in a backup. An operator fetches them once, from
the deploy checkout, into `$NM_DATA_DIR/agent/models/`:

    uv run python -m nm_svc_agent.transcribe fetch

`fetch` downloads the pinned revision over HTTPS and checks each file's size and
sha256 before it takes the final name. Without the weights every voice note gets
"transcript unavailable" and keeps its saved path.

Logs carry durations and the outcome only: never transcript text, paths, or ids.
The child's own output other than its one result line is discarded.
"""

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from nm_core.config import data_dir

REPO = "Systran/faster-whisper-small"
REVISION = "536b0662742c02347bc0e980a01041f333bce120"
# name -> (size in bytes, sha256), at REVISION; about 486 MB together.
FILES = {
    "config.json": (
        2370,
        "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828",
    ),
    "model.bin": (
        483546902,
        "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671",
    ),
    "tokenizer.json": (
        2203239,
        "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    ),
    "vocabulary.txt": (
        459861,
        "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
    ),
}
RATE = 16000  # the model's sample rate
MAX_SECONDS = 300  # transcribe at most the first five minutes of a note
HARD_SECONDS = 2 * MAX_SECONDS + 90  # the kill backstop: bound plus load slack
THREADS = 4  # of the host's ten cores
TIMEOUT_EXIT = 3
CANCEL_POLL_SECONDS = 0.2  # how often the parent checks the cancel event
_LOG = logging.getLogger("nm_core.agent.transcribe")


class Canceled(Exception):
    """The caller canceled the note; its child was killed."""


@dataclass(frozen=True)
class Transcript:
    text: str  # one line; empty when no speech was heard
    seconds: float  # the whole note
    heard: float  # the part transcribed, at most MAX_SECONDS


class Engine:
    """faster-whisper on the CPU. Imported only when a note needs it."""

    def __init__(self, directory: Path):
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            str(directory), device="cpu", compute_type="int8", cpu_threads=THREADS
        )

    def segments(self, path: Path) -> tuple[float, float, Iterable[str]]:
        """Decode the note and return (seconds, heard, lazy segment texts)."""
        audio, seconds = _decode(path)
        segments, _ = self._model.transcribe(audio, beam_size=5)
        return seconds, len(audio) / RATE, (s.text for s in segments)


def _decode(path: Path):
    """Mono float32 at RATE, cut at MAX_SECONDS; also the note's full length."""
    import av
    import numpy as np

    chunks, samples = [], 0
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
                samples += out.samples
            if samples >= MAX_SECONDS * RATE:
                break
        else:
            for out in resampler.resample(None):
                chunks.append(out.to_ndarray().reshape(-1))
                samples += out.samples
        whole = container.duration / av.time_base if container.duration else 0.0
    audio = np.concatenate(chunks) if chunks else np.zeros(0, np.int16)
    audio = audio[: MAX_SECONDS * RATE].astype(np.float32) / 32768.0
    return audio, max(whole, samples / RATE)


def model_dir() -> Path:
    return data_dir() / "agent" / "models" / f"faster-whisper-small-{REVISION[:12]}"


def local(
    directory: Path,
    path: Path,
    *,
    load: Callable[[Path], Engine] = Engine,
    clock: Callable[[], float] = time.monotonic,
) -> Transcript:
    """Transcribe in this process. Raises TimeoutError past 2 x heard + 30 s."""
    seconds, heard, texts = load(directory).segments(path)
    deadline = clock() + 2 * heard + 30
    parts = []
    for text in texts:
        if clock() > deadline:
            raise TimeoutError("transcription deadline")
        parts.append(" ".join(text.split()))
    return Transcript(" ".join(p for p in parts if p), seconds, heard)


def child(directory: Path, path: Path, cancel: threading.Event) -> Transcript:
    """Run `local` in a fresh process; its memory is freed when it exits.

    Killed at HARD_SECONDS (TimeoutExpired) or once `cancel` is set (Canceled)."""
    process = subprocess.Popen(
        [sys.executable, "-m", __name__, "run", str(directory), str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + HARD_SECONDS
    try:
        while True:
            try:
                out, _ = process.communicate(timeout=CANCEL_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    raise Canceled from None
                if time.monotonic() > deadline:
                    raise
    finally:
        if process.returncode is None:
            process.kill()
            process.communicate()
    if process.returncode == TIMEOUT_EXIT:
        raise TimeoutError("transcription deadline")
    if process.returncode:
        raise RuntimeError(f"exit {process.returncode}")
    return Transcript(**json.loads(out.splitlines()[-1]))  # the result line


class Transcriber:
    """One transcription at a time; never raises."""

    def __init__(
        self,
        *,
        directory: Path | None = None,
        run: Callable[[Path, Path, threading.Event], Transcript] = child,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._directory, self._run, self._clock = directory, run, clock
        self._lock = threading.Lock()

    def transcribe(
        self, path: Path, cancel: threading.Event | None = None
    ) -> Transcript | None:
        """Blocking; call it off the event loop. None on any failure, timeout, or
        cancel: setting `cancel` kills a running child and starts no new one."""
        cancel = cancel or threading.Event()
        with self._lock:
            started = self._clock()
            outcome, result = "failed", None
            try:
                directory = self._directory or model_dir()
                if not all((directory / name).is_file() for name in FILES):
                    outcome = "no_model"
                    return None
                if cancel.is_set():
                    raise Canceled
                result = self._run(directory, path, cancel)
                outcome = "ok"
                return result
            except TimeoutError, subprocess.TimeoutExpired:
                outcome = "timeout"
                return None
            except Canceled:
                outcome = "canceled"
                return None
            except Exception as exc:  # noqa: BLE001 - a note never fails its event
                outcome = f"failed error={type(exc).__name__}"
                return None
            finally:
                _LOG.info(
                    "voice note transcription outcome=%s audio_seconds=%.0f "
                    "elapsed=%.1f",
                    outcome,
                    result.seconds if result else 0,
                    self._clock() - started,
                )


def fetch(directory: Path | None = None, *, opener=urllib.request.urlopen) -> Path:
    """Download the pinned weights; keep files that already match. Raises on error."""
    directory = directory or model_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name, (size, sha256) in FILES.items():
        path = directory / name
        if path.is_file() and _sha256(path) == sha256:
            continue
        partial = path.with_name(name + ".part")
        url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{name}"
        digest, written = hashlib.sha256(), 0
        try:
            with opener(url, timeout=60) as response, open(partial, "wb") as out:
                while piece := response.read(1024 * 1024):
                    written += len(piece)
                    if written > size:
                        raise ValueError(f"{name}: larger than {size} bytes")
                    digest.update(piece)
                    out.write(piece)
            if written != size or digest.hexdigest() != sha256:
                raise ValueError(f"{name}: size or sha256 does not match the pin")
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)
    return directory


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while piece := file.read(1024 * 1024):
            digest.update(piece)
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "run":  # the child; see `child`
        os.nice(10)  # the poll loop and the web stay responsive
        try:
            result = local(Path(argv[1]), Path(argv[2]))
        except TimeoutError:
            return TIMEOUT_EXIT
        print(json.dumps(result.__dict__))
        return 0
    if argv != ["fetch"]:
        print("usage: python -m nm_svc_agent.transcribe fetch", file=sys.stderr)
        return 2
    total = sum(size for size, _ in FILES.values())
    print(f"fetching {REPO}@{REVISION[:12]} ({total / 1e6:.0f} MB)")
    print(f"saved to {fetch()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
