"""Offline tests for the Realita performer: a local hub, a fake room, no media tap."""

import asyncio
import base64
import json
import struct
import time

import numpy as np
import pytest
from aiohttp import web
from examples.realita.converse import interrupt_on_speech
from livekit.agents import Agent, AgentSession, APIConnectOptions, llm, vad

from urun_livekit import RealtimeModel
from urun_livekit.realita import RealitaError, RealitaPerformer, RealitaVoice, _performer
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

    def __init__(self, admit=True, refuse=None):
        self.admit = admit
        self.refuse = refuse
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
        if self.refuse:
            self.connections += 1
            return web.Response(status=self.refuse)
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


RECEIVER = _performer.Receiver


class Tap:
    """Stands in for the media tap: a picture arrives once the grant does."""

    instances: list["Tap"] = []

    def __init__(self, trace, video, audio, speech, *, node, reorder, backlog):
        self.speech = speech
        self.video = video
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

    decode_video = watch = read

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
async def test_media_that_stops_ends_the_performance_and_the_line_waiting_on_it(tap, monkeypatch):
    monkeypatch.setattr(_performer, "_MEDIA_GAP", 1)
    monkeypatch.setattr(tap, "watch", RECEIVER.watch)
    monkeypatch.setattr(tap, "_packets", 3, raising=False)
    async with Hub() as hub:
        show = performer(hub, speech_timeout=30)
        await asyncio.wait_for(show.start(Room()), 10)
        with pytest.raises(RealitaError, match="media stopped"):
            await asyncio.wait_for(show.say("one"), 10)
        with pytest.raises(RealitaError, match="media stopped"):
            await show.wait_closed()
        await asyncio.wait_for(hub.closed.wait(), 5)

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
async def test_a_refused_connection_does_not_disclose_the_api_key(tap, caplog):
    caplog.set_level("DEBUG", logger="urun_livekit")
    async with Hub(refuse=401) as hub:
        show = performer(hub, api_key="secret-key")
        with pytest.raises(RealitaError, match="refused the connection.*401") as raised:
            await asyncio.wait_for(show.start(Room()), 10)

    assert hub.connections == 1
    errors, error = [], raised.value
    while error is not None:
        errors.append(repr(error))
        error = error.__cause__
    for text in (*errors, str(raised.value), json.dumps(show.report()), caplog.text):
        assert "secret-key" not in text


def test_a_padding_packet_between_pictures_is_not_a_loss():
    assembler = H264Assembler()
    assert push_all(assembler, keyframe(0, 0))

    assert assembler.push(rtp(4, 1800, b"")) == []
    assert assembler.push(rtp(5, 3750, SLICE, marker=True))
    assert assembler.losses == 0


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


def test_gaps_behind_one_another_are_waited_for_together():
    assembler = H264Assembler(window=0.5)
    assert push_all(assembler, keyframe(0, 0))

    # One packet per picture; five are lost 125 ms apart and a keyframe follows.
    def picture(sequence, index):
        return rtp(sequence, index * 3750, SLICE, marker=True)

    lost = {5, 8, 11, 14, 17}
    before = [picture(n, n - 3) for n in range(4, 20) if n not in lost]
    after = [picture(n, n - 6) for n in range(24, 37)]
    units = push_all(assembler, before + keyframe(20, 17 * 3750) + after)

    # 0.55 s after the last loss the keyframe is out, not 2.5 s after the first.
    assert assembler.losses == 5
    assert any(unit.keyframe for unit in units)
    assert not assembler.needs_keyframe




@pytest.mark.asyncio
async def test_neither_node_process_gets_the_keys_or_tokens(monkeypatch, tmp_path):
    seen = tmp_path / "env"
    node = tmp_path / "node"
    # Answers --version, then stands in for the media tap: records its environment and exits.
    node.write_text(
        f'#!/bin/sh\nenv >>"{seen}"\n[ "$1" = --version ] && echo v22.0.0\n',
    )
    node.chmod(0o755)
    monkeypatch.setattr(_performer, "TAP", node)
    for name in ("URUN_API_KEY", "LIVEKIT_TOKEN", "LIVEKIT_API_SECRET"):
        monkeypatch.setenv(name, "secret-value")
    async with Hub(admit=False) as hub:
        show = performer(hub, node=str(node))
        with pytest.raises(RealitaError, match="media tap exited"):
            await asyncio.wait_for(show.start(Room()), 10)

    assert seen.read_text().count("PATH=") == 2
    assert "secret-value" not in seen.read_text()


