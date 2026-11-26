#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""STT contract tests for ``urun_livekit.STT``.

Drives the adapter through LiveKit's public ``stt.STT`` /
``stt.RecognizeStream`` interface — ``push_frame``, ``flush``,
``end_input``, ``aclose``, async iteration of ``SpeechEvent`` — against
a real local WebSocket server speaking uRun's realtime transcription
wire. No live key, no network beyond localhost, CPU only.

The fake hub enforces the rules the hosted session enforces:

- the upgrade carries a bearer key, ``intent=transcription`` and the
  URL-encoded model — wrong values are refused before the upgrade
  completes (401 / 404);
- ``session.created`` on connect; a ``session.update`` naming a
  transcription model is refused with a typed error and no
  ``session.updated`` — the session is already bound to the model on
  its connect URL;
- an ``input_audio_buffer.append`` arriving before the
  ``session.update`` locks the session as plain realtime, which then
  refuses the transcription update;
- on ``input_audio_buffer.commit`` the next scripted utterance streams
  back: deltas, then the completed transcript.

Test controls layer the failure shapes the contract cares about onto
that server: a delayed ``session.updated`` ack (audio must be held in
order), a stalled ack (bounded waiting, loud failure), a connection
closed after a commit but before its final (ambiguous delivery is
surfaced as a failure, never a stale final), and a delayed final (the
clean end waits for the trailing transcript).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
from collections.abc import Awaitable

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import WSMsgType, web
from livekit import rtc
from livekit.agents import (
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    stt,
)
from yarl import URL

from urun_livekit import DEFAULT_MODEL, STT
from urun_livekit.stt import _realtime_url

API_KEY = "urun_sk_contract_test"
MODEL = "nemotron-3.5-asr:fp16"


def _frame(seconds: float, payload_byte: int = 0) -> rtc.AudioFrame:
    """A 24 kHz mono PCM16 frame filled with a repeating two-byte pattern."""
    samples = int(24000 * seconds)
    return rtc.AudioFrame(bytes([payload_byte, payload_byte]) * samples, 24000, 1, samples)


def _payload(payload_byte: int) -> bytes:
    """The exact wire bytes ``_frame(0.2, payload_byte)`` carries."""
    return bytes([payload_byte, payload_byte]) * int(24000 * 0.2)


def _conn_options(**kwargs) -> APIConnectOptions:
    """Short, non-retrying connection options for fast, decisive tests."""
    options = dict(timeout=5.0, max_retry=0) | kwargs
    return APIConnectOptions(**options)


