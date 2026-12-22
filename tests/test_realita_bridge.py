"""Offline tests for the room bridge in bridges/realita."""

import argparse
import asyncio
import json
import struct
import sys
from pathlib import Path

import aiohttp
import numpy as np
import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parents[1] / "bridges" / "realita"))

from bridge import BridgeError, HubSession, SpeechMeter, Trace, perform  # noqa: E402
from media import H264Assembler, MediaClock, parse_rtp  # noqa: E402

START = b"\x00\x00\x00\x01"
SPS, PPS = b"\x67\x42\xe0", b"\x68\xce\x3c"
IDR = b"\x65" + bytes(range(1, 40))
SLICE = b"\x41" + bytes(range(50, 80))


def rtp(sequence, timestamp, payload, marker=False):
    header = struct.pack(">BBHII", 0x80, 101 | (0x80 if marker else 0), sequence, timestamp, 7)
    return parse_rtp(header + payload)


def stap_a(*nals):
    return b"\x18" + b"".join(struct.pack(">H", len(n)) + n for n in nals)


def fu_a(nal, parts):
    indicator = bytes([(nal[0] & 0xE0) | 28])
    body = nal[1:]
    size = len(body) // parts + 1
    chunks = [body[i : i + size] for i in range(0, len(body), size)]
    for index, chunk in enumerate(chunks):
        flags = (0x80 if index == 0 else 0) | (0x40 if index == len(chunks) - 1 else 0)
        yield indicator + bytes([flags | (nal[0] & 0x1F)]) + chunk


def keyframe(sequence, timestamp):
    first, second, third = fu_a(IDR, 3)
    payloads = [stap_a(SPS, PPS), first, second, third]
    return [
        rtp((sequence + i) & 0xFFFF, timestamp, p, marker=i == len(payloads) - 1)
        for i, p in enumerate(payloads)
    ]


def push_all(assembler, packets):
    return [unit for packet in packets for unit in assembler.push(packet)]


def test_access_unit_survives_fragmentation_reordering_and_sequence_wrap():
    packets = keyframe(65534, 9000)
    packets[2], packets[3] = packets[3], packets[2]

    [unit] = push_all(H264Assembler(), packets)

    assert unit.keyframe
    assert unit.data == START + SPS + START + PPS + START + IDR


def test_after_a_loss_nothing_is_emitted_until_the_next_keyframe():
    assembler = H264Assembler(window=0.1)
    assert push_all(assembler, keyframe(0, 9000))

    # Sequence 4 never arrives; the pictures after it reference it.
    later = [rtp(seq, 9000 + seq * 3750, SLICE, marker=True) for seq in (5, 6, 7, 8)]
    assert push_all(assembler, later) == []
    assert assembler.losses == 1 and assembler.needs_keyframe

    [recovered] = push_all(assembler, keyframe(9, 90000))
    assert recovered.keyframe and not assembler.needs_keyframe