@pytest.mark.asyncio
async def test_a_keyframe_that_overflows_the_backlog_lets_the_next_pictures_through():
    trace = _performer.Trace()
    playout = _performer.Playout(None, delay=0, limit=1, on_drop=lambda: None)
    receiver = _performer.Receiver(
        trace, playout, playout, None, node="node", reorder=0.5, backlog=3
    )
    receiver._command = lambda message: None
    decoded = []
    receiver._decode = lambda data: decoded.append(data) or []

    def deliver(packet):
        sequence, timestamp, payload = packet
        header = struct.pack(">BBHII", 0x80, 101 | 0x80, sequence, timestamp, 7)
        receiver._video_packet(header + payload)

    single = b"\x65" + b"k"
    deliver((0, 0, single))
    for sequence in (1, 2):
        deliver((sequence, sequence * 3750, SLICE))
    deliver((3, 3 * 3750, single))  # finds the backlog full
    deliver((4, 4 * 3750, SLICE))
    decoding = asyncio.create_task(receiver.decode_video())
    while len(decoded) < 2:
        await asyncio.sleep(0.01)
    decoding.cancel()
    await receiver.close()

    assert decoded == [START + single, START + SLICE]


@pytest.mark.asyncio
async def test_a_playout_delay_of_several_seconds_drops_no_pictures(tap):
    async with Hub() as hub:
        show = performer(hub, playout_delay=3.0)
        await asyncio.wait_for(show.start(Room()), 10)
        [leg] = tap.instances
        now = time.monotonic()
        # What arrives in the 4 s before the first of these pictures is due.
        for index in range(96):
            leg.video.put(now + index / 24, object())
        await show.aclose()

    assert "video_frames_dropped" not in show.report()["counters"]


class ScriptedLLM(llm.LLM):
    """Answers every request with the same text."""

    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    def chat(self, *, chat_ctx, tools=None, conn_options=APIConnectOptions(), **kwargs):
        return ScriptedStream(self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class ScriptedStream(llm.LLMStream):
    async def _run(self):
        delta = llm.ChoiceDelta(role="assistant", content=self._llm.reply)
        self._event_ch.send_nowait(llm.ChatChunk(id="reply", delta=delta))


class Voiced(Agent):
    def __init__(self, voice):
        super().__init__(instructions="Answer.")
        self._voice = voice

    def tts_node(self, text, model_settings):
        return self._voice.tts_node(text)


REPLY = "The first sentence of the reply. And here is the second one, please."
SENTENCES = ["The first sentence of the reply.", "And here is the second one, please."]


def directions(hub):
    return [e["events"][0] for e in hub.received if e["type"] == "input_stream.append"]


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_an_agent_session_speaks_through_realita_and_can_be_interrupted(tap):
    async with Hub() as hub:
        show = performer(hub)
        await asyncio.wait_for(show.start(Room()), 10)
        # Close whatever happens: the hub waits for the session to end.
        try:
            [leg] = tap.instances
            voice = RealitaVoice(show)
            async with AgentSession(llm=ScriptedLLM(REPLY), aec_warmup_duration=None) as session:
                session.output.audio = voice
                await session.start(Voiced(voice))

                reply = session.generate_reply()
                await until(lambda: len(directions(hub)) == 2)
                assert [d["plan"][0]["say"] for d in directions(hub)] == SENTENCES
                # The reply is not over until Realita has been heard to finish it.
                await asyncio.sleep(0.1)
                assert not reply.done()
                # A pause after the first line does not end a reply of two.
                now = time.monotonic()
                leg.speech.push(np.full(960, 4000, np.int16), now)
                leg.speech.push(np.zeros(960, np.int16), now + 1.3)
                await asyncio.sleep(0.2)
                assert not reply.done()
                leg.speak()
                await asyncio.wait_for(reply.wait_for_playout(), 10)
                assert not reply.interrupted
                assert session.history.items[-1].text_content == REPLY

                reply = session.generate_reply()
                await until(lambda: len(directions(hub)) == 4)
                leg.speech.push(np.full(960, 4000, np.int16), 10.0)
                await until(lambda: session.agent_state == "speaking")
                await asyncio.wait_for(session.interrupt(), 10)
                await until(lambda: len(directions(hub)) == 5)
                assert directions(hub)[-1] == {"replace": True, "plan": [{"speech": "silent"}]}
                assert reply.interrupted

                # Realita mutes what follows a silent replace until a line replaces it.
                session.generate_reply()
                await until(lambda: len(directions(hub)) == 7)
                assert directions(hub)[5:] == [
                    {"replace": True, "plan": [{"speech": "speak", "say": SENTENCES[0]}]},
                    {"replace": False, "plan": [{"speech": "speak", "say": SENTENCES[1]}]},
                ]
        finally:
            await asyncio.wait_for(show.aclose(), 10)


class VoiceAgent(Hub):
    """A local voice agent in a text-only session: the test says what it hears
    and writes."""

    async def _serve(self, request):
        ws = self.ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "session.created"})
        async for message in ws:
            event = json.loads(message.data)
            self.received.append(event)
            if event["type"] == "session.update":
                await ws.send_json({"type": "session.updated"})
        return ws

    async def reply(self, text):
        item = {"id": "item_1", "type": "message", "role": "assistant"}
        for event in (
            {"type": "response.created", "response": {"id": "resp_1"}},
            {"type": "response.output_item.added", "item": item},
            {
                "type": "response.content_part.added",
                "item_id": "item_1",
                "part": {"type": "output_text"},
            },
            {"type": "response.output_text.delta", "item_id": "item_1", "delta": text[:12]},
            {"type": "response.output_text.delta", "item_id": "item_1", "delta": text[12:]},
            {"type": "response.output_text.done", "item_id": "item_1", "text": text},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.done", "response": {"id": "resp_1", "status": "completed"}},
        ):
            await self.ws.send_json(event)