class FakeHub:
    """A real local WebSocket server speaking uRun's realtime wire.

    Every client event is recorded in ``wire`` as
    ``(event_type, acked)`` tuples, where ``acked`` says whether the
    server had already answered the session update — the
    no-audio-before-ack rule is read off that log.
    """

    def __init__(
        self,
        *,
        model: str = MODEL,
        api_key: str = API_KEY,
        utterances: list[tuple[list[str], str]],
        ack_delay: float = 0.0,
        stall_ack: bool = False,
        final_delay: float = 0.0,
        close_before_final: bool = False,
        close_after_final: int = 0,
        drop_transcript: bool = False,
        lane_failure: bool = False,
        drop_before_ack: bool = False,
    ) -> None:
        self.model = model
        self.api_key = api_key
        # The scripted transcript responses: (interim deltas, final text)
        # per committed turn. Explicit — an empty list is an empty script,
        # never silently replaced by a default.
        self.utterances = list(utterances)
        self.ack_delay = ack_delay
        self.stall_ack = stall_ack
        self.final_delay = final_delay
        self.close_before_final = close_before_final
        # Drop the connection right after the Nth completed transcript:
        # an idle death between turns, on the wire after delivery.
        self.close_after_final = close_after_final
        # Answer the commit with a completed event that carries no
        # transcript field — a malformed server response.
        self.drop_transcript = drop_transcript
        # Answer the commit with the lane-failure event instead of a
        # completed transcript.
        self.lane_failure = lane_failure
        # Drop the connection right after session.created, before any
        # configuration ack — audio pushed meanwhile is held, never sent.
        # ``drop_gate`` holds the close until the test says a frame is
        # provably pending.
        self.drop_before_ack = drop_before_ack
        self.drop_gate = asyncio.Event()

        self.wire: list[tuple[str, bool]] = []
        self.upgrades: list[dict] = []
        self.sessions = 0
        self.session_updates: list[dict] = []
        self.appended: list[bytes] = []
        self.commits = 0
        self.errors: list[dict] = []
        self._runner: web.AppRunner | None = None
        self.url: str = ""

    async def start(self) -> FakeHub:
        app = web.Application()
        app.router.add_get("/v1/realtime", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        (_host, port) = self._runner.addresses[0]
        self.url = f"http://127.0.0.1:{port}/v1"
        return self

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization")
        self.upgrades.append(
            {
                "auth": auth,
                "path": request.path,
                "raw_path": request.raw_path,
                "model": request.query.get("model"),
                "intent": request.query.get("intent"),
            }
        )
        if auth != f"Bearer {self.api_key}":
            return web.Response(status=401, text="{}")
        if (
            request.query.get("intent") != "transcription"
            or request.query.get("model") != self.model
        ):
            return web.Response(status=404, text="{}")

        ws = web.WebSocketResponse()
        await ws.prepare(request)
        acked = False
        await ws.send_str(json.dumps({"type": "session.created", "session": {}}))
        self.sessions += 1
        if self.drop_before_ack and self.sessions == 1:
            # Only the FIRST session drops: the retry must be able to ack
            # and deliver the held audio. The gate lets the test close the
            # connection while a frame is provably held back.
            await self.drop_gate.wait()
            await ws.close()
            return ws
        # The transcript script is shared across sessions on this hub: a
        # reconnect continues where the dropped one left off.
        utterances = self.utterances
        ack_task: asyncio.Task[None] | None = None

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                event = json.loads(msg.data)
                kind = event.get("type")
                self.wire.append((kind, acked))

                if kind == "session.update":
                    session = event.get("session") or {}
                    audio_input = (session.get("audio") or {}).get("input") or {}
                    transcription = audio_input.get("transcription")
                    flat = session.get("input_audio_transcription")
                    model_claim = None
                    if isinstance(transcription, dict) and "model" in transcription:
                        model_claim = transcription["model"]
                    elif isinstance(flat, dict) and "model" in flat:
                        model_claim = flat["model"]
                    if model_claim is not None:
                        # The session is bound to its model at upgrade time.
                        await self._refuse(
                            ws,
                            "input_audio_transcription.model",
                            "a session.update must not name a transcription model",
                        )
                        break
                    if self.appended and not self.session_updates:
                        # An append reached the server before any update: the
                        # session locked as plain realtime; refuse the update.
                        await self._refuse(
                            ws, "session.type", "audio appended before configuration"
                        )
                        break
                    self.session_updates.append(event)
                    if self.stall_ack:
                        continue

                    async def _ack() -> None:
                        # The ack runs as its own task so the read loop keeps
                        # reading while it sleeps: an append the client sends
                        # during the delay is recorded with acked=False, which
                        # is what the no-audio-before-ack test reads off the
                        # wire log. A synchronous sleep here would hide it.
                        nonlocal acked
                        if self.ack_delay:
                            await asyncio.sleep(self.ack_delay)
                        acked = True
                        await ws.send_str(json.dumps({"type": "session.updated"}))

                    ack_task = asyncio.create_task(_ack())

                elif kind == "input_audio_buffer.append":
                    self.appended.append(base64.b64decode(event["audio"]))

                elif kind == "input_audio_buffer.commit":
                    self.commits += 1
                    if self.close_before_final:
                        await ws.close()
                        break
                    if self.lane_failure:
                        # The GA lane-fault event: the committed item gets NO
                        # completed transcript.
                        await ws.send_str(
                            json.dumps(
                                {
                                    "type": "conversation.item.input_audio_transcription.failed",
                                    "item_id": f"item_{self.commits}",
                                    "error": {
                                        "type": "server_error",
                                        "code": "turn_lane_fault",
                                        "message": "the transcription lane failed",
                                    },
                                }
                            )
                        )
                    elif self.drop_transcript:
                        # A completed event with no transcript field at all.
                        await ws.send_str(
                            json.dumps(
                                {"type": "conversation.item.input_audio_transcription.completed"}
                            )
                        )
                    elif utterances:
                        deltas, final_text = utterances.pop(0)
                        if self.final_delay:
                            await asyncio.sleep(self.final_delay)
                        for delta in deltas:
                            await ws.send_str(
                                json.dumps(
                                    {
                                        "type": "conversation.item.input_audio_transcription.delta",
                                        "delta": delta,
                                    }
                                )
                            )
                        await ws.send_str(
                            json.dumps(
                                {
                                    "type": "conversation.item.input_audio_transcription.completed",
                                    "transcript": final_text,
                                }
                            )
                        )
                    if self.close_after_final and self.commits >= self.close_after_final:
                        await ws.close()
                        break
        finally:
            # A handler that exits with a pending ack (a refusal, a close,
            # the client leaving) cancels it: the task must not outlive the
            # session it was created for.
            if ack_task is not None and not ack_task.done():
                ack_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ack_task

        return ws

    def _refuse(self, ws: web.WebSocketResponse, param: str, message: str) -> Awaitable[None]:
        """Answer a bad update with a typed error, never silence."""
        error = {
            "type": "error",
            "code": "unsupported_field",
            "param": param,
            "message": message,
        }
        self.errors.append(error)
        return ws.send_str(json.dumps(error))


@pytest_asyncio.fixture
async def hub() -> FakeHub:
    fake = await FakeHub(utterances=[(["pla"], "platform")]).start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest_asyncio.fixture
async def make_stt():
    """A factory that builds adapters the exact public-API way and closes
    them (and their streams and sessions) at teardown."""
    adapters: list[STT] = []

    def _make(fake: FakeHub, **kwargs) -> STT:
        adapter = STT(model=MODEL, api_key=API_KEY, base_url=fake.url, **kwargs)
        adapters.append(adapter)
        return adapter

    yield _make
    for adapter in adapters:
        await adapter.aclose()


async def collect_finals(stream) -> list[str]:
    """Consume the stream to its end, returning the finals it emitted."""
    finals: list[str] = []
    async for ev in stream:
        if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
            finals.append(ev.alternatives[0].text)
    return finals


def _push_turn(stream, seconds: float = 0.2) -> None:
    """One turn of audio, closed by a boundary flush."""
    stream.push_frame(_frame(seconds))
    stream.flush()


# -- URL derivation ------------------------------------------------------


def test_realtime_url_derivation_prod_and_dev() -> None:
    assert _realtime_url("https://inference.urun.sh/v1", MODEL) == (
        "wss://inference.urun.sh/v1/realtime?intent=transcription&model=nemotron-3.5-asr%3Afp16"
    )
    assert _realtime_url("http://localhost:8000/v1/", MODEL) == (
        "ws://localhost:8000/v1/realtime?intent=transcription&model=nemotron-3.5-asr%3Afp16"
    )
    with pytest.raises(ValueError):
        _realtime_url("ftp://inference.urun.sh/v1", MODEL)


# -- the wire contract ---------------------------------------------------


@pytest.mark.asyncio
async def test_upgrade_binds_url_model_intent_and_auth(hub: FakeHub, make_stt) -> None:
    stt = make_stt(hub)
    stream = stt.stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()
    await collect_finals(stream)

    (upgrade,) = hub.upgrades
    assert upgrade["auth"] == f"Bearer {API_KEY}"
    assert upgrade["path"] == "/v1/realtime"
    assert upgrade["intent"] == "transcription"
    assert upgrade["model"] == MODEL
    # The model rode the URL fully encoded (the raw wire bytes).
    assert "model=nemotron-3.5-asr%3Afp16" in upgrade["raw_path"]


@pytest.mark.asyncio
async def test_wrong_model_on_the_url_is_refused_before_upgrade(make_stt) -> None:
    fake = await FakeHub(model="other-asr:fp16", utterances=[]).start()
    try:
        stream = make_stt(fake).stream(conn_options=_conn_options())
        stream.push_frame(_frame(0.2))
        stream.end_input()
        with pytest.raises(APIStatusError) as exc_info:
            await collect_finals(stream)
        assert exc_info.value.status_code == 404
    finally:
        await fake.stop()


@pytest.mark.asyncio
async def test_session_update_selects_transcription_without_model_or_server_vad(
    hub: FakeHub,
    make_stt,
) -> None:
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()
    await collect_finals(stream)

    (update,) = hub.session_updates
    assert update["type"] == "session.update"
    assert update["session"]["type"] == "transcription"
    audio_input = update["session"]["audio"]["input"]
    assert audio_input["format"] == {"type": "audio/pcm", "rate": 24000}
    assert audio_input["transcription"] == {"language": "en"}
    assert "model" not in audio_input["transcription"]
    assert audio_input["turn_detection"] is None


# -- the turn contract ---------------------------------------------------


@pytest.mark.asyncio
async def test_two_turns_with_a_clipped_final_word(hub: FakeHub, make_stt) -> None:
    hub.utterances = [(["plat", "form"], "platform"), (["sev", "en"], "seven")]
    stream = make_stt(hub).stream(conn_options=_conn_options())

    interims: list[str] = []
    finals: list[str] = []

    async def consume() -> None:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.INTERIM_TRANSCRIPT:
                interims.append(ev.alternatives[0].text)
            elif ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)

    consumer = asyncio.create_task(consume())

    _push_turn(stream)
    # The second turn is clipped: end_input() with no trailing silence.
    _push_turn(stream)
    stream.end_input()

    await asyncio.wait_for(consumer, 5.0)
    assert finals == ["platform", "seven"]
    # The deltas streamed as running interim text; the finals replaced them.
    assert interims == ["plat", "platform", "sev", "seven"]
    # Exactly one commit per turn: no duplicate on flush + end_input.
    assert hub.commits == 2


