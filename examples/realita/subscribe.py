#!/usr/bin/env python3
"""Join a room as a second participant and record what the performer publishes.

Writes an MP4 and a JSON summary: when the first video frame and first audio
arrived, when each spoken line started and ended, and the received resolutions,
frame count and frame rate. The MP4 starts at the first media, however long the
performer waited in the queue. Environment: LIVEKIT_URL, LIVEKIT_TOKEN.

With ``--flash-marker`` the summary also carries audio/video skew, for a test
source that shows a white top-left square exactly while it speaks.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import time
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from livekit import rtc

_RATE = 48_000
_SPEECH_RMS = 300


class Recording:
    def __init__(self, path: Path, flash_marker: bool) -> None:
        self.origin = time.monotonic()
        self.started_at = time.time()
        self.container = av.open(str(path), "w")
        self.video: av.VideoStream | None = None
        self.audio = self.container.add_stream("aac", rate=_RATE, layout="mono")
        self.flash_marker = flash_marker
        self.first_video: float | None = None
        self.first_audio: float | None = None
        self.last_video = 0.0
        # The MP4's t=0: when the first media arrived.
        self._start: float | None = None
        self.frames = 0
        self.size: tuple[int, int] | None = None
        # Frames received at each resolution; WebRTC may scale on the way.
        self.sizes: collections.Counter[str] = collections.Counter()
        self.lines: list[list[float]] = []
        self.flashes: list[list[float]] = []
        self._speaking = False
        self._lit = False
        self._silent_since = 0.0
        self._last_video_pts = -1
        self._samples = 0
        # The MP4 header is written with the first packet, so audio waits here
        # until the video stream exists.
        self._early_audio: list[av.AudioFrame] = []

    def now(self) -> float:
        return time.monotonic() - self.origin

    def _media_time(self, at: float) -> float:
        if self._start is None:
            self._start = at
        return at - self._start

    def add_video(self, frame: rtc.VideoFrame) -> None:
        at = self.last_video = self.now()
        media_time = self._media_time(at)
        i420 = frame.convert(rtc.VideoBufferType.I420)
        pixels = np.frombuffer(i420.data, np.uint8)
        if self.first_video is None:
            self.first_video = at
        self.frames += 1
        self.sizes[f"{i420.width}x{i420.height}"] += 1
        if self.video is None:
            self.size = (i420.width, i420.height)
            self.video = self.container.add_stream("libx264", rate=24)
            self.video.width, self.video.height = self.size
            self.video.pix_fmt = "yuv420p"
            # Frames carry their arrival time in milliseconds after t=0.
            self.video.time_base = self.video.codec_context.time_base = Fraction(1, 1000)
            # zerolatency keeps the encoder from holding frames back until the flush.
            self.video.options = {"preset": "ultrafast", "crf": "28", "tune": "zerolatency"}
            for early in self._early_audio:
                self.container.mux(self.audio.encode(early))
            self._early_audio.clear()
        if self.flash_marker:
            luma = pixels[: i420.width * i420.height].reshape(i420.height, i420.width)
            lit = float(luma[: i420.height // 8, : i420.width // 12].mean()) > 180
            if lit and not self._lit:
                self.flashes.append([round(at, 3)])
            elif not lit and self._lit:
                self.flashes[-1].append(round(at, 3))
            self._lit = lit
        image = av.VideoFrame.from_ndarray(
            pixels.reshape(i420.height * 3 // 2, i420.width), format="yuv420p"
        )
        if (i420.width, i420.height) != self.size:
            # WebRTC lowered or raised the resolution on the way.
            image = image.reformat(*self.size)
        self._last_video_pts = max(int(media_time * 1000), self._last_video_pts + 1)
        image.pts, image.time_base = self._last_video_pts, Fraction(1, 1000)
        self.container.mux(self.video.encode(image))

    def add_audio(self, frame: rtc.AudioFrame) -> None:
        at = self.now()
        media_time = self._media_time(at)
        pcm = np.frombuffer(frame.data, np.int16)
        if self.first_audio is None:
            self.first_audio = at
            self._samples = int(media_time * _RATE)
        rms = float(np.sqrt(np.mean(np.square(pcm, dtype=np.float64))))
        if rms >= _SPEECH_RMS:
            self._silent_since = 0.0
            if not self._speaking:
                self._speaking = True
                self.lines.append([round(at, 3)])
        elif self._speaking:
            self._silent_since = self._silent_since or at
            if at - self._silent_since >= 1.0:
                self._speaking = False
                self.lines[-1].append(round(self._silent_since, 3))
        audio = av.AudioFrame.from_ndarray(pcm.reshape(1, -1).copy(), format="s16", layout="mono")
        audio.sample_rate, audio.pts, audio.time_base = _RATE, self._samples, Fraction(1, _RATE)
        self._samples += len(pcm)
        if self.video is None:
            self._early_audio.append(audio)
        else:
            self.container.mux(self.audio.encode(audio))

    def close(self) -> dict[str, object]:
        if self.video is not None:
            self.container.mux(self.video.encode(None))
        for early in self._early_audio:
            self.container.mux(self.audio.encode(early))
        self.container.mux(self.audio.encode(None))
        self.container.close()
        seen = self.last_video - (self.first_video or 0.0)
        summary: dict[str, object] = {
            # Unix time of t=0; the other times are seconds after it.
            "started_at": round(self.started_at, 3),
            "recording_starts_s": self._start and round(self._start, 3),
            "first_video_s": self.first_video and round(self.first_video, 3),
            "first_audio_s": self.first_audio and round(self.first_audio, 3),
            "video_frames": self.frames,
            "video_fps": round((self.frames - 1) / seen, 1) if seen > 0 else None,
            "video_sizes": dict(self.sizes),
            "spoken_lines_s": self.lines,
        }
        if self.flash_marker:
            # Positive: audio later than video.
            summary["marker_lines_s"] = self.flashes
            summary["av_skew_ms"] = [
                {
                    "start": round((line[0] - flash[0]) * 1000),
                    **(
                        {"end": round((line[1] - flash[1]) * 1000)}
                        if len(line) > 1 and len(flash) > 1
                        else {}
                    ),
                }
                for line, flash in zip(self.lines, self.flashes, strict=False)
            ]
        return summary


async def main(args: argparse.Namespace) -> None:
    room = rtc.Room()
    recording = Recording(args.output, args.flash_marker)
    tasks: list[asyncio.Task] = []
    performer_left = asyncio.Event()
    participants: list[str] = []

    async def consume(track: rtc.Track) -> None:
        video = track.kind == rtc.TrackKind.KIND_VIDEO
        stream = (
            rtc.VideoStream(track)
            if video
            else rtc.AudioStream(track, sample_rate=_RATE, num_channels=1)
        )
        add = recording.add_video if video else recording.add_audio
        try:
            async for event in stream:
                add(event.frame)
        finally:
            await stream.aclose()

    @room.on("track_subscribed")
    def subscribed(track, publication, participant):
        participants.append(f"{participant.identity}:{rtc.TrackSource.Name(publication.source)}")
        tasks.append(asyncio.create_task(consume(track)))

    room.on("participant_disconnected", lambda *_: performer_left.set())
    await room.connect(os.environ["LIVEKIT_URL"], os.environ["LIVEKIT_TOKEN"])
    try:
        await asyncio.wait_for(performer_left.wait(), args.timeout)
    except TimeoutError:
        pass
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    summary = {
        "tracks": participants,
        "performer_left_s": round(recording.now(), 3) if performer_left.is_set() else None,
        "participants_remaining": list(room.remote_participants),
        **recording.close(),
    }
    await room.disconnect()
    args.output.with_suffix(".json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("output", type=Path, help="MP4 to write; the summary goes next to it")
    p.add_argument("--timeout", type=float, default=90.0)
    p.add_argument("--flash-marker", action="store_true")
    asyncio.run(main(p.parse_args()))