@pytest.mark.asyncio
async def test_a_text_only_voice_agent_reply_is_spoken_by_realita_and_interrupted(tap):
    async with Hub() as hub, VoiceAgent() as brain:
        show = performer(hub)
        await asyncio.wait_for(show.start(Room()), 10)
        leg = tap.instances[0]
        try:
            voice = RealitaVoice(show)
            model = RealtimeModel(api_key="k", base_url=brain.base_url, modalities=["text"])
            async with AgentSession(llm=model, tts=voice.tts, aec_warmup_duration=None) as session:
                session.output.audio = voice
                replies, states = [], []
                session.on("speech_created", lambda ev: replies.append(ev.speech_handle))
                session.on("agent_state_changed", lambda ev: states.append(ev.new_state))
                await asyncio.wait_for(session.start(Voiced(voice)), 10)
                await until(lambda: brain.received)
                update = brain.received[0]["session"]
                assert update["output_modalities"] == ["text"]
                assert update["instructions"] == "Answer."

                await brain.reply(REPLY)
                await until(lambda: len(directions(hub)) == 2)
                assert [d["plan"][0]["say"] for d in directions(hub)] == SENTENCES
                leg.speech.push(np.full(960, 4000, np.int16), 0.0)
                await until(lambda: "speaking" in states)

                # The reply is written in full; the caller talks over Realita.
                await brain.ws.send_json({"type": "input_audio_buffer.speech_started"})
                await until(lambda: replies[0].done())
                assert replies[0].interrupted
                await until(lambda: len(directions(hub)) == 3)
                assert directions(hub)[-1] == {"replace": True, "plan": [{"speech": "silent"}]}
        finally:
            await model.aclose()
            await asyncio.wait_for(show.aclose(), 10)


class VADOnCue(vad.VAD):
    """Hears the caller start to speak when the test says so."""

    def __init__(self):
        super().__init__(capabilities=vad.VADCapabilities(update_interval=0.1))
        self.cue = asyncio.Event()

    def stream(self):
        return VADStreamOnCue(self)


class VADStreamOnCue(vad.VADStream):
    async def _main_task(self):
        await self._vad.cue.wait()
        self._event_ch.send_nowait(
            vad.VADEvent(
                type=vad.VADEventType.START_OF_SPEECH,
                samples_index=0,
                timestamp=0.0,
                speech_duration=0.2,
                silence_duration=0.0,
            )
        )
        await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(("warmup", "interrupted"), [(None, True), (0.5, True), (60.0, False)])