@pytest.mark.asyncio
async def test_flush_followed_by_end_input_does_not_duplicate(hub: FakeHub, make_stt) -> None:
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()
    assert await collect_finals(stream) == ["platform"]
    assert hub.commits == 1


@pytest.mark.asyncio
async def test_empty_turns_are_never_committed(hub: FakeHub, make_stt) -> None:
    stream = make_stt(hub).stream(conn_options=_conn_options())
    # Two boundaries with no audio between them: nothing to finalize.
    stream.flush()
    stream.end_input()
    assert await collect_finals(stream) == []
    assert hub.commits == 0
    assert hub.appended == []


# -- the ack contract ----------------------------------------------------


@pytest.mark.asyncio
async def test_no_audio_reaches_the_server_before_the_ack(hub: FakeHub, make_stt) -> None:
    hub.ack_delay = 0.4
    stream = make_stt(hub).stream(conn_options=_conn_options())

    # Push everything while the session is still unacknowledged.
    stream.push_frame(_frame(0.2))
    stream.push_frame(_frame(0.2))
    stream.flush()
    stream.end_input()

    assert await collect_finals(stream) == ["platform"]
    # Every append and commit on the wire rode AFTER session.updated.
    (update_event, *rest) = [(kind, acked) for kind, acked in hub.wire]
    assert update_event == ("session.update", False)
    wire_kinds = ("input_audio_buffer.append", "input_audio_buffer.commit")
    assert all(acked for kind, acked in rest if kind in wire_kinds)
    assert len(hub.appended) == 2


