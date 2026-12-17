"""Optional local wake-word listener for the laptop microphone.

Listens in short chunks using ``sounddevice`` + ``faster-whisper`` (both local, free,
and offline). When the wake word (default: ``nova`` or ``lumen``) is heard, it sends
the spoken command to the hub's ``/api/ask`` endpoint.

Install optional audio capture deps with:
    pip install -e ".[voice,wake]"
Run with:
    tinsel-agent wake --word nova
"""

from __future__ import annotations

import io
import logging
import re
import time
import wave

import httpx

log = logging.getLogger("tinsel.wake")


def extract_wake_command(transcript: str,
                         wake_words: tuple[str, ...] = ("nova", "lumen")) -> str | None:
    """If ``transcript`` contains a wake word, return the command text after it."""
    text = " ".join((transcript or "").split())
    if not text:
        return None
    joined = "|".join(re.escape(w) for w in wake_words)
    pattern = rf"\b(?:hey\s+|ok\s+)?(?:{joined})\b[,:\s]*(.*)"
    m = re.search(pattern, text, re.IGNORECASE)
    if not m:
        return None
    cmd = m.group(1).strip(" .,!?")
    return cmd or None


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def run_wake_listener(hub_url: str, client_token: str,
                      wake_words: tuple[str, ...] = ("nova", "lumen"),
                      chunk_s: float = 4.0, sample_rate: int = 16000) -> None:
    """Continuously listen on the default microphone and dispatch wake-word commands."""
    try:
        import numpy as np
        import sounddevice as sd
    except ImportError as exc:
        raise RuntimeError(
            "Wake-word listener needs sounddevice and numpy: pip install -e '.[voice,wake]'"
        ) from exc

    base = hub_url.rstrip("/")
    headers = {"Authorization": f"Bearer {client_token}"}
    log.info("Listening for wake words %s on default microphone (Ctrl+C to stop)...", wake_words)
    frames = int(chunk_s * sample_rate)
    while True:
        audio = sd.rec(frames, samplerate=sample_rate, channels=1, dtype="int16")
        sd.wait()
        # Skip near-silent chunks to save CPU.
        if float(np.abs(audio).mean()) < 120.0:
            continue
        wav = pcm16_to_wav_bytes(audio.tobytes(), sample_rate)
        try:
            r = httpx.post(f"{base}/api/voice/transcribe", content=wav,
                           headers={**headers, "Content-Type": "audio/wav"}, timeout=30.0)
            if r.status_code != 200:
                continue
            text = (r.json().get("text") or "").strip()
        except httpx.HTTPError:
            time.sleep(2)
            continue
        cmd = extract_wake_command(text, wake_words)
        if not cmd:
            continue
        log.info("Wake command heard: %s", cmd)
        try:
            resp = httpx.post(f"{base}/api/ask", json={"text": cmd}, headers=headers, timeout=60.0)
            if resp.status_code == 200:
                log.info("Reply: %s", resp.json().get("reply"))
        except httpx.HTTPError as exc:
            log.warning("Failed to send wake command: %s", exc)