def test_a_retransmission_is_used_however_many_packets_overtook_it():
    assembler = H264Assembler(window=0.5)
    assert push_all(assembler, keyframe(0, 9000))

    # 300 packets, 125 ms of video, arrive before the retransmission of sequence 4.
    overtaking = [
        rtp(5 + i, 12750 + (i // 100) * 3750, SLICE, marker=i % 100 == 99) for i in range(300)
    ]
    assert push_all(assembler, overtaking) == []
    units = assembler.push(rtp(4, 9000, SLICE, marker=True))

    assert [unit.timestamp for unit in units] == [9000, 12750, 16500, 20250]
    assert assembler.losses == 0


def test_sender_reports_put_both_tracks_on_one_timeline():
    video, audio = MediaClock(90_000), MediaClock(48_000)
    video.arrival(1000, now=50.0)
    audio.arrival(2**32 - 24_000, now=50.4)

    # The sender captured both at the same wall-clock instant.
    video.sender_report(ntp=100.0, rtp=1000, local_minus_ntp=-50.0)
    audio.sender_report(ntp=100.0, rtp=2**32 - 24_000, local_minus_ntp=-50.0)

    assert video.seconds(1000 + 90_000) == pytest.approx(51.0)
    # One second later the audio timestamp has wrapped past zero.
    assert audio.seconds(24_000) == pytest.approx(51.0)


class Hub:
    """A local hub: admits the session and records what the client sends."""

    def __init__(self, admit=True):
        self.admit = admit
        self.received = []
        self.authorization = None
        self.closed = asyncio.Event()
        self.on_say = lambda: None

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/v1/realtime", self._serve)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/v1/realtime"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()

    async def _serve(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.authorization = request.headers.get("Authorization")
        await ws.send_json({"type": "session.queued", "position": 1, "serving": 1})
        if self.admit:
            await ws.send_json({"type": "session.created"})
            sfu = {"url": "https://sfu.example/x", "token": "t", "gen": 1, "room": "s_1"}
            await ws.send_json({"type": "session.media", "sfu": sfu})
        async for message in ws:
            event = json.loads(message.data)
            self.received.append(event)
            if event["type"] == "input_stream.append":
                self.on_say()
        self.closed.set()
        return ws


class Video:
    def __init__(self):
        self.first_video = asyncio.Event()


def speak(speech):
    """What the received audio of one spoken line does to the meter."""
    voice = np.full(960, 4000, np.int16)
    speech.push(voice, 0.0)
    speech.push(np.zeros(960, np.int16), 5.0)


async def drive(hub, args, grants):
    trace = Trace()
    speech = SpeechMeter(trace)
    receiver = Video()
    hub.on_say = lambda: asyncio.get_running_loop().call_soon(speak, speech)
    async with aiohttp.ClientSession() as http:
        async with http.ws_connect(hub.url, headers={"Authorization": "Bearer k"}) as ws:

            def media(sfu):
                grants.append(sfu)
                receiver.first_video.set()

            session = HubSession(ws, trace, {"global_prompt": "p"}, media)
            reader = asyncio.create_task(session.read())
            try:
                await perform(session, receiver, speech, trace, args)
            finally:
                reader.cancel()
    return [event["event"] for event in trace.events]


def options(**overrides):
    defaults = dict(
        line=["one", "two"], queue_timeout=5, ready_timeout=5, speech_timeout=5, hold=0
    )
    return argparse.Namespace(**{**defaults, **overrides})


@pytest.mark.asyncio
async def test_two_lines_are_spoken_on_one_admitted_session():
    grants = []
    async with Hub() as hub:
        events = await asyncio.wait_for(drive(hub, options(), grants), 10)
        await asyncio.wait_for(hub.closed.wait(), 5)

    assert hub.authorization == "Bearer k"
    assert grants == [{"url": "https://sfu.example/x", "token": "t", "gen": 1, "room": "s_1"}]
    update = {"type": "session.update", "session": {"params": {"global_prompt": "p"}}}
    assert hub.received[0] == update
    said = [e["events"][0]["plan"][0]["say"] for e in hub.received[1:]]
    assert said == ["one", "two"]
    # The second line waits for the first to have been heard to its end.
    assert events.index("speech_end") < len(events) - 1 - events[::-1].index("line_sent")


@pytest.mark.asyncio
async def test_a_session_that_is_never_admitted_is_closed_at_the_deadline():
    async with Hub(admit=False) as hub:
        with pytest.raises(BridgeError, match="not admitted"):
            await asyncio.wait_for(drive(hub, options(queue_timeout=0.2), []), 10)
        await asyncio.wait_for(hub.closed.wait(), 5)

    assert hub.received == []


@pytest.mark.asyncio
async def test_no_presence_is_sent_while_queued(monkeypatch):
    # The hub replays every frame sent before admission into the new session.
    sent = []

    class Socket:
        async def send_json(self, event):
            sent.append(event["type"])

    sleep = asyncio.sleep
    monkeypatch.setattr("bridge.asyncio.sleep", lambda _: sleep(0))
    session = HubSession(Socket(), Trace(), {}, lambda _: None)
    presence = asyncio.create_task(session.presence())
    for _ in range(20):
        await sleep(0)
    assert sent == []
    session.created.set()
    for _ in range(20):
        await sleep(0)
    presence.cancel()
    assert "session.presence" in sent