@pytest.mark.asyncio
async def test_fake_hub_records_appends_sent_before_the_ack(hub: FakeHub) -> None:
    """The hub's delayed ack runs while it keeps reading: an append sent
    between ``session.update`` and ``session.updated`` is recorded with
    ``acked=False`` — which is what lets the no-audio-before-ack test
    actually catch a violation instead of reading it back as acked."""
    hub.ack_delay = 0.4
    update = {
        "type": "session.update",
        "session": {
            "type": "transcription",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {"language": "en"},
                    "turn_detection": None,
                }
            },
        },
    }
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(
            URL(_realtime_url(hub.url, MODEL), encoded=True),
            headers={"Authorization": f"Bearer {API_KEY}"},
        ) as ws:
            created = json.loads((await ws.receive()).data)
            assert created["type"] == "session.created"
            await ws.send_str(json.dumps(update))
            # Sent while the hub is still sleeping toward its ack.
            await ws.send_str(json.dumps({"type": "input_audio_buffer.append", "audio": ""}))
            async with asyncio.timeout(5):
                while True:
                    msg = json.loads((await ws.receive()).data)
                    if msg["type"] == "session.updated":
                        break
    assert ("session.update", False) in hub.wire
    assert ("input_audio_buffer.append", False) in hub.wire


