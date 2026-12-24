#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""One Realita performance, published into a LiveKit room as one participant.

The performer holds one hub realtime session, receives the performance through
a receive-only media tap (a bundled Node.js program), decodes it and publishes
a camera and a microphone track from the room's local participant.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import shutil
import statistics
import struct
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import av
import numpy as np
from livekit import rtc

from ..realtime import DEFAULT_BASE_URL, _realtime_url
from ._media import AUDIO_CLOCK, VIDEO_CLOCK, H264Assembler, MediaClock, parse_rtp

logger = logging.getLogger("urun_livekit")

DEFAULT_MODEL = "sensenova-realita-v1:fp8"

# Built from realita-tap/ when the package is built.
TAP = Path(__file__).with_name("tap.bundle.mjs")
_NODE_MAJOR = 22
# All the Node.js processes get from this process's environment: what finding and
# running node needs, and none of the caller's keys or tokens.
_NODE_ENV = ("PATH", "HOME", "SYSTEMROOT", "TMPDIR", "NODE_EXTRA_CA_CERTS")
_VIDEO_RTP, _AUDIO_RTP, _EVENT = 1, 2, 3
# Frame rates the playout queues are sized for.
_VIDEO_FPS_MAX, _AUDIO_FPS = 30, 50


def _node_env() -> dict[str, str]:
    return {name: os.environ[name] for name in _NODE_ENV if name in os.environ}


# RMS of 16-bit samples above which the performance counts as speaking.
_SPEECH_RMS = 500
# Silence that ends a spoken line.
_SPEECH_GAP = 1.2
# Silence that ends lines queued together while some are still to be spoken.
_LINES_GAP = 4.0
# A direction takes effect on Realita's next 17-frame chunk (0.71 s), so speech
# heard sooner than this after an interruption is still the old line.
_CUT_MIN = 0.7
# Silence, after that, which shows that the interrupted speech is over.
_CUT_QUIET = 0.3
# Seconds without a packet on either track after which the media has stopped:
# Realita sends both all the time, silent or not.
_MEDIA_GAP = 5
# lip_sync: Realita takes the audio that drives it as 24 kHz mono PCM16, one
# 17-frame chunk at a time, and plays silence for samples that are not there yet.
_DRIVE_RATE = 24000
_DRIVE_CHUNK = 17 / 24
# How far ahead of realtime that audio is sent: enough for the next chunk and a
# late packet. What has been sent cannot be taken back after an interruption.
_DRIVE_LEAD = 1.2
# Silence sent after an interruption, so that the meter hears where the old
# speech ends (_CUT_QUIET) before a new reply starts.
_DRIVE_GAP = 0.6


class RealitaError(RuntimeError):
    """The performance cannot start or cannot go on."""


