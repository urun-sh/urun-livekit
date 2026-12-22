#!/usr/bin/env python3
"""Publish one Realita performance into a LiveKit room as one participant.

The process holds one hub realtime session, receives the performance through a
receive-only media tap (`tap.mjs`), decodes it and publishes a camera and a
microphone track. See README.md for the command and its limits.

Environment: URUN_API_KEY, LIVEKIT_URL, LIVEKIT_TOKEN (a short-lived token for
one room that may publish; the bridge never needs the LiveKit API secret).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import mimetypes
import os
import signal
import statistics
import struct
import sys
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiohttp
import av
import numpy as np
from livekit import rtc
from media import AUDIO_CLOCK, VIDEO_CLOCK, H264Assembler, MediaClock, parse_rtp

logger = logging.getLogger("realita-bridge")

MODEL = "sensenova-realita-v1:fp8"
URL = "wss://inference.urun.sh/v1/realtime"
TAP = Path(__file__).with_name("tap.mjs")

_VIDEO_RTP, _AUDIO_RTP, _EVENT = 1, 2, 3
# RMS of 16-bit samples above which the performance counts as speaking.
_SPEECH_RMS = 500
# Silence that ends a spoken line.
_SPEECH_GAP = 1.2


class BridgeError(RuntimeError):
    """The performance cannot start or cannot go on."""


class Trace:
    """Named instants in seconds since the dial, and playout counters."""

    def __init__(self) -> None:
        self._origin = time.monotonic()
        self._started_at = time.time()
        self.events: list[dict[str, object]] = []
        self.counters: dict[str, int] = {}
        self.decode_ms: list[float] = []

    def mark(self, name: str, **fields: object) -> None:
        at = round(time.monotonic() - self._origin, 3)
        self.events.append({"t": at, "event": name, **fields})
        logger.info("%8.3f %s %s", at, name, fields or "")

    def count(self, name: str, step: int = 1) -> None:
        self.counters[name] = self.counters.get(name, 0) + step

    def report(self) -> dict[str, object]:
        report: dict[str, object] = {
            # Unix time of t=0, to line this trace up with a subscriber's record.
            "started_at": round(self._started_at, 3),
            "events": self.events,
            "counters": self.counters,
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

    async def run(self) -> None:
        while True:
            seconds, frame = await self._queue.get()
            wait = seconds + self._delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            await self._emit(frame)


class RoomPublisher:
    """One LiveKit participant with a camera and a microphone track."""

    def __init__(self, room: rtc.Room, trace: Trace, *, video_bitrate: int, fps: int) -> None:
        self._room = room
        self._trace = trace
        self._bitrate = video_bitrate
        self._fps = fps
        self._video: rtc.VideoSource | None = None
        self._audio: rtc.AudioSource | None = None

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
            await self._room.local_participant.publish_track(track, options)
            self._trace.mark("video_published", width=frame.width, height=frame.height)
        self._video.capture_frame(frame)

    async def audio(self, frame: object) -> None:
        assert isinstance(frame, rtc.AudioFrame)
        if self._audio is None:
            self._audio = rtc.AudioSource(
                frame.sample_rate, frame.num_channels, queue_size_ms=200
            )
            track = rtc.LocalAudioTrack.create_audio_track("realita-audio", self._audio)
            options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            await self._room.local_participant.publish_track(track, options)
            self._trace.mark("audio_published")
        await self._audio.capture_frame(frame)

    async def close(self) -> None:
        """Free the native sources before the room goes: left to interpreter
        exit, the LiveKit runtime can abort the process."""
        if self._audio is not None:
            await self._audio.aclose()
        if self._video is not None:
            await self._video.aclose()


class SpeechMeter:
    """Where spoken lines start and end in the received audio."""

    def __init__(self, trace: Trace) -> None:
        self._trace = trace
        self._last_voice = 0.0
        self.speaking = False
        self.started = asyncio.Event()
        self.ended = asyncio.Event()

    def arm(self) -> None:
        self.started.clear()
        self.ended.clear()

    def push(self, pcm: np.ndarray, now: float) -> None:
        rms = float(np.sqrt(np.mean(np.square(pcm, dtype=np.float64)))) if pcm.size else 0.0
        if rms >= _SPEECH_RMS:
            self._last_voice = now
            if not self.speaking:
                self.speaking = True
                self._trace.mark("speech_start")
                self.started.set()
        elif self.speaking and now - self._last_voice >= _SPEECH_GAP:
            self.speaking = False
            self._trace.mark("speech_end", last_voice_ago=round(now - self._last_voice, 2))
            self.ended.set()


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
        self._units: asyncio.Queue = asyncio.Queue(48)
        self._last_audio: int | None = None
        self._last_pli = 0.0
        self.first_video = asyncio.Event()

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            self._node,
            str(TAP),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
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
                if kind == _VIDEO_RTP:
                    self._video_packet(payload)
                elif kind == _AUDIO_RTP:
                    self._audio_packet(payload)
                elif kind == _EVENT:
                    self._event(json.loads(payload))
        except asyncio.IncompleteReadError:
            raise BridgeError("media tap exited") from None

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
        if self._assembler.needs_keyframe:
            self._request_keyframe()
        for unit in units:
            if self._units.full():
                # Decoding fell behind: skip ahead to the next keyframe.
                while not self._units.empty():
                    self._units.get_nowait()
                    self._trace.count("video_units_dropped")
                self._assembler.needs_keyframe = True
                self._request_keyframe()
                if not unit.keyframe:
                    return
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
            started = time.monotonic()
            try:
                frames = await loop.run_in_executor(self._decoder, self._decode, unit.data)
            except av.error.FFmpegError as error:
                self._trace.count("video_decode_errors")
                logger.warning("H.264 decode failed: %s", error)
                self._assembler.needs_keyframe = True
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
                raise BridgeError(f"hub error {detail.get('code')}: {detail.get('message')}")
        raise BridgeError(f"hub closed the session ({self._ws.close_code})")

    async def presence(self) -> None:
        # The hub replays frames sent while queued into the admitted session.
        await self.created.wait()
        while True:
            await asyncio.sleep(20)
            await self._ws.send_json({"type": "session.presence"})

    async def say(self, line: str) -> None:
        await self._ws.send_json(
            {
                "type": "input_stream.append",
                "stream": "direction",
                "events": [{"replace": False, "plan": [{"speech": "speak", "say": line}]}],
            }
        )


async def perform(
    session: HubSession,
    receiver: Receiver,
    speech: SpeechMeter,
    trace: Trace,
    args: argparse.Namespace,
) -> None:
    """Wait for readiness, then speak each line on the one session."""
    try:
        await asyncio.wait_for(session.media.wait(), args.queue_timeout)
    except TimeoutError:
        raise BridgeError(f"not admitted within {args.queue_timeout:g} s") from None
    try:
        await asyncio.wait_for(receiver.first_video.wait(), args.ready_timeout)
    except TimeoutError:
        raise BridgeError(f"no video within {args.ready_timeout:g} s of admission") from None
    trace.mark("ready")
    for index, line in enumerate(args.line):
        speech.arm()
        trace.mark("line_sent", index=index)
        await session.say(line)
        try:
            await asyncio.wait_for(speech.started.wait(), args.speech_timeout)
            await asyncio.wait_for(speech.ended.wait(), args.speech_timeout)
        except TimeoutError:
            raise BridgeError(f"line {index} was not spoken in time") from None
    await asyncio.sleep(args.hold)


async def run(args: argparse.Namespace, trace: Trace) -> None:
    api_key = os.environ.get("URUN_API_KEY")
    lk_url, lk_token = os.environ.get("LIVEKIT_URL"), os.environ.get("LIVEKIT_TOKEN")
    if not (api_key and lk_url and lk_token):
        raise BridgeError("set URUN_API_KEY, LIVEKIT_URL and LIVEKIT_TOKEN")

    params: dict[str, object] = {
        "reference_image": _reference(args.reference_image),
        "global_prompt": args.prompt,
    }
    params.update(json.loads(args.params))

    room = rtc.Room()
    gone = asyncio.Event()
    room.on("disconnected", lambda *_: gone.set())
    await room.connect(lk_url, lk_token)
    trace.mark("room_joined", room=room.name, identity=room.local_participant.identity)

    publisher = RoomPublisher(room, trace, video_bitrate=args.video_bitrate, fps=24)
    video = Playout(
        publisher.video,
        delay=args.playout_delay,
        limit=48,
        on_drop=lambda: trace.count("video_frames_dropped"),
    )
    audio = Playout(
        publisher.audio,
        delay=args.playout_delay,
        limit=200,
        on_drop=lambda: trace.count("audio_frames_dropped"),
    )
    speech = SpeechMeter(trace)
    # A packet that lands after its picture was due is no use, so the wait for
    # a retransmission is the playout delay.
    receiver = Receiver(trace, video, audio, speech, node=args.node, reorder=args.playout_delay)
    tasks: set[asyncio.Task] = set()
    try:
        await receiver.start()
        url = f"{args.url}?{urlencode({'model': args.model})}"
        headers = {"Authorization": f"Bearer {api_key}"}
        async with aiohttp.ClientSession() as http:
            trace.mark("dial")
            async with http.ws_connect(url, headers=headers, max_msg_size=16 << 20) as ws:
                session = HubSession(ws, trace, params, receiver.grant)
                performance = asyncio.create_task(
                    perform(session, receiver, speech, trace, args)
                )
                tasks = {
                    performance,
                    asyncio.create_task(session.read()),
                    asyncio.create_task(session.presence()),
                    asyncio.create_task(receiver.read()),
                    asyncio.create_task(receiver.decode_video()),
                    asyncio.create_task(video.run()),
                    asyncio.create_task(audio.run()),
                    asyncio.create_task(gone.wait()),
                }
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if performance not in done:
                        raise BridgeError("the LiveKit room connection ended")
                finally:
                    # Stop sending before the socket closes; closing it ends the
                    # hub session and frees its capacity.
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await ws.close()
                    trace.mark("hub_session_closed")
    finally:
        await receiver.close()
        trace.mark("media_tap_stopped")
        await publisher.close()
        await room.disconnect()
        trace.mark("room_left")


def _reference(value: str) -> str:
    """An https or data URL as given; a local image file as a data URL."""
    if value.startswith(("https://", "data:")):
        return value
    mime = mimetypes.guess_type(value)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(Path(value).read_bytes()).decode()}"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--reference-image", required=True, help="file, https URL or data URL")
    p.add_argument("--prompt", required=True, help="who performs, and how (global_prompt)")
    p.add_argument("--line", action="append", required=True, help="spoken line; repeatable")
    p.add_argument("--params", default="{}", help="extra session params as a JSON object")
    p.add_argument("--url", default=URL, help="hub realtime WebSocket URL")
    p.add_argument("--model", default=MODEL)
    p.add_argument("--queue-timeout", type=float, default=60.0)
    p.add_argument("--ready-timeout", type=float, default=60.0)
    p.add_argument("--speech-timeout", type=float, default=30.0)
    p.add_argument("--hold", type=float, default=2.0, help="seconds to stay after the last line")
    p.add_argument(
        "--playout-delay",
        type=float,
        default=0.5,
        help="seconds of media held back to keep both tracks in sync and to wait for "
        "retransmitted video",
    )
    p.add_argument("--video-bitrate", type=int, default=3_000_000)
    p.add_argument("--node", default="node", help="Node.js 22+ executable for the media tap")
    p.add_argument("--trace", type=Path, help="write timings and counters to this JSON file")
    return p


async def _main(args: argparse.Namespace) -> int:
    trace = Trace()
    task = asyncio.create_task(run(args, trace))
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, task.cancel)
    status = 0
    try:
        await task
    except asyncio.CancelledError:
        trace.mark("cancelled")
        status = 130
    except (BridgeError, aiohttp.ClientError, rtc.ConnectError) as error:
        trace.mark("failed", reason=str(error))
        status = 1
    finally:
        if args.trace:
            args.trace.write_text(json.dumps(trace.report(), indent=2) + "\n")
    return status


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(_main(parser().parse_args())))