@pytest.mark.asyncio
async def test_stalled_ack_fails_loudly_at_clean_end(
    hub: FakeHub, make_stt, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urun_livekit.stt as stt_module

    monkeypatch.setattr(stt_module, "_EOF_ACK_DRAIN_TIMEOUT", 0.2)
    hub.stall_ack = True
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()
    with pytest.raises(APIConnectionError) as exc_info:
        await collect_finals(stream)
    assert "held-back" in str(exc_info.value)


@pytest.mark.asyncio
async def test_failure_before_ack_surfaces_promptly(hub: FakeHub, make_stt) -> None:
    """A connection that dies before the configuration ack fails the stream
    at once — the sender parked on the ack wait is woken by the receiver's
    recorded failure instead of outliving the full drain timeout."""
    hub.drop_before_ack = True
    stream = make_stt(hub).stream(conn_options=_conn_options())
    stream.push_frame(_frame(0.2))
    stream.end_input()
    # Let the sender park on the ack wait before the hub closes.
    await asyncio.sleep(0.2)
    hub.drop_gate.set()

    started = time.monotonic()
    with pytest.raises(APIConnectionError) as exc_info:
        await collect_finals(stream)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"the failure took {elapsed:.2f}s to surface"
    # The held audio was never sent, so the failure stays retryable: a
    # fresh session can still deliver it.
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_retry_after_failure_before_ack_re_delivers_held_audio(
    hub: FakeHub, make_stt
) -> None:
    """The failure-before-ack wake must not mask unsent audio: with retry
    budget left, the held-back frame rides the fresh session and the
    utterance still arrives."""
    hub.drop_before_ack = True
    stream = make_stt(hub).stream(conn_options=_conn_options(max_retry=3, retry_interval=0.05))
    stream.push_frame(_frame(0.2))
    stream.end_input()
    # Let the sender park on the ack wait before the hub closes.
    await asyncio.sleep(0.2)
    hub.drop_gate.set()

    assert await collect_finals(stream) == ["platform"]
    assert len(hub.upgrades) >= 2


# -- endings: clean, ambiguous, cancelled --------------------------------


@pytest.mark.asyncio
async def test_clean_end_waits_boundedly_for_the_trailing_final(hub: FakeHub, make_stt) -> None:
    hub.utterances = [(["sev"], "seven")]
    hub.final_delay = 0.3
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()
    assert await collect_finals(stream) == ["seven"]


@pytest.mark.asyncio
async def test_close_before_final_surfaces_failure_not_a_stale_final(
    hub: FakeHub,
    make_stt,
) -> None:
    hub.close_before_final = True
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()

    finals: list[str] = []
    with pytest.raises(APIConnectionError) as exc_info:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)
    assert finals == []
    assert exc_info.value.retryable is False
    assert "ambiguous" in str(exc_info.value)


@pytest.mark.asyncio
async def test_idle_drop_between_turns_retries_without_losing_the_next_turn(
    hub: FakeHub,
    make_stt,
) -> None:
    """The connection drops idle between turns; the retry still delivers
    turn two — including the frame that sat undelivered at the drop."""
    hub.close_after_final = 1
    hub.utterances = [(["pla"], "platform"), (["sev"], "seven")]
    stream = make_stt(hub).stream(conn_options=_conn_options(max_retry=3, retry_interval=0.05))
    _push_turn(stream)

    finals: list[str] = []

    async def consume() -> None:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)

    consumer = asyncio.create_task(consume())

    # Turn one's final rides the first session.
    for _ in range(500):
        if finals:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the first final never arrived")

    # The drop is recorded after the final is consumed. A recorded failure
    # has no public surface — the stream just retries — so the regression
    # test polls the flag that drives the retention path.
    for _ in range(500):
        if stream._failure is not None:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the idle drop was never recorded")

    # Turn two arrives after the drop. Its frame was never delivered: the
    # fresh session replays it and the turn still commits.
    stream.push_frame(_frame(0.2))
    stream.flush()
    stream.end_input()

    await asyncio.wait_for(consumer, 10.0)
    assert finals == ["platform", "seven"]
    assert hub.commits == 2
    assert len(hub.upgrades) >= 2