class Trace:
    """Named instants in seconds since the start, and playout counters."""

    def __init__(self) -> None:
        self._origin = time.monotonic()
        self._started_at = time.time()
        self.events: list[dict[str, object]] = []
        self.counters: dict[str, int] = {}
        self.decode_ms: list[float] = []

    def mark(self, name: str, **fields: object) -> None:
        at = round(time.monotonic() - self._origin, 3)
        self.events.append({"t": at, "event": name, **fields})
        logger.info("realita %8.3f %s %s", at, name, fields or "")

    def count(self, name: str, step: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + step

    def report(self) -> dict[str, object]:
        report: dict[str, object] = {
            # Unix time of t=0, to line this trace up with another record.
            "started_at": round(self._started_at, 3),
            "events": list(self.events),
            "counters": dict(self.counters),
        }
        if len(self.decode_ms) > 1:
            cuts = statistics.quantiles(self.decode_ms, n=20)
            report["video_decode_ms"] = {"p50": round(cuts[9], 1), "p95": round(cuts[18], 1)}
        return report


class Playout:
    """Hands decoded frames to the room at their media time plus a fixed delay.

    Both tracks use one delay and one timeline, which keeps them in sync. The
    queue is bounded: when the room cannot keep up, the oldest frame is dropped.
    """

    def __init__(
        self,
        emit: Callable[[object], Awaitable[None]],
        *,
        delay: float,
        limit: int,
        on_drop: Callable[[], None],
    ) -> None:
        self._emit = emit
        self._delay = delay
        self._queue: asyncio.Queue[tuple[float, object]] = asyncio.Queue(limit)
        self._on_drop = on_drop

    def put(self, seconds: float, frame: object) -> None:
        if self._queue.full():
            self._queue.get_nowait()
            self._on_drop()
        self._queue.put_nowait((seconds, frame))

    def replace(self, change: Callable[[object], object]) -> None:
        """Change the frames that are still waiting, keeping their times."""
        for _ in range(self._queue.qsize()):
            seconds, frame = self._queue.get_nowait()
            self._queue.put_nowait((seconds, change(frame)))

    async def run(self) -> None:
        while True:
            seconds, frame = await self._queue.get()
            wait = seconds + self._delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            await self._emit(frame)


class RoomPublisher:
    """A camera and a microphone track on the room's local participant."""

    def __init__(self, room: rtc.Room, trace: Trace, *, video_bitrate: int, fps: int) -> None:
        self._room = room
        self._trace = trace
        self._bitrate = video_bitrate
        self._fps = fps
        self._video: rtc.VideoSource | None = None
        self._audio: rtc.AudioSource | None = None
        self._published: list[str] = []

    async def video(self, frame: object) -> None:
        assert isinstance(frame, rtc.VideoFrame)
        if self._video is None:
            self._video = rtc.VideoSource(frame.width, frame.height)
            track = rtc.LocalVideoTrack.create_video_track("realita-video", self._video)
            options = rtc.TrackPublishOptions(
                source=rtc.TrackSource.SOURCE_CAMERA,
                simulcast=False,
                video_encoding=rtc.VideoEncoding(
                    max_bitrate=self._bitrate, max_framerate=self._fps
                ),
            )
            publication = await self._room.local_participant.publish_track(track, options)
            self._published.append(publication.sid)
            self._trace.mark("video_published", width=frame.width, height=frame.height)
        self._video.capture_frame(frame)

    def clear_audio(self) -> None:
        """Drop the audio handed to LiveKit and not yet sent."""
        if self._audio is not None:
            self._audio.clear_queue()

    async def audio(self, frame: object) -> None:
        assert isinstance(frame, rtc.AudioFrame)
        if self._audio is None:
            self._audio = rtc.AudioSource(
                frame.sample_rate, frame.num_channels, queue_size_ms=200
            )
            track = rtc.LocalAudioTrack.create_audio_track("realita-audio", self._audio)
            options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            publication = await self._room.local_participant.publish_track(track, options)
            self._published.append(publication.sid)
            self._trace.mark("audio_published")
        await self._audio.capture_frame(frame)

    async def close(self) -> None:
        """Take the tracks out of the room and free the native sources; left to
        interpreter exit, the LiveKit runtime can abort the process."""
        published, self._published = self._published, []
        for sid in published:
            if self._room.isconnected():
                try:
                    await self._room.local_participant.unpublish_track(sid)
                except Exception as error:  # teardown goes on whatever the room says
                    logger.warning("could not unpublish a Realita track: %s", error)
        if self._audio is not None:
            await self._audio.aclose()
        if self._video is not None:
            await self._video.aclose()


class SpeechMeter:
    """Where spoken lines start and end in the received audio.

    After :meth:`cut` the audio still to come is the interrupted speech, to be
    muted: ``cutting`` stays set until that speech has stopped and
    :meth:`resume` announces a new line.
    """

    def __init__(self, trace: Trace) -> None:
        self._trace = trace
        self.last_voice = 0.0
        # Frames that carried speech, to tell one line's end from the next one's.
        self.voiced = 0
        self.speaking = False
        self.started = asyncio.Event()
        self.ended = asyncio.Event()
        self.cuts = 0
        self.cutting = False
        self._cut_at = 0.0
        self._cut_min = _CUT_MIN
        self._quiet_since: float | None = None
        self._quiet = False
        self._resume = False

    def arm(self) -> None:
        self.started.clear()
        self.ended.clear()

    def cut(self, now: float, ahead: float = 0.0) -> None:
        """Mute from ``now``; ``ahead`` seconds of the old speech are still to come."""
        self.cuts += 1
        self.cutting = True
        self._cut_at = now
        self._cut_min = _CUT_MIN + ahead
        self._quiet_since = None
        self._quiet = self._resume = False
        self.speaking = False
        # Whoever waits for the interrupted line is done with it.
        self.started.set()
        self.ended.set()

    def resume(self) -> None:
        self._resume = True
        if self._quiet:
            self.cutting = False

    def push(self, pcm: np.ndarray, now: float) -> None:
        rms = float(np.sqrt(np.mean(np.square(pcm, dtype=np.float64)))) if pcm.size else 0.0
        if self.cutting:
            self._await_quiet(rms, now)
        elif rms >= _SPEECH_RMS:
            self.last_voice = now
            self.voiced += 1
            if not self.speaking:
                self.speaking = True
                self._trace.mark("speech_start")
                self.started.set()
        elif self.speaking and now - self.last_voice >= _SPEECH_GAP:
            self.end(now)

    def end(self, now: float) -> None:
        if self.speaking:
            self.speaking = False
            self._trace.mark("speech_end", last_voice_ago=round(now - self.last_voice, 2))
            self.ended.set()

    def _await_quiet(self, rms: float, now: float) -> None:
        if self._quiet:
            return
        if rms >= _SPEECH_RMS:
            self.last_voice = now
            self._quiet_since = None
        elif now - self._cut_at < self._cut_min:
            self._quiet_since = None
        elif self._quiet_since is None:
            self._quiet_since = now
        elif now - self._quiet_since >= _CUT_QUIET:
            self._quiet = True
            # How long the interrupted speech went on arriving.
            tail = max(0.0, self.last_voice - self._cut_at)
            self._trace.mark("speech_cut", after=round(tail, 2))
            if self._resume:
                self.cutting = False


class Receiver:
    """The media tap process: turns RTP into decoded, timed frames."""

    def __init__(
        self,
        trace: Trace,
        video: Playout,
        audio: Playout,
        speech: SpeechMeter,
        *,
        node: str,
        reorder: float,
        backlog: int,
    ) -> None:
        self._trace = trace
        self._video_out = video
        self._audio_out = audio
        self._speech = speech
        self._node = node
        self._process: asyncio.subprocess.Process | None = None
        self._assembler = H264Assembler(reorder)
        self._clocks = {"video": MediaClock(VIDEO_CLOCK), "audio": MediaClock(AUDIO_CLOCK)}
        self._local_minus_ntp: float | None = None
        self._h264 = av.CodecContext.create("h264", "r")
        self._opus = av.CodecContext.create("libopus", "r")
        self._opus.sample_rate = AUDIO_CLOCK
        self._opus.layout = "stereo"
        self._resampler = av.AudioResampler(format="s16", layout="stereo", rate=AUDIO_CLOCK)
        self._decoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="h264")
        # Encoded pictures waiting for the decoder.
        self._units: asyncio.Queue = asyncio.Queue(backlog)
        # Set when pictures were skipped: the decoder resumes at a keyframe.
        self._await_keyframe = False
        self._last_audio: int | None = None
        self._last_pli = 0.0
        self._packets = 0
        self.first_video = asyncio.Event()

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            self._node,
            str(TAP),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env=_node_env(),
        )

    def _command(self, message: dict[str, object]) -> None:
        assert self._process is not None and self._process.stdin is not None
        if not self._process.stdin.is_closing():
            self._process.stdin.write(json.dumps(message).encode() + b"\n")

    def grant(self, sfu: dict[str, object]) -> None:
        # A receive-only grant, when the hub mints one, is all this process needs.
        token = sfu.get("viewer_token") or sfu.get("token")
        self._command({"grant": {**sfu, "token": token}})

    def _request_keyframe(self) -> None:
        now = time.monotonic()
        if now - self._last_pli >= 0.5:
            self._last_pli = now
            self._trace.count("pli")
            self._command({"pli": True})

    async def read(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        stream = self._process.stdout
        try:
            while True:
                kind, size = struct.unpack(">BI", await stream.readexactly(5))
                payload = await stream.readexactly(size)
                if kind != _EVENT:
                    self._packets += 1
                if kind == _VIDEO_RTP:
                    self._video_packet(payload)
                elif kind == _AUDIO_RTP:
                    self._audio_packet(payload)
                elif kind == _EVENT:
                    self._event(json.loads(payload))
        except asyncio.IncompleteReadError:
            raise RealitaError("media tap exited") from None

    async def watch(self) -> None:
        """Raise once media that had begun no longer arrives."""
        await self.first_video.wait()
        seen, quiet = self._packets, 0
        while quiet < _MEDIA_GAP:
            # Counts turns of this loop, so that a loop that was held up is not
            # taken for media that stopped.
            await asyncio.sleep(1)
            quiet = quiet + 1 if self._packets == seen else 0
            seen = self._packets
        raise RealitaError(f"Realita's media stopped: nothing arrived for {_MEDIA_GAP} s")

    def _event(self, message: dict) -> None:
        name = message.get("event")
        if name == "sr":
            if self._local_minus_ntp is None:
                self._local_minus_ntp = time.monotonic() - message["ntp"]
            clock = self._clocks[message["kind"]]
            if not clock.synchronized:
                self._trace.mark("sender_report", track=message["kind"])
            clock.sender_report(message["ntp"], message["rtp"], self._local_minus_ntp)
        elif name == "error":
            self._trace.mark("tap_error", message=message.get("message"))
        else:
            self._trace.mark(f"media_{name}", **{k: v for k, v in message.items() if k != "event"})

    def _video_packet(self, data: bytes) -> None:
        packet = parse_rtp(data)
        clock = self._clocks["video"]
        clock.arrival(packet.timestamp, time.monotonic())
        losses = self._assembler.losses
        units = self._assembler.push(packet)
        if self._assembler.losses != losses:
            self._trace.count("video_losses", self._assembler.losses - losses)
        if self._assembler.needs_keyframe or self._await_keyframe:
            self._request_keyframe()
        for unit in units:
            if self._units.full():
                # Decoding fell behind: skip ahead to the next keyframe.
                skipped = self._units.qsize()
                while not self._units.empty():
                    self._units.get_nowait()
                self._trace.count("video_units_dropped", skipped)
                self._trace.mark("video_backlog_dropped", units=skipped)
                self._await_keyframe = True
                self._request_keyframe()
            self._units.put_nowait(unit)

    def _decode(self, data: bytes) -> list[rtc.VideoFrame]:
        frames = []
        for frame in self._h264.decode(av.Packet(data)):
            pixels = frame.to_ndarray(format="yuv420p")
            frames.append(
                rtc.VideoFrame(
                    frame.width, frame.height, rtc.VideoBufferType.I420, pixels.tobytes()
                )
            )
        return frames

    async def decode_video(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            unit = await self._units.get()
            if self._await_keyframe:
                if not unit.keyframe:
                    self._trace.count("video_units_dropped")
                    continue
                self._await_keyframe = False
            started = time.monotonic()
            try:
                frames = await loop.run_in_executor(self._decoder, self._decode, unit.data)
            except av.error.FFmpegError as error:
                self._trace.count("video_decode_errors")
                logger.warning("H.264 decode failed: %s", error)
                self._await_keyframe = True
                self._request_keyframe()
                continue
            self._trace.decode_ms.append((time.monotonic() - started) * 1000)
            seconds = self._clocks["video"].seconds(unit.timestamp)
            for frame in frames:
                if not self.first_video.is_set():
                    self._trace.mark("first_video_frame")
                    self.first_video.set()
                self._trace.count("video_frames")
                self._video_out.put(seconds, frame)

    def _audio_packet(self, data: bytes) -> None:
        packet = parse_rtp(data)
        if self._last_audio is not None:
            step = (packet.sequence - self._last_audio) & 0xFFFF
            if step == 0 or step > 0x8000:
                self._trace.count("audio_late")
                return
            if step > 1:
                self._trace.count("audio_lost", step - 1)
        self._last_audio = packet.sequence
        if not packet.payload:
            return
        now = time.monotonic()
        clock = self._clocks["audio"]
        clock.arrival(packet.timestamp, now)
        for decoded in self._opus.decode(av.Packet(packet.payload)):
            for frame in self._resampler.resample(decoded):
                pcm = frame.to_ndarray().reshape(-1)
                if not self._trace.counters.get("audio_frames"):
                    self._trace.mark("first_audio_frame")
                self._trace.count("audio_frames")
                self._speech.push(pcm, now)
                if self._speech.cutting:
                    pcm = np.zeros_like(pcm)
                self._audio_out.put(
                    clock.seconds(packet.timestamp),
                    rtc.AudioFrame(pcm.tobytes(), AUDIO_CLOCK, 2, frame.samples),
                )

    async def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                # Closing stdin makes the tap leave the media room, then exit.
                await asyncio.wait_for(process.communicate(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
        self._decoder.shutdown(cancel_futures=True)


class HubSession:
    """One realtime session on the hub: admission, parameters, directions."""

    def __init__(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        trace: Trace,
        params: dict[str, object],
        on_media: Callable[[dict], None],
    ) -> None:
        self._ws = ws
        self._trace = trace
        self._params = params
        self._on_media = on_media
        self._cut = False  # whether the last entry sent was a cut
        self.created = asyncio.Event()
        self.media = asyncio.Event()

    async def read(self) -> None:
        async for message in self._ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            event = json.loads(message.data)
            kind = event.get("type")
            if kind == "session.queued":
                self._trace.mark(
                    "queued",
                    **{k: event[k] for k in ("position", "serving", "booting") if k in event},
                )
            elif kind == "session.created":
                self._trace.mark("session_created")
                self.created.set()
                await self._ws.send_json(
                    {"type": "session.update", "session": {"params": self._params}}
                )
            elif kind == "session.media":
                sfu = event.get("sfu") or {}
                if not self.media.is_set():
                    # The host names the region that serves the media; the
                    # path and token stay out of the trace.
                    host = urlsplit(str(sfu.get("url", ""))).hostname
                    self._trace.mark("session_media", sfu_host=host, gen=sfu.get("gen"))
                    self.media.set()
                self._on_media(sfu)
            elif kind == "error":
                detail = event.get("error") or {}
                raise RealitaError(f"hub error {detail.get('code')}: {detail.get('message')}")
        raise RealitaError(f"hub closed the session ({self._ws.close_code})")

    async def presence(self) -> None:
        # The hub replays frames sent while queued into the admitted session.
        await self.created.wait()
        while True:
            await asyncio.sleep(20)
            await self._ws.send_json({"type": "session.presence"})

    async def say(self, line: str) -> None:
        # Realita mutes what it speaks after a cut until it has been quiet a while
        # or a line replaces the cut. An appended line would be spoken unheard.
        replace, self._cut = self._cut, False
        await self._direct(replace, {"speech": "speak", "say": line})

    async def cut(self) -> None:
        """Replace every entry not yet spoken with silence, from the next chunk."""
        self._cut = True
        await self._direct(True, {"speech": "silent"})

    async def drive(self, pcm: bytes) -> None:
        """Send audio for the performance to speak, as 24 kHz mono PCM16."""
        await self._ws.send_json(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        )

    async def _direct(self, replace: bool, entry: dict[str, str]) -> None:
        await self._ws.send_json(
            {
                "type": "input_stream.append",
                "stream": "direction",
                "events": [{"replace": replace, "plan": [entry]}],
            }
        )


async def _require_node(node: str) -> str:
    """The path of a Node.js executable new enough for the media tap."""
    need = f"the Realita performer needs Node.js {_NODE_MAJOR} or newer"
    path = shutil.which(node)
    if path is None:
        raise RealitaError(f"{need}: {node!r} was not found on PATH")
    process = await asyncio.create_subprocess_exec(
        path, "--version", stdout=asyncio.subprocess.PIPE, env=_node_env()
    )
    output, _ = await process.communicate()
    version = output.decode(errors="replace").strip()
    major = version.removeprefix("v").split(".")[0]
    if process.returncode != 0 or not major.isdigit() or int(major) < _NODE_MAJOR:
        raise RealitaError(f"{need}: {path} reports {version or 'no version'}")
    return path


def _silent(frame: object) -> rtc.AudioFrame:
    assert isinstance(frame, rtc.AudioFrame)
    return rtc.AudioFrame.create(frame.sample_rate, frame.num_channels, frame.samples_per_channel)


def _reference(value: str | os.PathLike[str]) -> str:
    """An https or data URL as given; a local image file as a data URL."""
    text = os.fspath(value)
    if text.startswith(("https://", "data:")):
        return text
    mime = mimetypes.guess_type(text)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(Path(text).read_bytes()).decode()}"


class RealitaPerformer:
    """A Realita video performer in a LiveKit room (preview).

    ::

        performer = RealitaPerformer(reference_image="host.png", prompt="A friendly host.")
        await performer.start(room)          # a connected livekit.rtc.Room
        await performer.say("Hello.")        # returns when the line has been spoken
        await performer.aclose()             # ends the session and frees its seat

    A performer takes a Realita seat from :meth:`start` until :meth:`aclose`
    and runs one performance. It publishes a camera and a microphone track
    from the room's local participant and never connects or disconnects the
    room. It speaks the lines it is given; it does not listen to the room.
    :class:`RealitaVoice` makes it the voice of an agent that does.
    Needs Node.js 22 or newer on ``PATH``.

    With ``lip_sync=True`` the performer has no voice of its own: it speaks the
    audio that :class:`RealitaVoice` passes on from the agent, and :meth:`say`
    raises. Realita does not wait for a sentence to be written, so a reply
    starts sooner. Use a 480p resolution with it, for example
    ``params={"resolution": "864x480"}``.

    Args:
        reference_image: Who performs: an image file, an https URL or a data URL.
        prompt: How they perform (Realita's ``global_prompt``).
        api_key: A uRun organization API key; ``URUN_API_KEY`` when omitted.
        params: Further Realita session parameters, for example
            ``{"vsr": False}`` for 1344x768 instead of 1080p.
        model: The Realita model id.
        base_url: The HTTP API root ending in ``/v1``.
        queue_timeout: Seconds to wait in the queue for a seat.
        ready_timeout: Seconds from admission to the first picture.
        speech_timeout: Seconds a line may take to start, and again to end.
        playout_delay: Seconds of media held back to keep both tracks in sync
            and to wait for retransmitted video. It adds that much latency.
        lip_sync: Speak the agent's audio instead of generating speech from text
            (Realita's ``refa2v`` mode).
        video_bitrate: Upper bound for the published video, in bits per second.
        node: The Node.js executable that runs the media tap.
    """

    def __init__(
        self,
        *,
        reference_image: str | os.PathLike[str],
        prompt: str,
        api_key: str | None = None,
        params: Mapping[str, object] | None = None,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        queue_timeout: float = 60.0,
        ready_timeout: float = 60.0,
        speech_timeout: float = 30.0,
        playout_delay: float = 0.5,
        lip_sync: bool = False,
        video_bitrate: int = 3_000_000,
        node: str = "node",
    ) -> None:
        api_key = api_key or os.environ.get("URUN_API_KEY")
        if not api_key:
            raise ValueError(
                "api_key must be set explicitly or through the URUN_API_KEY environment variable"
            )
        self._api_key = api_key
        self._url = _realtime_url(base_url, model)
        self._params: dict[str, object] = {
            "reference_image": _reference(reference_image),
            "global_prompt": prompt,
            **(params or {}),
        }
        if lip_sync:
            self._params["mode"] = "refa2v"
        self._lip_sync = lip_sync
        # When the audio sent to a lip_sync performance runs out, at realtime.
        self._driven_until = 0.0
        self._queue_timeout = queue_timeout
        self._ready_timeout = ready_timeout
        self._speech_timeout = speech_timeout
        self._playout_delay = playout_delay
        self._video_bitrate = video_bitrate
        self._node = node
        self._trace = Trace()
        self._speech = SpeechMeter(self._trace)
        self._session: HubSession | None = None
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._speaking = asyncio.Lock()
        # Drops the published audio that has not been sent; set while running.
        self._mute: Callable[[], None] | None = None
        # Set once teardown is under way, so it is never cancelled halfway.
        self._stopping = False

    async def start(self, room: rtc.Room) -> None:
        """Take a seat and publish the performance into ``room``.

        Returns when the first picture has arrived. Cancelling the call ends
        the session. Raises :class:`RealitaError` if the performance cannot
        start, after releasing whatever it had taken.
        """
        if self._task is not None:
            raise RealitaError("a RealitaPerformer runs one performance; create another")
        if not room.isconnected():
            raise RealitaError("connect the room before start()")
        self._trace = Trace()
        self._speech = SpeechMeter(self._trace)
        self._task = asyncio.create_task(self._run(room))
        ready = asyncio.create_task(self._ready.wait())
        try:
            await asyncio.wait([ready, self._task], return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            await self.aclose()
            raise
        finally:
            ready.cancel()
        if self._task.done():
            raise self._ended()

    async def say(self, line: str) -> None:
        """Speak ``line`` and return when it has been spoken or interrupted.

        Lines are spoken one at a time, in the order of the calls. The end of a
        line is 1.2 s of silence in the received audio, or ``playout_delay`` if
        that is longer. Raises :class:`RealitaError` if the performance has
        ended or the line was not spoken within ``speech_timeout``.
        """
        cuts = self._speech.cuts
        async with self._speaking:
            if self._speech.cuts != cuts:
                return  # interrupted while waiting for the line before it
            sent = await self._queue(line)
            await self._started(sent)
            await self._spoken(sent)

    async def interrupt(self) -> None:
        """Stop what is being spoken and drop the lines still queued.

        The published audio goes silent at once. Realita takes the change on its
        next chunk, so the picture keeps talking a little longer. A pending
        :meth:`say` returns. Does nothing unless a performance is running.
        """
        session = self._session
        if session is None or self._mute is None or not self._ready.is_set():
            return
        now = time.monotonic()
        ahead = max(0.0, self._driven_until - now)
        self._speech.cut(now, ahead)
        self._mute()
        self._trace.mark("interrupted")
        try:
            if self._lip_sync:
                await self._send_audio(bytes(int(_DRIVE_GAP * _DRIVE_RATE) * 2))
            else:
                await session.cut()
        except ConnectionError as error:
            raise RealitaError(f"the interruption could not be sent: {error}") from error

    async def _queue(self, line: str) -> tuple[int, int]:
        """Add ``line`` to what Realita speaks, without waiting for it.

        Returns what :meth:`_started` and :meth:`_spoken` need to wait for it.
        """
        if self._lip_sync:
            raise RealitaError("a lip_sync performer speaks audio, not text: use RealitaVoice")
        session, sent = self._expect("line_sent")
        try:
            await session.say(line)
        except ConnectionError as error:
            raise RealitaError(f"the line could not be sent: {error}") from error
        return sent

    def _expect(self, mark: str) -> tuple[HubSession, tuple[int, int]]:
        """Listen for new speech; returns the session to send it to and what
        waiting for it needs."""
        if self._task is None or not self._ready.is_set():
            raise RealitaError("start() the performance first")
        if self._task.done() or self._session is None:
            raise self._ended()
        self._speech.resume()
        self._speech.arm()
        self._trace.mark(mark)
        return self._session, (self._speech.voiced, self._speech.cuts)

    async def _drive(self, pcm: bytes) -> None:
        """Send a piece of the agent's audio, at most ``_DRIVE_LEAD`` ahead."""
        early = self._driven_until - time.monotonic() - _DRIVE_LEAD
        if early > 0:
            await asyncio.sleep(early)
        try:
            await self._send_audio(pcm)
        except ConnectionError as error:
            raise RealitaError(f"the audio could not be sent: {error}") from error

    async def _send_audio(self, pcm: bytes) -> None:
        if self._session is None or self._task is None or self._task.done():
            raise self._ended()
        length = len(pcm) / 2 / _DRIVE_RATE
        self._driven_until = max(self._driven_until, time.monotonic()) + length
        await self._session.drive(pcm)

    async def _started(self, sent: tuple[int, int]) -> None:
        """Return once the room hears speech, or the line is interrupted."""
        if not self._speech.speaking and self._speech.cuts == sent[1]:
            await self._while_running(self._speech.started.wait(), "the line did not start")
        if self._speech.cuts == sent[1]:
            # Received audio is published ``playout_delay`` later.
            await asyncio.sleep(self._playout_delay)

    async def _spoken(
        self, sent: tuple[int, int], length: float = 0.0, at_least: int = 0
    ) -> None:
        """Return once the last queued line, ``sent``, has been spoken.

        ``length`` is how long the queued lines are expected to take, on top of
        ``speech_timeout``. Lines queued together can be further apart than the
        silence that ends one, so with ``at_least`` frames of speech still
        unheard the end is only taken after ``_LINES_GAP`` of silence.
        """
        voiced, cuts = sent
        speech = self._speech
        while speech.cuts == cuts:
            await self._while_running(speech.ended.wait(), "the line did not end", length)
            if speech.voiced <= voiced or speech.speaking:
                # The silence ended an earlier line, or speech is being heard
                # again: wait for its end.
                speech.ended.clear()
            elif speech.voiced < at_least and time.monotonic() - speech.last_voice < _LINES_GAP:
                await asyncio.sleep(0.05)  # between two of the queued lines
            else:
                # The room is still hearing what the silence has not covered.
                await asyncio.sleep(max(0.0, self._playout_delay - _SPEECH_GAP))
                return

    async def _heard(self, sent: tuple[int, int], until: float) -> None:
        """Return once the room has heard audio that ends at ``until``.

        The length of driven speech is known, so its end needs no long silence.
        """
        speech = self._speech
        while speech.cuts == sent[1]:
            if self._task is None or self._task.done():
                raise self._ended()
            now = time.monotonic()
            quiet_at = speech.last_voice + self._playout_delay + _CUT_QUIET
            if now >= until and now >= quiet_at:
                speech.end(now)
                return
            await asyncio.sleep(min(0.5, max(until, quiet_at) - now))

    async def wait_closed(self) -> None:
        """Wait until the performance is over.

        Returns after :meth:`aclose`; raises :class:`RealitaError` if the
        performance failed (the session, the media or the room went away).
        """
        if self._task is None:
            raise RealitaError("start() the performance first")
        await asyncio.wait([self._task])
        if not self._task.cancelled() and self._task.exception() is not None:
            raise self._ended()

    async def aclose(self) -> None:
        """End the session, free its seat and take the tracks out of the room.

        Safe to call more than once, and before :meth:`start`.
        """
        task = self._task
        if task is None:
            return
        if not task.done() and not self._stopping:
            self._stopping = True
            task.cancel()
        await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # start(), say() and wait_closed() report it

    def report(self) -> dict[str, object]:
        """Timings (seconds since :meth:`start`) and loss counters of the
        performance. It holds no keys or grants."""
        return self._trace.report()

    def _ended(self) -> RealitaError:
        task = self._task
        if task is not None and task.done() and not task.cancelled():
            error = task.exception()
            if error is not None:
                failure = RealitaError(str(error))
                failure.__cause__ = error
                return failure
        return RealitaError("the performance has ended")

    async def _while_running(
        self, wait: Awaitable[object], late: str, extra: float = 0.0
    ) -> None:
        assert self._task is not None
        waiter = asyncio.ensure_future(wait)
        try:
            done, _ = await asyncio.wait(
                [waiter, self._task],
                timeout=self._speech_timeout + extra,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            waiter.cancel()
        if self._task.done():
            raise self._ended()
        if not done:
            raise RealitaError(f"{late} within {self._speech_timeout:g} s")

    async def _wait_ready(self, session: HubSession, receiver: Receiver) -> None:
        try:
            await asyncio.wait_for(session.media.wait(), self._queue_timeout)
        except TimeoutError:
            raise RealitaError(f"not admitted within {self._queue_timeout:g} s") from None
        try:
            await asyncio.wait_for(receiver.first_video.wait(), self._ready_timeout)
        except TimeoutError:
            raise RealitaError(
                f"no video within {self._ready_timeout:g} s of admission"
            ) from None
        self._trace.mark("ready")

    async def _run(self, room: rtc.Room) -> None:
        try:
            await self._perform(room)
        except aiohttp.WSServerHandshakeError as error:
            # The exception carries the request headers, the API key among
            # them, so neither it nor its repr is passed on.
            reason = f"the hub refused the connection ({error.status}: {error.message})"
            self._trace.mark("failed", reason=reason)
            raise RealitaError(reason) from None
        except Exception as error:
            reason = str(error)
            if not isinstance(error, RealitaError):
                reason = f"{type(error).__name__}: {reason}"
            self._trace.mark("failed", reason=reason)
            if isinstance(error, RealitaError):
                raise
            raise RealitaError(reason) from error

    async def _perform(self, room: rtc.Room) -> None:
        trace = self._trace
        node = await _require_node(self._node)
        if not TAP.is_file():
            raise RealitaError(
                f"{TAP.name} is missing; in a source checkout, build it with "
                "`npm --prefix realita-tap ci && npm --prefix realita-tap run build`"
            )
        gone = asyncio.Event()

        def disconnected(*_: object) -> None:
            gone.set()

        room.on("disconnected", disconnected)
        publisher = RoomPublisher(room, trace, video_bitrate=self._video_bitrate, fps=24)
        # The video queues hold what the delay keeps back and 2 s of backlog; a
        # wait for a lost packet releases that much at once.
        video_frames = int((self._playout_delay + 2.0) * _VIDEO_FPS_MAX)
        video = Playout(
            publisher.video,
            delay=self._playout_delay,
            limit=video_frames,
            on_drop=lambda: trace.count("video_frames_dropped"),
        )
        audio = Playout(
            publisher.audio,
            delay=self._playout_delay,
            limit=int((self._playout_delay + 4.0) * _AUDIO_FPS),
            on_drop=lambda: trace.count("audio_frames_dropped"),
        )

        def mute() -> None:
            audio.replace(_silent)
            publisher.clear_audio()

        self._mute = mute
        receiver: Receiver | None = None
        try:
            # A packet that lands after its picture was due is no use, so the
            # wait for a retransmission is the playout delay.
            receiver = Receiver(
                trace,
                video,
                audio,
                self._speech,
                node=node,
                reorder=self._playout_delay,
                backlog=video_frames,
            )
            await receiver.start()
            headers = {"Authorization": f"Bearer {self._api_key}"}
            async with aiohttp.ClientSession() as http:
                trace.mark("dial")
                async with http.ws_connect(
                    self._url, headers=headers, max_msg_size=16 << 20
                ) as ws:
                    session = HubSession(ws, trace, self._params, receiver.grant)
                    self._session = session
                    ready = asyncio.create_task(self._wait_ready(session, receiver))
                    tasks = {
                        ready,
                        asyncio.create_task(session.read()),
                        asyncio.create_task(session.presence()),
                        asyncio.create_task(receiver.read()),
                        asyncio.create_task(receiver.watch()),
                        asyncio.create_task(receiver.decode_video()),
                        asyncio.create_task(video.run()),
                        asyncio.create_task(audio.run()),
                        asyncio.create_task(gone.wait()),
                    }
                    try:
                        pending = tasks
                        while True:
                            done, pending = await asyncio.wait(
                                pending, return_when=asyncio.FIRST_COMPLETED
                            )
                            for task in done:
                                task.result()
                            if done - {ready}:
                                raise RealitaError("the LiveKit room connection ended")
                            self._ready.set()
                    finally:
                        # Stop sending before the socket closes; closing it ends
                        # the hub session and frees its capacity.
                        self._stopping = True
                        self._session = None
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        await ws.close()
                        trace.mark("hub_session_closed")
        finally:
            self._stopping = True
            self._mute = None
            if receiver is not None:
                await receiver.close()
                trace.mark("media_tap_stopped")
            await publisher.close()
            room.off("disconnected", disconnected)
            trace.mark("tracks_closed")
