"""Offline tests for the Realita performer: a local hub, a fake room, no media tap."""

import asyncio
import json
import struct

import numpy as np
import pytest
from aiohttp import web

from urun_livekit.realita import RealitaError, RealitaPerformer, _performer
from urun_livekit.realita._media import H264Assembler, MediaClock, parse_rtp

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
        self.connections = 0
        self.closed = asyncio.Event()
        self.on_say = lambda: None
        self.ws = None

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/v1/realtime", self._serve)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        return self

    async def __aexit__(self, *exc):
        await self._runner.cleanup()

    async def _serve(self, request):
        ws = self.ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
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


class Room:
    """What the performer uses of a connected ``rtc.Room``."""

    def __init__(self):
        self.listeners = []

    def isconnected(self):
        return True

    def on(self, event, callback):
        self.listeners.append((event, callback))

    def off(self, event, callback):
        self.listeners.remove((event, callback))

    def drop(self):
        for event, callback in list(self.listeners):
            if event == "disconnected":
                callback("gone")


class Tap:
    """Stands in for the media tap: a picture arrives once the grant does."""

    instances: list["Tap"] = []

    def __init__(self, trace, video, audio, speech, *, node, reorder):
        self.speech = speech
        self.first_video = asyncio.Event()
        self.grants = []
        self.closed = False
        Tap.instances.append(self)

    async def start(self):
        pass

    def grant(self, sfu):
        self.grants.append(sfu)
        self.first_video.set()

    async def read(self):
        await asyncio.Event().wait()

    decode_video = read

    async def close(self):
        self.closed = True

    def speak(self):
        """What the received audio of one spoken line does to the meter."""
        self.speech.push(np.full(960, 4000, np.int16), 0.0)
        self.speech.push(np.zeros(960, np.int16), 5.0)


@pytest.fixture
def tap(monkeypatch, tmp_path):
    async def node(name):
        return name

    bundle = tmp_path / "tap.bundle.mjs"
    bundle.touch()
    Tap.instances = []
    monkeypatch.setattr(_performer, "Receiver", Tap)
    monkeypatch.setattr(_performer, "TAP", bundle)
    monkeypatch.setattr(_performer, "_require_node", node)
    return Tap


def performer(hub, **overrides):
    options = dict(
        reference_image="data:image/png;base64,AA==",
        prompt="p",
        api_key="k",
        base_url=hub.base_url,
        queue_timeout=5,
        ready_timeout=5,
        speech_timeout=5,
    )
    return RealitaPerformer(**{**options, **overrides})


def names(performer):
    return [event["event"] for event in performer.report()["events"]]


@pytest.mark.asyncio
async def test_two_lines_are_spoken_on_one_session_that_aclose_ends(tap):
    room = Room()
    async with Hub() as hub:
        show = performer(hub, params={"vsr": False})
        await asyncio.wait_for(show.start(room), 10)
        [leg] = tap.instances
        hub.on_say = lambda: asyncio.get_running_loop().call_soon(leg.speak)
        await asyncio.wait_for(show.say("one"), 10)
        await asyncio.wait_for(show.say("two"), 10)
        assert not hub.closed.is_set()
        await asyncio.wait_for(show.aclose(), 10)
        await asyncio.wait_for(hub.closed.wait(), 5)
        await show.wait_closed()
        with pytest.raises(RealitaError, match="ended"):
            await show.say("three")

    assert hub.connections == 1
    assert hub.authorization == "Bearer k"
    assert hub.received[0] == {
        "type": "session.update",
        "session": {
            "params": {
                "reference_image": "data:image/png;base64,AA==",
                "global_prompt": "p",
                "vsr": False,
            }
        },
    }
    said = [e["events"][0]["plan"][0]["say"] for e in hub.received[1:]]
    assert said == ["one", "two"]
    assert leg.grants == [{"url": "https://sfu.example/x", "token": "t", "gen": 1, "room": "s_1"}]
    assert leg.closed
    assert room.listeners == []


@pytest.mark.asyncio
async def test_a_session_that_is_never_admitted_is_closed_at_the_deadline(tap):
    async with Hub(admit=False) as hub:
        show = performer(hub, queue_timeout=0.2)
        with pytest.raises(RealitaError, match="not admitted"):
            await asyncio.wait_for(show.start(Room()), 10)
        await asyncio.wait_for(hub.closed.wait(), 5)

    assert hub.received == []
    assert tap.instances[0].closed


@pytest.mark.asyncio
async def test_cancelling_start_while_queued_closes_the_session(tap):
    async with Hub(admit=False) as hub:
        show = performer(hub)
        starting = asyncio.create_task(show.start(Room()))
        while "queued" not in names(show):
            await asyncio.sleep(0.01)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(starting, 10)
        await asyncio.wait_for(hub.closed.wait(), 5)

    assert tap.instances[0].closed


@pytest.mark.parametrize("cause", ["hub", "room"])
@pytest.mark.asyncio
async def test_a_lost_connection_releases_the_session_and_is_reported(tap, cause):
    room = Room()
    async with Hub() as hub:
        show = performer(hub)
        await asyncio.wait_for(show.start(room), 10)
        if cause == "hub":
            await hub.ws.close()
        else:
            room.drop()
        match = "hub closed" if cause == "hub" else "room connection ended"
        with pytest.raises(RealitaError, match=match):
            await asyncio.wait_for(show.wait_closed(), 10)
        await asyncio.wait_for(hub.closed.wait(), 5)
        with pytest.raises(RealitaError, match=match):
            await show.say("one")

    assert tap.instances[0].closed


@pytest.mark.asyncio
async def test_a_line_that_is_never_spoken_leaves_the_performance_running(tap):
    async with Hub() as hub:
        show = performer(hub, speech_timeout=0.2)
        await asyncio.wait_for(show.start(Room()), 10)
        with pytest.raises(RealitaError, match="did not start"):
            await asyncio.wait_for(show.say("one"), 10)
        assert not hub.closed.is_set()
        await show.aclose()


@pytest.mark.parametrize("version", [None, "v20.19.0"])
@pytest.mark.asyncio
async def test_without_node_22_start_says_so_and_does_not_dial(tmp_path, version):
    node = tmp_path / "node"
    if version is not None:
        node.write_text(f"#!/bin/sh\necho {version}\n")
        node.chmod(0o755)
    async with Hub() as hub:
        show = performer(hub, node=str(node))
        with pytest.raises(RealitaError, match=r"needs Node\.js 22 or newer"):
            await asyncio.wait_for(show.start(Room()), 10)

    assert hub.connections == 0


@pytest.mark.asyncio
async def test_no_presence_is_sent_while_queued(monkeypatch):
    # The hub replays every frame sent before admission into the new session.
    sent = []

    class Socket:
        async def send_json(self, event):
            sent.append(event["type"])

    sleep = asyncio.sleep
    monkeypatch.setattr(_performer.asyncio, "sleep", lambda _: sleep(0))
    session = _performer.HubSession(Socket(), _performer.Trace(), {}, lambda _: None)
    presence = asyncio.create_task(session.presence())
    for _ in range(20):
        await sleep(0)
    assert sent == []
    session.created.set()
    for _ in range(20):
        await sleep(0)
    presence.cancel()
    assert "session.presence" in sent
