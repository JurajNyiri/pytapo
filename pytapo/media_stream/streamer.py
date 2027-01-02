import json
import os
import asyncio
import subprocess
import sys
from array import array

from rtp import PayloadType

from ._utils import StreamType, media_output_path

HLS_TIME = 1
HLS_LIST_SIZE = 3
HLS_FLAGS = "delete_segments+append_list"
MAX_VIDEO_BUFFER = 8 * 1024 * 1024
DEFAULT_AUDIO_RATE = 16000


def _g711_samples(mulaw):
    """16-bit sample of each G.711 code (ITU-T G.711)."""
    samples = []
    for code in range(256):
        code ^= 0xFF if mulaw else 0x55
        segment = (code & 0x70) >> 4
        step = code & 0x0F
        if mulaw:
            sample = (((step << 3) + 0x84) << segment) - 0x84
            samples.append(-sample if code & 0x80 else sample)
        else:
            sample = (step << 4) + 8
            if segment:
                sample = (sample + 0x100) << (segment - 1)
            samples.append(sample if code & 0x80 else -sample)
    return samples


G711_SAMPLES = {
    PayloadType.PCMA: _g711_samples(mulaw=False),
    PayloadType.PCMU: _g711_samples(mulaw=True),
}


class Streamer:
    """
    In case of multiple streams (different lens) available on device, device sends them all in separate video streams.
    When using this for example in vlc, use
    ff_args={
        "-map-video": "0:v:1",
    } for the other stream, main is on 0:v:1
    """

    def __init__(
        self,
        tapo,
        logFunction=None,
        outputDirectory="./",
        removeFilesInOutputDirectory=False,
        quality="HD",
        window_size=None,
        fileName=None,
        logLevel="debug",
        probeSize=32,
        analyzeDuration=0,
        includeAudio=False,
        mode="pipe",
        ff_args=None,
        preview_params=None,
        device_id=None,
        channels=None,
        streams=None,
        resolutions=None,
        audio=None,
        ignore_limit=None,
        no_data_timeout=10.0,
    ):
        self.no_data_timeout = no_data_timeout
        self.currentAction = "Idle"
        self.logFunction = logFunction
        self.tapo = tapo
        self.fileName = fileName or "stream_output.m3u8"
        self.outputDirectory = outputDirectory
        self.window_size = int(window_size) if window_size else 50
        self.stream_task = None
        self.streamProcess = None
        self.quality = quality
        self.running = False
        self.logLevel = logLevel
        self.probeSize = probeSize
        self.analyzeDuration = analyzeDuration
        self.includeAudio = includeAudio
        self.mode = mode.lower()
        self.removeFilesInOutputDirectory = removeFilesInOutputDirectory
        self.audio_r = None
        self.audio_w = None
        self.audio_format = None
        self.audio_rate = None
        self._audio_rate_reported = False
        self._ts_buffer = bytearray()
        self._audio_buffer = bytearray()
        self.ff_args = ff_args or {}
        self.preview_params = preview_params or {}
        self.device_id = device_id
        self.channels = channels
        self.streams = streams
        self.resolutions = resolutions
        self.audio = audio
        self.ignore_limit = ignore_limit

    @staticmethod
    def _normalize_list(value):
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    def _build_preview_payload(self):
        preview = {
            "audio": ["default"],
            "channels": [0],
            "resolutions": [self.quality],
        }

        if self.audio is not None:
            preview["audio"] = self._normalize_list(self.audio)
        if self.channels is not None:
            preview["channels"] = self._normalize_list(self.channels)
        if self.streams is not None:
            preview["streams"] = self._normalize_list(self.streams)
        if self.resolutions is not None:
            preview["resolutions"] = self._normalize_list(self.resolutions)
        if self.device_id:
            preview["deviceId"] = self.device_id
        if self.ignore_limit is not None:
            preview["ignore_limit"] = self.ignore_limit
        if self.preview_params:
            preview.update(self.preview_params)

        return {
            "type": "request",
            "seq": 1,
            "params": {
                "preview": preview,
                "method": "get",
            },
        }

    async def _init_audio_params(self):
        if not self.includeAudio:
            return
        if self.audio_format is not None and self.audio_rate is not None:
            return

        # The codec is only known once the camera sends audio, after FFmpeg has
        # started: FFmpeg gets decoded audio, always in the same format.
        self.audio_format = "s16le"
        self.audio_rate = DEFAULT_AUDIO_RATE

        try:
            loop = asyncio.get_event_loop()
            audio_config = await loop.run_in_executor(None, self.tapo.getAudioConfig)
            microphone = audio_config.get("audio_config", {}).get("microphone", {})
            self.audio_rate = int(microphone["sampling_rate"]) * 1000
            self._audio_rate_reported = True
        except Exception:
            # not reported: _decode_audio assumes the usual rate of the codec
            pass

    def _decode_audio(self, data, payload_type):
        """Decode G.711 to the PCM announced to FFmpeg."""
        table = G711_SAMPLES[payload_type]
        pcm = array("h", (table[code] for code in data))
        if payload_type == PayloadType.PCMA and not self._audio_rate_reported:
            # Same defaults as Convert: PCMU is 16kHz (newer firmware), PCMA 8kHz.
            pcm = array("h", (sample for sample in pcm for _ in range(2)))
        if sys.byteorder == "big":
            pcm.byteswap()
        return pcm.tobytes()

    async def start(self, stdout=subprocess.PIPE):
        outputPath = None
        if self.mode == "hls":
            outputPath = media_output_path(self.outputDirectory, self.fileName)
        self.currentAction = "FFMpeg Starting"

        if self.mode == "hls":

            def prepare_output():
                os.makedirs(self.outputDirectory, exist_ok=True)
                if self.removeFilesInOutputDirectory:
                    for f in os.listdir(self.outputDirectory):
                        os.remove(os.path.join(self.outputDirectory, f))

            await asyncio.to_thread(prepare_output)

        if self.includeAudio:
            await self._init_audio_params()

        cmd = [
            "ffmpeg",
            "-loglevel",
            self.ff_args.get("-loglevel", f"{self.logLevel}"),
            "-probesize",
            self.ff_args.get("-probesize", f"{self.probeSize}"),
            "-analyzeduration",
            self.ff_args.get("-analyzeduration", f"{self.analyzeDuration}"),
            "-f",
            "mpegts",
            "-i",
            "pipe:0",
        ]

        if "-frames:v" in self.ff_args:
            cmd += [
                "-frames:v",
                self.ff_args["-frames:v"],
            ]

        pass_fds = ()
        video_map = self.ff_args.get("-map-video", "0:v:0")
        audio_map = self.ff_args.get("-map-audio", "1:a:0")

        if self.includeAudio:
            self.audio_r, self.audio_w = os.pipe()
            os.set_blocking(self.audio_w, False)
            pass_fds = (self.audio_r,)
            cmd += [
                "-probesize",
                "32",
                "-analyzeduration",
                "1",
                "-f",
                self.audio_format,
                "-ar",
                f"{self.audio_rate}",
                "-i",
                f"/dev/fd/{self.audio_r}",
                "-map",
                video_map,
                "-map",
                audio_map,
                "-c:v",
                self.ff_args.get("-c:v", "copy"),
            ]
            if "-vsync" in self.ff_args:
                cmd += [
                    "-vsync",
                    self.ff_args["-vsync"],
                ]
            cmd += [
                "-c:a",
                self.ff_args.get("-c:a", "aac"),
                "-b:a",
                self.ff_args.get("-b:a", "128k"),
            ]
        else:
            cmd += ["-map", video_map]
            if "-vsync" in self.ff_args:
                cmd += [
                    "-vsync",
                    self.ff_args["-vsync"],
                ]
            cmd += ["-c:v", self.ff_args.get("-c:v", "copy")]

        if self.mode == "hls":
            cmd += [
                "-f",
                self.ff_args.get("-f", "hls"),
                "-hls_time",
                f"{HLS_TIME}",
                "-hls_list_size",
                f"{HLS_LIST_SIZE}",
                "-hls_flags",
                HLS_FLAGS,
                outputPath,
            ]
        else:
            cmd += [
                "-f",
                self.ff_args.get("-f", "mpegts"),
                "pipe:1",
            ]

        self.streamProcess = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=subprocess.PIPE,
            stdout=stdout,
            stderr=subprocess.PIPE,
            pass_fds=pass_fds,
            # ffmpeg can emit very long stderr lines (a single warning/error with
            # no newline). The default StreamReader limit is 64 KiB, which makes
            # readline() raise ValueError on such a line; give it more headroom.
            limit=2**20,  # 1 MiB
        )

        if self.audio_r is not None:
            # ffmpeg has its own copy; ours would only leak.
            os.close(self.audio_r)
            self.audio_r = None

        asyncio.create_task(self._print_ffmpeg_logs(self.streamProcess.stderr))

        self.running = True
        if self.stream_task is None or self.stream_task.done():
            self.stream_task = asyncio.create_task(self._stream_to_ffmpeg())

        read_fd = None
        if self.mode == "pipe" and stdout == subprocess.PIPE:
            read_fd = self.streamProcess.stdout._transport.get_extra_info(
                "pipe"
            ).fileno()

        return {
            "ffmpegProcess": self.streamProcess,
            "streamProcess": self.stream_task,
            "read_fd": read_fd,
        }

    async def _print_ffmpeg_logs(self, stderr):
        while True:
            try:
                line = await stderr.readline()
            except ValueError:
                # An ffmpeg stderr line exceeded the StreamReader buffer limit.
                # asyncio's readline() discards the oversized data and raises
                # ValueError; skip that line and keep pumping logs instead of
                # letting this fire-and-forget task die with an unretrieved
                # exception (which crashes the log task and spams a traceback).
                continue
            if not line:
                break
            if self.logFunction is not None:
                self.logFunction(
                    {
                        "currentAction": self.currentAction,
                        "ffmpegLog": line.decode().strip(),
                    }
                )

    async def _stream_to_ffmpeg(self):
        try:
            mediaSession = await asyncio.to_thread(
                self.tapo.getMediaSession, StreamType.Stream
            )
            mediaSession.set_window_size(self.window_size)
            self.currentAction = "Streaming"

            async with mediaSession:
                payload = json.dumps(self._build_preview_payload())

                async for resp in mediaSession.transceive(
                    payload, no_data_timeout=self.no_data_timeout
                ):
                    if (
                        not self.running
                        or self.streamProcess.returncode is not None
                        or self.streamProcess.stdin.is_closing()
                    ):
                        break

                    if resp.mimetype != "video/mp2t":
                        continue

                    # Video – re‑assemble & byte‑align to 188‑byte TS cells
                    self._ts_buffer += resp.plaintext

                    # drop leading garbage until the first real sync byte (0x47)
                    while len(self._ts_buffer) >= 188 and self._ts_buffer[0] != 0x47:
                        pos = self._ts_buffer.find(0x47, 1)
                        if pos == -1:
                            # no sync byte in current buffer – wait for more data
                            self._ts_buffer.clear()
                            break
                        self._ts_buffer = self._ts_buffer[pos:]

                    # forward only full, correctly aligned 188‑byte packets
                    if self.streamProcess.stdin.is_closing():
                        return
                    size = len(self._ts_buffer) // 188 * 188
                    if size:
                        self.streamProcess.stdin.write(bytes(self._ts_buffer[:size]))
                        del self._ts_buffer[:size]

                    if self.includeAudio:
                        # FFmpeg opens video before its separate raw-audio input.
                        # Supply both without blocking the event loop on a full pipe.
                        if resp.audioPayload:
                            self._audio_buffer += self._decode_audio(
                                resp.audioPayload, resp.audioPayloadType
                            )
                        size = len(self._audio_buffer) // 160 * 160
                        if size:
                            await self._write_audio(bytes(self._audio_buffer[:size]))
                            del self._audio_buffer[:size]
                        # Waiting for video drain before audio is available can
                        # deadlock FFmpeg's input probing. Bound the buffer instead.
                        if (
                            self.streamProcess.stdin.transport.get_write_buffer_size()
                            > MAX_VIDEO_BUFFER
                        ):
                            raise BrokenPipeError("FFmpeg is not consuming video")

                    if not self.includeAudio:
                        try:
                            # If the consumer stops reading the pipe, ffmpeg output hangs.
                            # This causes ffmpeg to stop reading stdin, which makes drain()
                            # block forever. A timeout cleanly breaks the deadlock.
                            await asyncio.wait_for(
                                self.streamProcess.stdin.drain(), timeout=15.0
                            )
                        except (
                            ConnectionResetError,
                            BrokenPipeError,
                            ConnectionAbortedError,
                            asyncio.TimeoutError,
                        ):
                            self.running = False
                            break
        except (OSError, asyncio.TimeoutError) as err:
            if self.logFunction is not None:
                self.logFunction(
                    {"currentAction": self.currentAction, "streamError": repr(err)}
                )
        finally:
            self.running = False
            self.streamProcess.stdin.close()
            self._close_audio_pipe()

    async def _write_audio(self, data):
        """Wait for pipe capacity without blocking HA's event loop."""
        loop = asyncio.get_running_loop()
        fd = self.audio_w
        data = memoryview(data)
        async with asyncio.timeout(5):
            while data:
                try:
                    data = data[os.write(fd, data) :]
                except BlockingIOError:
                    ready = loop.create_future()

                    def writable():
                        if not ready.done():
                            ready.set_result(None)

                    loop.add_writer(fd, writable)
                    try:
                        await ready
                    finally:
                        loop.remove_writer(fd)

    def _close_audio_pipe(self):
        """Close the write end of the audio pipe, so ffmpeg sees the end of the audio."""
        if self.audio_w is not None:
            os.close(self.audio_w)
            self.audio_w = None

    async def stop(self):
        self.currentAction = "Stopping stream"
        self.running = False
        try:
            if self.stream_task:
                self.stream_task.cancel()
                try:
                    await self.stream_task
                except asyncio.CancelledError:
                    pass

        finally:
            # ffmpeg waits for the audio input to end before it exits, also on SIGTERM.
            self._close_audio_pipe()
            if self.audio_r is not None:
                os.close(self.audio_r)
                self.audio_r = None
            if self.streamProcess:
                # A paused asyncio stdout reader can otherwise keep wait()
                # pending even after FFmpeg exits. This stream is being stopped.
                stdout = getattr(self.streamProcess, "stdout", None)
                if stdout is not None:
                    stdout._transport.close()
                try:
                    self.streamProcess.terminate()
                    try:
                        await asyncio.wait_for(self.streamProcess.wait(), 3)
                    except TimeoutError:
                        self.streamProcess.kill()
                        await self.streamProcess.wait()
                except ProcessLookupError:
                    pass
                except OSError:
                    pass
