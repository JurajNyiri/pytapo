import asyncio
import hashlib
import json
import logging
import random
import warnings
import urllib.parse
from ..const import (
    CONNECTION_TIMEOUT,
    DEFAULT_SUPER_SECRET_KEY,
    EncryptionMethod,
)
from asyncio import StreamReader, StreamWriter, Task, Queue
from json import JSONDecodeError
from typing import Optional, Mapping, Generator, MutableMapping

from rtp import PayloadType

from ._utils import (
    generate_nonce,
    pwd_digest,
    parse_http_response,
    parse_http_headers,
)
from .crypto import AESHelper
from .error import (
    HttpStatusCodeException,
    KeyExchangeMissingException,
)
from .response import HttpMediaResponse
from .tsReader import TSReader

logger = logging.getLogger(__name__)


class HttpMediaSession:
    def __init__(
        self,
        ip: str,
        cloud_password: str,
        super_secret_key: str,
        encryptionMethod: EncryptionMethod,
        window_size=500,  # 500 is a sweet point for download speed
        port: int = 8800,
        username: str = "admin",
        multipart_boundary: bytes = b"--client-stream-boundary--",
        query_params: dict = {},
    ):
        self.ip = ip
        self.window_size = window_size
        self.cloud_password = cloud_password
        self.super_secret_key = super_secret_key or DEFAULT_SUPER_SECRET_KEY
        # Keep the transport-provided value as a fallback/API value, but do not
        # hash the media password yet. Port 8800 advertises its own preferred
        # hashing scheme in WWW-Authenticate.
        self.encryptionMethod = encryptionMethod
        self.hashed_password = None
        self.port = port
        self.username = username
        self.client_boundary = multipart_boundary

        self._started: bool = False
        self._response_handler_task: Optional[Task] = None

        self._auth_data: Mapping[str, str] = {}
        self._authorization: Optional[str] = None
        self._device_boundary = b"--device-stream-boundary--"
        self._key_exchange: Optional[str] = None
        self._aes: Optional[AESHelper] = None

        # Socket stream pair
        self._reader: Optional[StreamReader] = None
        self._writer: Optional[StreamWriter] = None

        self._sequence_numbers: MutableMapping[int, Queue] = {}
        self._sessions: MutableMapping[int, Queue] = {}
        self.query_params = query_params
        self.query_params_str = ""
        if any(query_params):
            self.query_params_str = f"?{urllib.parse.urlencode(query_params)}"

    @staticmethod
    def _get_media_encryption_method(auth_data: Mapping[str, str]):
        """Select the first cloud-password hash to try on port 8800.

        Streamd advertises encrypt_type="3" when it expects
        SHA256(cloud_password).hexdigest().upper(). Some firmware advertises
        this but only accepts MD5, so a 401 allows one MD5 retry. Older media
        servers omit encrypt_type and expect the legacy MD5-derived password.
        The challenge's algorithm="MD5" describes HTTP Digest, not this
        password prehash.
        """
        if auth_data.get("encrypt_type") == "3":
            return EncryptionMethod.SHA256
        return EncryptionMethod.MD5

    def set_window_size(self, window_size):
        self.window_size = window_size

    @property
    def started(self) -> bool:
        return self._started

    async def __aenter__(self):
        await self.start()
        return self

    async def start(self):
        async with asyncio.timeout(CONNECTION_TIMEOUT):
            await self._authenticate()

    async def _authenticate(self):
        try:
            await self._start()
        except HttpStatusCodeException as exc:
            if (
                exc.status_code != 401
                or self.encryptionMethod != EncryptionMethod.SHA256
            ):
                raise
            logger.debug(
                "Media stream rejected SHA256 authentication; retrying with MD5"
            )
            # The rejected connection may have a response body or be closed
            # by the camera. Obtain a fresh challenge on a new connection.
            await self._start(EncryptionMethod.MD5)

    async def _start(self, encryption_method=None):
        req_line = f"POST /stream{self.query_params_str} HTTP/1.1".encode()
        headers = {
            b"Content-Type": "multipart/mixed;boundary={}".format(
                self.client_boundary.decode()
            ).encode(),
            b"Connection": b"keep-alive",
            b"Content-Length": b"-1",
        }
        if self.query_params_str and "playerId" in self.query_params:
            headers[b"X-Client-UUID"] = self.query_params["playerId"].encode()
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.ip, self.port), timeout=CONNECTION_TIMEOUT
            )
            logger.debug("Connected to the media streaming server")

            # Step one: perform unauthenticated request
            await self._send_http_request(req_line, headers)

            data = await self._reader.readuntil(b"\r\n\r\n")
            res_line, headers_block = data.split(b"\r\n", 1)
            _, status_code, _ = parse_http_response(res_line)
            res_headers = parse_http_headers(headers_block)

            # A camera set up without a TP-Link account sends no challenge and
            # accepts the session at once.
            if "WWW-Authenticate" in res_headers:
                res_headers = await self._answer_challenge(
                    req_line, headers, res_headers, encryption_method
                )
            elif status_code != 200:
                raise HttpStatusCodeException(status_code)

            # Parse important HTTP headers
            if "Key-Exchange" not in res_headers:
                raise KeyExchangeMissingException

            boundary = None
            if "Content-Type" in res_headers:
                # noinspection PyBroadException
                try:
                    boundary = filter(
                        lambda chunk: chunk.startswith("boundary="),
                        res_headers["Content-Type"].split(";"),
                    ).__next__()
                    boundary = boundary.split("=")[1].encode()
                except Exception:
                    boundary = None
            if not boundary:
                warnings.warn(
                    "Server did not provide a multipart/mixed boundary."
                    + " Assuming default."
                )
            else:
                self._device_boundary = boundary

            # Prepare for AES decryption of content
            self._key_exchange = res_headers["Key-Exchange"]
            self._aes = AESHelper.from_keyexchange_and_password(
                self._key_exchange.encode(),
                self.cloud_password.encode(),
                self.super_secret_key.encode(),
                self.encryptionMethod,
            )

            logger.debug("AES key exchange performed")

            # Start the response handler in the background to shuffle
            # responses to the correct callers
            self._started = True
            self._response_handler_task = asyncio.create_task(
                self._device_response_handler_loop()
            )

        except BaseException:
            # Close the socket on cancellation as well as authentication errors.
            # noinspection PyBroadException
            try:
                await self._close_writer()
            except Exception:
                pass
            self._started = False
            raise

    async def _answer_challenge(
        self, req_line, headers, res_headers, encryption_method
    ):
        """Answer the digest challenge and return the headers of the response."""
        self._auth_data = {
            i[0].strip().replace('"', ""): i[1].strip().replace('"', "")
            for i in (
                j.split("=")
                for j in res_headers["WWW-Authenticate"].split(" ", 1)[1].split(",")
            )
        }
        self._auth_data.update(
            {
                "username": self.username,
                "cnonce": generate_nonce(24).decode(),
                "nc": "00000001",
                "qop": "auth",
            }
        )

        # Control transport and media authentication are independent. In
        # particular, a TPAP/V4 camera can still advertise encrypt_type="3"
        # on port 8800. Select the hash from the media challenge itself.
        self.encryptionMethod = (
            encryption_method
            if encryption_method is not None
            else self._get_media_encryption_method(self._auth_data)
        )
        self.hashed_password = pwd_digest(
            self.cloud_password.encode(), self.encryptionMethod
        ).decode()
        logger.debug(
            "Media stream password hashing method: %s",
            self.encryptionMethod,
        )

        challenge1 = hashlib.md5(
            ":".join(
                (self.username, self._auth_data["realm"], self.hashed_password)
            ).encode()
        ).hexdigest()
        challenge2 = hashlib.md5(b"POST:/stream").hexdigest()

        self._auth_data["response"] = hashlib.md5(
            b":".join(
                (
                    challenge1.encode(),
                    self._auth_data["nonce"].encode(),
                    self._auth_data["nc"].encode(),
                    self._auth_data["cnonce"].encode(),
                    self._auth_data["qop"].encode(),
                    challenge2.encode(),
                )
            )
        ).hexdigest()

        self._authorization = (
            'Digest username="{username}",realm="{realm}"'
            ',uri="/stream",algorithm=MD5,'
            'nonce="{nonce}",nc={nc},cnonce="{cnonce}",qop={qop},'
            'response="{response}",opaque="{opaque}"'.format(**self._auth_data).encode()
        )
        headers[b"Authorization"] = self._authorization

        logger.debug("Authentication data retrieved")

        # Step two: start actual communication
        await self._send_http_request(req_line, headers)

        # Ensure the request was successful
        data = await self._reader.readuntil(b"\r\n\r\n")
        res_line, headers_block = data.split(b"\r\n", 1)
        logger.debug("Before parsing http response")
        logger.debug(res_line)
        _, status_code, _ = parse_http_response(res_line)
        logger.debug("After parsing http response")
        if status_code != 200:
            raise HttpStatusCodeException(status_code)
        return parse_http_headers(headers_block)

    async def _send_http_request(
        self, delimiter: bytes, headers: Mapping[bytes, bytes]
    ):
        self._writer.write(delimiter + b"\r\n")
        for header, value in headers.items():
            self._writer.write(b": ".join((header, value)) + b"\r\n")
            await self._writer.drain()

        self._writer.write(b"\r\n")
        await self._writer.drain()

    def _decrypt(self, ciphertext):
        """Plaintext, or the exception to hand to the receiver (runs in a worker thread)."""
        try:
            return self._aes.decrypt(ciphertext)
        except ValueError as e:
            if "padding is incorrect" in e.args[0].lower():
                e = ValueError(
                    e.args[0]
                    + " - This usually means that"
                    + " the cloud password is incorrect."
                )
            return e
        except Exception as e:
            return e

    @staticmethod
    def _find_audio(tsReader, plaintext):
        """First complete audio packet of a response, or None (runs in a worker thread)."""
        tsReader.setBuffer(plaintext)
        pkt = tsReader.getPacket()
        if pkt and pkt.payloadType in (PayloadType.PCMA, PayloadType.PCMU):
            return pkt
        return None

    async def _device_response_handler_loop(self):
        logger.debug("Response handler is running")

        while self._started:
            session = None
            seq = None

            # We're only interested in what comes after it,
            # what's before and the boundary goes to the trash
            await self._reader.readuntil(self._device_boundary)

            logger.debug("Handling new server response")

            # Read and parse headers
            headers_block = await self._reader.readuntil(b"\r\n\r\n")
            headers = parse_http_headers(headers_block)
            mimetype = headers["Content-Type"]
            length = int(headers["Content-Length"])
            encrypted = bool(int(headers["X-If-Encrypt"]))

            if "X-Session-Id" in headers:
                session = int(headers["X-Session-Id"])
            if "X-Data-Sequence" in headers:
                seq = int(headers["X-Data-Sequence"])

            # Now we know the content length, let's read it and decrypt it
            json_data = None
            data = await self._reader.readexactly(length)
            if encrypted:
                ciphertext = data
                # Off the event loop: a download decrypts thousands of responses.
                plaintext = await asyncio.to_thread(self._decrypt, ciphertext)
            else:
                ciphertext = None
                plaintext = data

            queue: Optional[Queue] = None

            # JSON responses sometimes have the above info in the payload,
            # not the headers. Let's parse it.
            if mimetype == "application/json":
                try:
                    json_data = json.loads(plaintext.decode())
                    if "seq" in json_data:
                        seq = json_data["seq"]
                    if "params" in json_data and "session_id" in json_data["params"]:
                        session = int(json_data["params"]["session_id"])
                    elif (
                        "type" in json_data
                        and json_data["type"] == "notification"
                        and "params" in json_data
                        and "event_type" in json_data["params"]
                        and json_data["params"]["event_type"] == "stream_status"
                        and "status" in json_data["params"]
                        and json_data["params"]["status"] == "finished"
                        and len(self._sessions) > 0
                    ):
                        # use next queue item to inject this info, since no id session can be inferred
                        queue = next(iter(self._sessions.values()))
                except JSONDecodeError:
                    logger.warning("Unable to parse JSON sent from device")

            if (
                (queue is None)
                and (session is None)
                and (seq is None)
                or (
                    (session is not None)
                    and (session not in self._sessions)
                    and (seq is not None)
                    and (seq not in self._sequence_numbers)
                )
            ):
                logger.warning(
                    "Received response with no or invalid session information "
                    "(sequence {}, session {}), can't be delivered".format(seq, session)
                )
                continue

            # Move queue to use sessions from now on
            if (
                (queue is None)
                and (session is not None)
                and (seq is not None)
                and (session not in self._sessions)
                and (seq in self._sequence_numbers)
            ):
                queue = self._sequence_numbers.pop(seq)
                self._sessions[session] = queue
            elif (session is not None) and (session in self._sessions):
                queue = self._sessions[session]

            if queue is None:
                raise AssertionError("BUG! Queue not retrieved and not caught earlier")

            response_obj = HttpMediaResponse(
                seq=seq,
                session=session,
                headers=headers,
                encrypted=encrypted,
                mimetype=mimetype,
                ciphertext=ciphertext,
                plaintext=plaintext,
                json_data=json_data,
                audioPayload=b"",
                audioPayloadType=None,
            )

            if seq is not None and seq % self.window_size == 0:  # never ack live stream
                data = {
                    "type": "notification",
                    "params": {"event_type": "stream_sequence"},
                }
                data = json.dumps(data, separators=(",", ":")).encode()
                headers = {}
                headers[b"X-Session-Id"] = str(session).encode()
                headers[b"X-Data-Received"] = str(
                    self.window_size * (seq // self.window_size)
                ).encode()
                headers[b"Content-Length"] = str(len(data)).encode()
                logger.debug("Sending acknowledgement...")

                await self._send_http_request(b"--" + self.client_boundary, headers)
                chunk_size = 4096
                for i in range(0, len(data), chunk_size):
                    self._writer.write(data[i : i + chunk_size])
                    await self._writer.drain()

            logger.debug(
                (
                    "{} response of type {} processed (sequence {}, session {})"
                    ", dispatching to queue {}"
                ).format(
                    "Encrypted" if encrypted else "Plaintext",
                    mimetype,
                    seq,
                    session,
                    id(queue),
                )
            )

            await queue.put(response_obj)

    async def send_audio(self, data: bytes, session: int):
        """Write a speaker MPEG-TS chunk without waiting for a response."""
        if not self._started or session not in self._sessions:
            raise RuntimeError("Media session is not open")
        part = b"\r\n".join(
            (
                b"--" + self.client_boundary,
                b"Content-Type: audio/mp2t",
                b"X-If-Encrypt: 0",
                f"X-Session-Id: {session}".encode(),
                f"Content-Length: {len(data)}".encode(),
                b"",
                data,
            )
        )
        self._writer.write(part)
        await self._writer.drain()

    async def transceive(
        self,
        data: str,
        mimetype: str = "application/json",
        session: int = None,
        encrypt: bool = False,
        no_data_timeout=CONNECTION_TIMEOUT,
    ) -> Generator[HttpMediaResponse, None, None]:
        sequence = None
        queue = None
        tsReader = TSReader()

        if mimetype != "application/json" and session is None:
            raise ValueError("Non-JSON streams must always be bound to a session")

        if mimetype == "application/json":
            j = json.loads(data)
            if "type" in j and j["type"] == "request":
                # Use random high sequence number to avoid collisions
                # with sequence numbers from server in queue

                # dispatching
                sequence = random.randint(1000, 0x7FFF)
                j["seq"] = sequence
            data = json.dumps(j, separators=(",", ":"))

        if (
            (sequence is None)
            and (session is None)
            or (session is not None and session not in self._sessions)
        ):
            raise ValueError(
                "Data is not a request and no existing session has been found"
            )

        if session is not None:
            queue = self._sessions[session]
        if sequence is not None:
            queue = asyncio.Queue(128)
            self._sequence_numbers[sequence] = queue

        if type(data) == str:
            data = data.encode()

        headers = {
            b"Content-Type": mimetype.encode(),
        }

        if encrypt:
            data = self._aes.encrypt(data)
            headers[b"X-If-Encrypt"] = b"1"

        headers[b"Content-Length"] = str(len(data)).encode()

        if mimetype != "application/json":
            headers[b"X-If-Encrypt"] = str(
                int(encrypt)
            ).encode()  # Always sent if data is not JSON
            if session is not None:
                headers[b"X-Session-Id"] = str(
                    session
                ).encode()  # If JSON, session is included in the payload

        if self.window_size is not None:
            headers[b"X-Data-Window-Size"] = str(self.window_size).encode()

        await self._send_http_request(b"--" + self.client_boundary, headers)

        chunk_size = 4096

        for i in range(0, len(data), chunk_size):
            self._writer.write(data[i : i + chunk_size])
            await self._writer.drain()

        self._writer.write(b"\r\n")
        await self._writer.drain()

        logger.debug(
            (
                "{} request of type {} sent (sequence {}, session {})"
                ", expecting {} responses from queue {}"
            ).format(
                "Encrypted" if encrypt else "Plaintext",
                mimetype,
                sequence,
                session,
                self.window_size + 1,
                id(queue),
            )
        )

        try:
            while True:
                coro = queue.get()
                if no_data_timeout is not None:
                    try:
                        resp: HttpMediaResponse = await asyncio.wait_for(
                            coro, timeout=no_data_timeout
                        )
                    except asyncio.exceptions.TimeoutError:
                        print(
                            "Server did not send a new chunk in {} sec (sequence {}"
                            ", session {}), assuming the stream is over".format(
                                no_data_timeout, sequence, session
                            )
                        )
                        logger.debug(
                            "Server did not send a new chunk in {} sec (sequence {}"
                            ", session {}), assuming the stream is over".format(
                                no_data_timeout, sequence, session
                            )
                        )
                        break
                else:
                    # No timeout, the user needs to cancel this externally
                    resp: HttpMediaResponse = await coro
                logger.debug("Got one response from queue {}".format(id(queue)))
                if resp.session is not None:
                    session = resp.session
                if resp.encrypted and isinstance(resp.plaintext, Exception):
                    raise resp.plaintext

                # JPEG snapshots and JSON messages are not MPEG-TS packets.
                if resp.mimetype == "video/mp2t":
                    # Off the event loop; responses of one stream are handled one
                    # after another, so tsReader is never used by two threads.
                    pkt = await asyncio.to_thread(
                        self._find_audio, tsReader, resp.plaintext
                    )
                    if pkt:
                        resp.audioPayload = pkt.payload
                        resp.audioPayloadType = pkt.payloadType

                yield resp

        finally:
            # Drain the queue before removing references to ensure all
            # HttpMediaResponse objects are released and can be garbage
            # collected. Without this, items sitting in queue._queue
            # (a deque) are permanently stranded in memory.
            if queue is not None:
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

            # Ensure the queue is deleted even if the coroutine is canceled externally
            if session in self._sessions:
                del self._sessions[session]
            if sequence is not None and sequence in self._sequence_numbers:
                del self._sequence_numbers[sequence]

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def close(self):
        if self._started:
            self._started = False

            # Cancel the response handler and WAIT for it to fully stop.
            # Without awaiting, the task may still be suspended inside
            # queue.put() when we drain below, leading to residual objects.
            self._response_handler_task.cancel()
            try:
                await self._response_handler_task
            except (asyncio.CancelledError, Exception):
                pass

            # Close the writer
            await self._close_writer()

            # Drain all queues that were never fully consumed.
            # Any HttpMediaResponse objects sitting in these queues would
            # otherwise be permanently stranded in memory.
            for queue in list(self._sessions.values()):
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            self._sessions.clear()

            for queue in list(self._sequence_numbers.values()):
                while not queue.empty():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            self._sequence_numbers.clear()

    async def _close_writer(self):
        if self._writer is None:
            return
        self._writer.close()
        try:
            async with asyncio.timeout(3):
                await self._writer.wait_closed()
        except (TimeoutError, OSError):
            self._writer.transport.abort()
