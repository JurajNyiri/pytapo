"""Offline tests: per-response work of a media stream runs off the event loop and stays correct."""

import asyncio
import threading

import pytest
from rtp import PayloadType

from pytapo.const import DEFAULT_SUPER_SECRET_KEY, EncryptionMethod
from pytapo.media_stream.crypto import AESHelper
from pytapo.media_stream.error import HttpStatusCodeException
from pytapo.media_stream.session import HttpMediaSession
from test_tsReader import SAMPLES, g711_pes, pat, pmt

TS = pat([(1, 0x1000)]) + pmt(0x1000, [(0x90, 0x101)]) + g711_pes(0x101, SAMPLES)


def _aes():
    return AESHelper(b"admin", b"nonce", b"cloud", b"", EncryptionMethod.MD5)


class FakeWriter:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass


def _session():
    s = HttpMediaSession("127.0.0.1", "cloud", "", EncryptionMethod.MD5)
    s._aes = _aes()
    s._writer = FakeWriter()
    return s


def _response(body, session=7, encrypted=True, mimetype="video/mp2t"):
    head = (
        b"--device-stream-boundary--\r\n"
        + b"Content-Type: " + mimetype.encode() + b"\r\n"
        + b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        + b"X-If-Encrypt: " + (b"1" if encrypted else b"0") + b"\r\n"
        + b"X-Session-Id: " + str(session).encode() + b"\r\n\r\n"
    )
    return head + body


def test_decrypt_matches_encrypt_and_is_independent_per_call():
    aes = _aes()
    messages = [bytes([i]) * (100 + i) for i in range(20)]
    ciphertexts = [aes.encrypt(m) for m in messages]
    results = {}

    def work(i):
        results[i] = aes.decrypt(ciphertexts[i])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    # encrypt keeps using the shared cipher on this thread meanwhile
    for m in messages:
        aes.encrypt(m)
    for t in threads:
        t.join()
    assert [results[i] for i in range(20)] == messages


def test_responses_are_decrypted_in_a_worker_thread(monkeypatch):
    s = _session()
    threads = []
    real = s._aes.decrypt

    def decrypt(data):
        threads.append(threading.current_thread())
        return real(data)

    monkeypatch.setattr(s._aes, "decrypt", decrypt)

    async def run():
        s._reader = asyncio.StreamReader()
        s._reader.feed_data(_response(s._aes.encrypt(TS)) + _response(b"not encrypted", encrypted=False))
        s._sessions[7] = asyncio.Queue()
        s._started = True
        task = asyncio.ensure_future(s._device_response_handler_loop())
        first = await asyncio.wait_for(s._sessions[7].get(), 2)
        second = await asyncio.wait_for(s._sessions[7].get(), 2)
        task.cancel()
        return first, second

    first, second = asyncio.run(run())
    assert first.plaintext == TS
    assert second.plaintext == b"not encrypted"
    assert threads and threading.main_thread() not in threads


def test_wrong_cloud_password_is_reported_to_the_receiver():
    s = _session()
    other = AESHelper(b"admin", b"nonce", b"wrong", b"", EncryptionMethod.MD5)

    async def run():
        s._reader = asyncio.StreamReader()
        s._reader.feed_data(_response(other.encrypt(TS)))
        s._sessions[7] = asyncio.Queue()
        s._started = True
        task = asyncio.ensure_future(s._device_response_handler_loop())
        resp = await asyncio.wait_for(s._sessions[7].get(), 2)
        task.cancel()
        return resp

    resp = asyncio.run(run())
    assert isinstance(resp.plaintext, ValueError)
    assert "cloud password" in str(resp.plaintext)


def test_audio_is_searched_in_a_worker_thread(monkeypatch):
    s = _session()
    threads = []
    real = HttpMediaSession._find_audio

    def find_audio(tsReader, plaintext):
        threads.append(threading.current_thread())
        return real(tsReader, plaintext)

    monkeypatch.setattr(HttpMediaSession, "_find_audio", staticmethod(find_audio))

    async def run():
        s._reader = asyncio.StreamReader()
        s._reader.feed_data(_response(s._aes.encrypt(TS)))
        s._sessions[7] = asyncio.Queue()
        s._started = True
        handler = asyncio.ensure_future(s._device_response_handler_loop())
        stream = s.transceive(b"", mimetype="video/mp2t", session=7, no_data_timeout=2)
        resp = await asyncio.wait_for(stream.__anext__(), 2)
        await stream.aclose()
        handler.cancel()
        return resp

    resp = asyncio.run(run())
    assert (resp.audioPayloadType, resp.audioPayload) == (PayloadType.PCMA, SAMPLES)
    assert threads and threading.main_thread() not in threads


KEY_EXCHANGE = (
    b'Key-Exchange: cipher="AES_128_CBC" username="%s" padding="PKCS7_16" '
    b'algorithm="MD5" nonce="0123456789abcdef"%s\r\n'
    b"Content-Type: multipart/mixed;boundary=--device-stream-boundary--\r\n\r\n"
)


def _open_session(*replies, super_secret_key=""):
    """Open a session against a server sending `replies`, one per request received."""
    requests = []

    async def serve(reader, writer):
        for reply in replies:
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(reply)
            await writer.drain()
        await reader.read()
        writer.close()

    async def run():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        s = HttpMediaSession(
            "127.0.0.1", "cloud", super_secret_key, EncryptionMethod.MD5, port=port
        )
        try:
            await asyncio.wait_for(s.start(), 5)
            assert s.started
        finally:
            await s.close()
            server.close()
        return s

    return asyncio.run(run()), requests


@pytest.mark.parametrize("super_secret_key", ["", "custom"])
def test_session_opens_when_the_camera_sends_no_challenge(super_secret_key):
    # Reply of a C200 (firmware 1.3.11) set up without a TP-Link account.
    s, requests = _open_session(
        b"HTTP/1.1 200 OK\r\n" + KEY_EXCHANGE % (b"none", b' encrypt_type="3"'),
        super_secret_key=super_secret_key,
    )
    camera = AESHelper(
        b"none",
        b"0123456789abcdef",
        b"",
        (super_secret_key or DEFAULT_SUPER_SECRET_KEY).encode(),
        EncryptionMethod.MD5,
    )
    assert len(requests) == 1
    assert b"Authorization" not in requests[0]
    assert s._aes.decrypt(camera.encrypt(TS)) == TS


def test_error_without_challenge_is_reported():
    with pytest.raises(HttpStatusCodeException):
        _open_session(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")


def test_session_answers_the_digest_challenge():
    s, requests = _open_session(
        b"HTTP/1.1 401 Unauthorized\r\n"
        b'WWW-Authenticate: Digest realm="TP-Link IP-Camera",nonce="abc",'
        b'opaque="def"\r\n\r\n',
        b"HTTP/1.1 200 OK\r\n" + KEY_EXCHANGE % (b"admin", b""),
    )
    assert len(requests) == 2
    assert b"Authorization: Digest" in requests[1]
    assert s._aes.decrypt(s._aes.encrypt(TS)) == TS
