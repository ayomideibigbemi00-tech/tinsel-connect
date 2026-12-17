"""Speech-to-text: CPU default, GPU-to-CPU fallback, and clear errors (no real model needed)."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

from tinsel_connect.hub import voice
from tinsel_connect.hub.voice import Transcriber, VoiceUnavailable


class FakeWhisper:
    created: list[str] = []
    fail_load_on: set[str] = set()
    fail_run_on: set[str] = set()

    def __init__(self, name, device, compute_type, **kwargs):
        FakeWhisper.created.append(device)
        if device in FakeWhisper.fail_load_on:
            raise RuntimeError("Library cublas64_12.dll is not found")
        self.device = device

    def transcribe(self, path, **kwargs):
        if self.device in FakeWhisper.fail_run_on:
            raise RuntimeError("cuDNN failed")
        assert kwargs["language"] == "en"
        return iter([SimpleNamespace(text=" open vs code ")]), SimpleNamespace(language="en")


@pytest.fixture
def fake_whisper(monkeypatch):
    FakeWhisper.created, FakeWhisper.fail_load_on, FakeWhisper.fail_run_on = [], set(), set()
    monkeypatch.setitem(sys.modules, "faster_whisper",
                        types.SimpleNamespace(WhisperModel=FakeWhisper))
    monkeypatch.setattr(voice, "_has_cuda", lambda: True)
    return FakeWhisper


async def test_cpu_is_the_default(fake_whisper):
    out = await Transcriber().transcribe(b"x" * 2000, "audio/mp4")
    assert out["text"] == "open vs code"
    assert fake_whisper.created == ["cpu"]


async def test_gpu_load_failure_falls_back_to_cpu(fake_whisper):
    fake_whisper.fail_load_on = {"cuda"}
    out = await Transcriber(device="auto").transcribe(b"x" * 2000, "audio/webm")
    assert out["text"] == "open vs code"
    assert fake_whisper.created == ["cuda", "cpu"]


async def test_gpu_failure_at_first_use_retries_on_cpu(fake_whisper):
    fake_whisper.fail_run_on = {"cuda"}
    t = Transcriber(device="cuda")
    assert (await t.transcribe(b"x" * 2000, "audio/mp4"))["text"] == "open vs code"
    assert fake_whisper.created == ["cuda", "cpu"]
    await t.transcribe(b"x" * 2000, "audio/mp4")  # stays on the CPU afterwards
    assert fake_whisper.created == ["cuda", "cpu"]


async def test_cpu_load_failure_is_reported_as_unavailable(fake_whisper):
    fake_whisper.fail_load_on = {"cpu"}
    with pytest.raises(VoiceUnavailable):
        await Transcriber().transcribe(b"x" * 2000, "audio/mp4")


def test_transcription_crash_returns_503(hub, app_client, monkeypatch):
    async def boom(audio, mime):
        raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")

    monkeypatch.setattr(hub.voice, "transcribe", boom)
    monkeypatch.setattr(Transcriber, "available", staticmethod(lambda: True))
    r = app_client.post("/api/voice/transcribe", content=b"x" * 2000,
                        headers={"Content-Type": "audio/mp4"})
    assert r.status_code == 503
    assert "phone" in r.json()["detail"]


def test_installed_pyav_is_compatible_with_faster_whisper():
    """Regression: av 19 removed open(metadata_errors=...), breaking faster-whisper 1.2.1."""
    pytest.importorskip("faster_whisper")
    av = pytest.importorskip("av")
    major = int(av.__version__.split(".")[0])
    assert major < 19, f"PyAV {av.__version__} breaks faster-whisper's audio decoding"