@pytest.mark.asyncio
async def test_malformed_completed_event_fails_the_stream_loudly(
    hub: FakeHub,
    make_stt,
) -> None:
    hub.drop_transcript = True
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()

    finals: list[str] = []
    with pytest.raises(APIStatusError) as exc_info:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)
    # No silent empty final; the counter never reports delivery.
    assert finals == []
    assert exc_info.value.retryable is False
    assert "transcript" in str(exc_info.value)


@pytest.mark.asyncio
async def test_transcription_failed_event_surfaces_the_lane_fault(
    hub: FakeHub,
    make_stt,
) -> None:
    hub.lane_failure = True
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)
    stream.end_input()

    finals: list[str] = []
    with pytest.raises(APIStatusError) as exc_info:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)
    # The lane fault is surfaced, not timed out into an ambiguous error and
    # not swallowed as an empty final.
    assert finals == []
    assert exc_info.value.retryable is False
    assert "transcription failed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_retry_keeps_a_continuing_utterance_in_one_turn(hub: FakeHub, make_stt) -> None:
    """The connection drops before the ack while a frame is held; the
    utterance that continues after the retry joins the same turn."""
    hub.drop_before_ack = True
    hub.utterances = [(["whole"], "the whole utterance")]
    stream = make_stt(hub).stream(conn_options=_conn_options(max_retry=3, retry_interval=0.05))
    stream.push_frame(_frame(0.2, 0x11))  # held before the configuration ack

    finals: list[str] = []

    async def consume() -> None:
        async for ev in stream:
            if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
                finals.append(ev.alternatives[0].text)

    consumer = asyncio.create_task(consume())

    # The pre-ack drop fires only once the frame is provably pending: the
    # hub closes the first session while that exact audio is held back.
    for _ in range(500):
        if stream._pending_bytes > 0:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the frame was never held back before the drop")
    hub.drop_gate.set()

    # A recorded failure has no public surface — the stream just retries —
    # so the regression test polls the flag that drives the retention path.
    for _ in range(500):
        if stream._failure is not None:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the pre-ack drop was never recorded")

    # The utterance continues after the retry: it must stay one turn.
    stream.push_frame(_frame(0.2, 0x22))
    stream.flush()
    stream.end_input()

    await asyncio.wait_for(consumer, 10.0)
    assert finals == ["the whole utterance"]
    # Held and continued audio committed exactly once — no boundary was
    # invented between the held frame and its continuation.
    assert hub.commits == 1
    assert len(hub.upgrades) >= 2
    # Both payloads reached the hub, complete and in order: the held frame
    # survived the drop and led the continuation on the retry connection.
    assert hub.appended == [_payload(0x11), _payload(0x22)]


@pytest.mark.asyncio
async def test_cancellation_discards_the_pending_final(hub: FakeHub, make_stt) -> None:
    hub.final_delay = 2.0
    stream = make_stt(hub).stream(conn_options=_conn_options())
    _push_turn(stream)

    events: list[stt.SpeechEvent] = []

    async def consume() -> None:
        async for ev in stream:
            events.append(ev)

    consumer = asyncio.create_task(consume())
    # Wait until the commit actually went out, then cancel mid-final.
    for _ in range(500):
        if hub.commits >= 1:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("the commit never reached the hub")
    await stream.aclose()
    await asyncio.wait_for(consumer, 2.0)

    # The cancelled turn emitted no final — the delivery was abandoned.
    assert not any(ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT for ev in events)


# -- the public-API surface ----------------------------------------------


def test_stt_requires_key_and_rejects_blank_model() -> None:
    with pytest.raises(ValueError):
        STT(api_key="", base_url="https://inference.urun.sh/v1")
    with pytest.raises(ValueError):
        STT(api_key=API_KEY, model="  ")
    with pytest.raises(ValueError):
        STT(api_key=API_KEY, base_url="not a url")


def test_capabilities_declare_streaming_interim_and_manual_flush() -> None:
    adapter = STT(api_key=API_KEY, base_url="https://inference.urun.sh/v1")
    assert adapter.capabilities.streaming is True
    assert adapter.capabilities.interim_results is True
    assert adapter.capabilities.manual_flush is True
    assert adapter.model == DEFAULT_MODEL