async def test_the_converse_example_interrupts_before_the_voice_agent_hears(
    tap, warmup, interrupted
):
    async with Hub() as hub, VoiceAgent() as brain:
        show = performer(hub)
        await asyncio.wait_for(show.start(Room()), 10)
        leg = tap.instances[0]
        try:
            voice = RealitaVoice(show)
            model = RealtimeModel(api_key="k", base_url=brain.base_url, modalities=["text"])
            local = VADOnCue()
            async with AgentSession(
                llm=model, tts=voice.tts, vad=local, aec_warmup_duration=warmup
            ) as session:
                interrupt_on_speech(session)
                session.output.audio = voice
                replies, states, users = [], [], []
                session.on("speech_created", lambda ev: replies.append(ev.speech_handle))
                session.on("agent_state_changed", lambda ev: states.append(ev.new_state))
                session.on("user_state_changed", lambda ev: users.append(ev.new_state))
                await asyncio.wait_for(session.start(Voiced(voice)), 10)
                await until(lambda: brain.received)

                await brain.reply(REPLY)
                await until(lambda: len(directions(hub)) == 2)
                leg.speech.push(np.full(960, 4000, np.int16), 0.0)
                await until(lambda: "speaking" in states)

                # The voice agent never sends speech_started here.
                local.cue.set()
                await until(lambda: "speaking" in users)
                if interrupted:
                    await until(lambda: len(directions(hub)) == 3)
                    assert replies[0].interrupted
                    assert directions(hub)[-1]["replace"]
                else:
                    await asyncio.sleep(0.2)
                    assert not replies[0].interrupted
                    assert len(directions(hub)) == 2
        finally:
            await model.aclose()
            await asyncio.wait_for(show.aclose(), 10)


@pytest.mark.asyncio
async def test_interrupt_drops_a_line_waiting_for_the_one_before_it(tap):
    async with Hub() as hub:
        show = performer(hub)
        await asyncio.wait_for(show.start(Room()), 10)
        try:
            lines = [asyncio.create_task(show.say(text)) for text in ("One.", "Two.")]
            await until(lambda: directions(hub))
            await show.interrupt()
            await asyncio.wait_for(asyncio.gather(*lines), 10)
            await until(lambda: len(directions(hub)) == 2)
            assert [d["plan"][0].get("say") for d in directions(hub)] == ["One.", None]
        finally:
            await asyncio.wait_for(show.aclose(), 10)


@pytest.mark.asyncio
async def test_say_returns_only_once_the_room_has_heard_the_line(tap):
    async with Hub() as hub:
        show = performer(hub, playout_delay=1.6)
        await asyncio.wait_for(show.start(Room()), 10)
        try:
            line = asyncio.create_task(show.say("One."))
            await until(lambda: directions(hub))
            tap.instances[0].speak()
            # 1.6 s until the room hears it start, 0.4 s more of its tail.
            await asyncio.sleep(1.8)
            assert not line.done()
            await asyncio.wait_for(line, 10)
        finally:
            await asyncio.wait_for(show.aclose(), 10)


def test_interrupted_speech_stays_muted_until_it_stops_and_a_new_line_is_sent():
    meter = _performer.SpeechMeter(_performer.Trace())
    loud, quiet = np.full(960, 4000, np.int16), np.zeros(960, np.int16)
    meter.push(loud, 100.0)
    meter.cut(100.0)
    # A pause between words before Realita can have taken the interruption.
    meter.push(quiet, 100.1)
    meter.push(quiet, 100.6)
    meter.resume()
    assert meter.cutting
    meter.push(loud, 100.9)
    meter.push(quiet, 101.0)
    assert meter.cutting and not meter.speaking
    meter.push(quiet, 101.4)
    assert not meter.cutting


CHUNK = 17 / 24  # seconds of audio Realita takes at a time


class LipSyncHub(Hub):
    """Takes the audio it is sent as Realita does: a chunk at a time, on its own
    clock, with silence for the samples that are not there yet."""

    def __init__(self):
        super().__init__()
        self.waiting = bytearray()
        self.played = bytearray()
        self.lead = 0.0

    async def perform(self, speech):
        size = round(CHUNK * 24000) * 2
        at = time.monotonic()
        while True:
            events, self.received = self.received, []
            for event in events:
                if event["type"] == "input_audio_buffer.append":
                    self.waiting += base64.b64decode(event["audio"])
                else:
                    self.received.append(event)
            self.lead = max(self.lead, len(self.waiting) / 48000)
            chunk = bytes(self.waiting[:size]).ljust(size, b"\0")
            del self.waiting[:size]
            self.played += chunk
            for offset in range(0, size, 960):
                await asyncio.sleep(max(0.0, at + offset / 48000 - time.monotonic()))
                speech.push(np.frombuffer(chunk[offset : offset + 960], np.int16), time.monotonic())
            at += CHUNK


