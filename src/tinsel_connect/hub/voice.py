"""Speech-to-text on the laptop with faster-whisper (optional, free, offline).

Install with ``pip install tinsel-connect[voice]``. The model downloads once
(base.en is about 140 MB) and is unloaded after a few idle minutes to free memory.
If faster-whisper is not installed, the app falls back to the phone's own speech
recognition, and says so.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import time

log = logging.getLogger(__name__)


class VoiceUnavailable(Exception):
    pass


class Transcriber:
    def __init__(self, model_name: str = "base.en", device: str = "cpu", idle_unload_s: int = 1800):
        self.model_name = model_name
        self.device = device
        self.idle_unload_s = idle_unload_s
        self._model = None
        self._device = ""
        # English-only models (*.en) skip language detection; others detect it.
        self._language = "en" if model_name.endswith(".en") else None
        self._lock = threading.Lock()
        self._last_used = 0.0

    @staticmethod
    def available() -> bool:
        try:
            import faster_whisper  # noqa: F401
        except ImportError:
            return False
        return True

    def _load(self, force_cpu: bool = False):
        if force_cpu and self._model is not None and self._device != "cpu":
            self._model = None
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise VoiceUnavailable("faster-whisper is not installed on the laptop") from exc
            compute = "int8"
            device = "cpu" if force_cpu else self.device
            if device == "auto":
                device = "cuda" if _has_cuda() else "cpu"
            if device == "cuda":
                compute = "int8_float16"
            try:
                threads = max(2, min(os.cpu_count() or 4, 8))
                self._model = WhisperModel(self.model_name, device=device, compute_type=compute,
                                           cpu_threads=threads)
            except Exception as exc:  # noqa: BLE001 - e.g. missing cuDNN/cuBLAS DLLs
                if device == "cpu":
                    raise VoiceUnavailable(f"Couldn't load the speech model: {exc}") from exc
                log.warning("Whisper on %s failed (%s); using the CPU", device, exc)
                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8",
                                           cpu_threads=max(2, min(os.cpu_count() or 4, 8)))
                device = "cpu"
            self._device = device
        return self._model

    def _transcribe_sync(self, audio: bytes, suffix: str) -> dict:
        with self._lock:
            model = self._load()
            started = time.perf_counter()
            fd, path = tempfile.mkstemp(suffix=suffix)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(audio)
                try:
                    text, info = _run(model, path, self._language)
                except RuntimeError as exc:
                    if self._device == "cpu":
                        raise
                    # GPU libraries can fail at first use rather than at load time.
                    log.warning("Whisper on %s failed (%s); retrying on the CPU",
                                self._device, exc)
                    model = self._load(force_cpu=True)
                    text, info = _run(model, path, self._language)
            finally:
                os.unlink(path)
            self._last_used = time.time()
            return {"text": text, "language": info.language,
                    "seconds": round(time.perf_counter() - started, 2)}

    async def transcribe(self, audio: bytes, mime: str) -> dict:
        suffix = {"audio/webm": ".webm", "audio/mp4": ".m4a", "audio/mpeg": ".mp3",
                  "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg"}.get(
            mime.split(";")[0].strip(), ".m4a")
        return await asyncio.to_thread(self._transcribe_sync, audio, suffix)

    def unload_if_idle(self) -> bool:
        if self._model is not None and time.time() - self._last_used > self.idle_unload_s:
            with self._lock:
                self._model = None
            return True
        return False


def _run(model, path: str, language: str | None):
    segments, info = model.transcribe(
        path, beam_size=1, vad_filter=True, language=language,
        condition_on_previous_text=False, without_timestamps=True,
    )
    return " ".join(s.text.strip() for s in segments).strip(), info


def _has_cuda() -> bool:
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001 - any failure means "no usable GPU"
        return False
