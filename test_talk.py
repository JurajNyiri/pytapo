"""Offline tests for Talk.play: FFmpeg argument construction and lead-in validation.

The FFmpeg subprocess is faked at the asyncio boundary; the real play() and
write() code runs against a fake session, so packet building is exercised too.
"""

import asyncio
from unittest import mock

import pytest

from pytapo.media_stream import talk as talk_module
from pytapo.media_stream.talk import Talk

SOURCE = "http://example/tts.mp3"
FRAME = talk_module._PLAYBACK_FRAME_SIZE
AUDIO = bytes(range(256)) * 10  # 2560 bytes = 8 frames of 40 ms


class _FakeStdout:
    """Byte stream with StreamReader.readexactly semantics."""

    def __init__(self, data):
        self._data = data

    async def readexactly(self, n):
        chunk, self._data = self._data[:n], self._data[n:]
        if len(chunk) < n:
            raise asyncio.IncompleteReadError(chunk, n)
        return chunk


class _FakeProcess:
    def __init__(self, audio):
        self.stdout = _FakeStdout(audio)
        self.returncode = None

    async def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = -15

    async def communicate(self):
        return b"", b""


class _FakeSession:
    """Captures send_audio calls so the real write() packet building runs."""

    def __init__(self):
        self.sent = []

    async def send_audio(self, data, session_id):
        self.sent.append(data)


def _prepare(monkeypatch, audio):
    """Patch the FFmpeg exec and the drain delay; return (talk, exec_calls)."""
    monkeypatch.setattr(talk_module, "_PLAYBACK_DRAIN_SECONDS", 0)
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProcess(audio)

    # talk.py reaches create_subprocess_exec through the shared asyncio module;
    # monkeypatch restores the original attribute after each test.
    monkeypatch.setattr(talk_module.asyncio, "create_subprocess_exec", fake_exec)

    talk = Talk(mock.Mock())
    talk.session_id = "test-session"
    talk.session = _FakeSession()
    return talk, calls


def _run(talk, **kwargs):
    async def run():
        await talk.play(SOURCE, **kwargs)

    asyncio.run(run())


def _expected_args(delay):
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-rw_timeout",
        "10000000",
        "-i",
        SOURCE,
        "-vn",
        "-sn",
        "-dn",
        "-af",
        delay,
        "-ac",
        "1",
        "-ar",
        "8000",
        "-c:a",
        "pcm_alaw",
        "-f",
        "alaw",
        "pipe:1",
    ]


def test_play_default_lead_in_keeps_previous_ffmpeg_args(monkeypatch):
    talk, calls = _prepare(monkeypatch, AUDIO)
    _run(talk)

    [call] = calls
    args, kwargs = call
    assert list(args) == _expected_args("adelay=1000:all=1")
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert kwargs["stdout"] == asyncio.subprocess.PIPE
    assert kwargs["stderr"] == asyncio.subprocess.DEVNULL

    sent = talk.session.sent
    assert len(sent) == len(AUDIO) // FRAME
    # Every 188-byte TS packet starts with the 0x47 sync byte.
    assert all(byte == 0x47 for data in sent for byte in data[::188])


@pytest.mark.parametrize(
    "seconds, delay",
    [
        (2, "adelay=2000:all=1"),
        (2.5, "adelay=2500:all=1"),
        (0.5, "adelay=500:all=1"),
        (10, "adelay=10000:all=1"),
    ],
)
def test_play_lead_in_seconds_sets_adelay(monkeypatch, seconds, delay):
    talk, calls = _prepare(monkeypatch, AUDIO)
    _run(talk, lead_in_seconds=seconds)

    [call] = calls
    args, kwargs = call
    assert list(args) == _expected_args(delay)
    assert kwargs["stdout"] == asyncio.subprocess.PIPE


@pytest.mark.parametrize(
    "bad",
    [0, -1, 11, float("nan"), float("inf"), True, "2", [2]],
)
def test_play_rejects_invalid_lead_in_seconds_before_starting_ffmpeg(monkeypatch, bad):
    talk, calls = _prepare(monkeypatch, b"")
    with pytest.raises(ValueError):
        _run(talk, lead_in_seconds=bad)
    assert calls == []