def tone(seconds, level):
    """A sound with no silent sample, so that a hole in it shows."""
    return np.full(round(seconds * 24000), level, np.int16).tobytes()


class SpokenAgent(VoiceAgent):
    """A voice agent that speaks its replies, ``pace`` times as fast as realtime."""

    async def speak(self, number, pcm, pace):
        item = {"id": f"item_{number}", "type": "message", "role": "assistant"}
        ids = {"response_id": f"resp_{number}", "item_id": item["id"]}
        part = {"type": "response.content_part.added", **ids, "part": {"type": "audio"}}
        await self.ws.send_json({"type": "response.created", "response": {"id": f"resp_{number}"}})
        await self.ws.send_json({"type": "response.output_item.added", "item": item})
        await self.ws.send_json(part)
        for offset in range(0, len(pcm), 3840):  # 80 ms
            piece = base64.b64encode(pcm[offset : offset + 3840]).decode()
            await self.ws.send_json({"type": "response.output_audio.delta", **ids, "delta": piece})
            await asyncio.sleep(0.08 / pace)
        text = {"type": "response.output_audio_transcript.done", **ids, "transcript": REPLY}
        await self.ws.send_json(text)
        done = {"id": f"resp_{number}", "status": "completed"}
        await self.ws.send_json({"type": "response.output_item.done", "item": item})
        await self.ws.send_json({"type": "response.done", "response": done})


@pytest.mark.asyncio
@pytest.mark.parametrize("pace", [1.05, 50])
async def test_lip_sync_drives_realita_with_the_voice_agents_audio(tap, pace):
    async with LipSyncHub() as hub, SpokenAgent() as brain:
        show = performer(hub, lip_sync=True, playout_delay=0.2, params={"resolution": "864x480"})
        await asyncio.wait_for(show.start(Room()), 10)
        params = hub.received[0]["session"]["params"]
        assert (params["mode"], params["resolution"]) == ("refa2v", "864x480")
        realita = asyncio.create_task(hub.perform(tap.instances[0].speech))
        model = RealtimeModel(api_key="k", base_url=brain.base_url)
        try:
            with pytest.raises(RealitaError, match="audio, not text"):
                await show.say("Hello.")
            async with AgentSession(llm=model, aec_warmup_duration=None) as session:
                session.output.audio = RealitaVoice(show)
                replies = []
                session.on("speech_created", lambda ev: replies.append(ev.speech_handle))
                await asyncio.wait_for(session.start(Agent(instructions="Answer.")), 10)
                await until(lambda: brain.received)

                # A whole reply: heard complete, in order and without a hole.
                first = tone(3.03, 4000)
                await brain.speak(1, first, pace)
                await until(lambda: replies)
                await asyncio.wait_for(replies[0].wait_for_playout(), 10)
                assert not replies[0].interrupted
                assert session.history.items[-1].text_content == REPLY
                assert bytes(hub.played).strip(b"\0") == first.strip(b"\0")
                assert not show._speech.speaking

                # The caller talks over the second one: little more of it is played.
                hub.played.clear()
                speaking = asyncio.create_task(brain.speak(2, tone(6, 5000), pace))
                await until(lambda: show._speech.speaking)
                await brain.ws.send_json({"type": "input_audio_buffer.speech_started"})
                await until(lambda: len(replies) == 2 and replies[1].done())
                assert replies[1].interrupted
                speaking.cancel()
                done = {"id": "resp_2", "status": "cancelled"}
                await brain.ws.send_json({"type": "response.done", "response": done})

                # The reply after it is heard from its first sample.
                cuts = show._speech.cuts
                heard = []
                push = show._speech.push

                def listen(pcm, now):
                    push(pcm, now)
                    if not show._speech.cutting and pcm.any():
                        heard.append(pcm.copy())

                show._speech.push = listen
                last = tone(1.5, 6000)
                await brain.speak(3, last, pace)
                await until(lambda: len(replies) == 3)
                await asyncio.wait_for(replies[2].wait_for_playout(), 10)
                assert not replies[2].interrupted
                assert show._speech.cuts == cuts
                assert np.concatenate(heard).tobytes().strip(b"\0") == last
                # What was sent cannot be taken back, so little is sent ahead.
                interrupted = np.frombuffer(bytes(hub.played), np.int16) == 5000
                assert interrupted.sum() / 24000 < 2.5
                assert not directions(hub)
        finally:
            realita.cancel()
            await model.aclose()
            await asyncio.wait_for(show.aclose(), 10)
