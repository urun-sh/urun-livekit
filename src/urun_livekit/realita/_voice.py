#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""The Realita performer as the voice of a LiveKit agent."""

from __future__ import annotations

import asyncio
import logging
import textwrap
import time
from collections.abc import AsyncIterable

from livekit import rtc
from livekit.agents import DEFAULT_API_CONNECT_OPTIONS, APIConnectOptions, tokenize, tts
from livekit.agents.voice import io

from ._performer import _DRIVE_CHUNK, _DRIVE_RATE, RealitaError, RealitaPerformer

logger = logging.getLogger("urun_livekit")

# A frame's userdata key for the text Realita is to speak.
_LINE = "urun_livekit.realita.line"
# The longest line a Realita direction takes.
_MAX_LINE = 500
# Realita's speaking rate, and the time it adds to each line.
_WORDS_PER_SECOND = 2.5
_LINE_PADDING = 0.5
# No speech is faster; the meter counts 20 ms frames, so 50 to a second.
_FASTEST_WORDS_PER_SECOND = 4.0
_FPS = 50
# lip_sync audio, in bytes of PCM16: what a reply starts with, what is sent at a
# time, and one 20 ms packet. Realita can take its first chunk at once and the
# next one 0.71 s later, so audio that arrives at realtime needs a chunk and a
# margin in hand, or the second chunk has a hole.
_FIRST_AUDIO = int((_DRIVE_CHUNK + 0.2) * _DRIVE_RATE) * 2
_AUDIO_BLOCK = _DRIVE_RATE // 10 * 2
_AUDIO_PACKET = _DRIVE_RATE // 50 * 2


class _NoSynthesis(tts.TTS):
    """Stands in for a TTS: an ``AgentSession`` asks for one before it gives a
    realtime model's text to ``tts_node``."""

    def __init__(self) -> None:
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=True), sample_rate=48000, num_channels=1
        )

    def synthesize(
        self, text: str, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS
    ) -> tts.ChunkedStream:
        raise NotImplementedError("Realita speaks the text: use RealitaVoice.tts_node")


class RealitaVoice(io.AudioOutput):
    """Speaks an ``AgentSession``'s replies with a :class:`RealitaPerformer`.

    Realita generates the speech from the reply's text, so nothing synthesizes
    it. Give the voice to the session as its audio output, and use it as the
    agent's ``tts_node``. With uRun's voice agent hearing the caller and
    writing the replies::

        voice = RealitaVoice(performer)

        class Host(Agent):
            def tts_node(self, text, model_settings):
                return voice.tts_node(text)

        session = AgentSession(llm=RealtimeModel(modalities=["text"]), tts=voice.tts)
        session.output.audio = voice
        await session.start(
            Host(instructions="..."), room=room,
            room_options=RoomOptions(
                audio_output=False,
                text_output=TextOutputOptions(sync_transcription=False),
            ),
        )

    A session with its own STT and LLM needs ``tts`` only for ``session.say()``.

    Keep transcription synchronisation off: the session would pace the text by
    the silent frames and record all of an interrupted reply.

    Each sentence is sent to Realita as soon as the language model has written
    it. When the session interrupts a reply, the published audio goes silent
    and the sentences not yet spoken are dropped; an interrupted reply cannot be
    resumed. The chat history then keeps as many words as Realita's speaking
    rate of 2.5 words a second puts before the interruption, an estimate.

    A performer with ``lip_sync=True`` speaks the session's own audio instead:
    the voice agent's, or that of the session's TTS. Such a session needs
    neither ``voice.tts`` nor the ``tts_node``, and transcription
    synchronisation stays on::

        session = AgentSession(llm=RealtimeModel())
        session.output.audio = RealitaVoice(performer)
        await session.start(
            Agent(instructions="..."), room=room,
            room_options=RoomOptions(audio_output=False),
        )

    After an interruption the published audio goes silent at once. Realita still
    plays the audio it already has, so the lips can move for up to 3 s longer.
    """

    def __init__(self, performer: RealitaPerformer) -> None:
        self._lip_sync = performer._lip_sync
        super().__init__(
            label="Realita",
            capabilities=io.AudioOutputCapabilities(pause=False),
            # The session resamples its audio to this.
            sample_rate=_DRIVE_RATE if self._lip_sync else None,
        )
        self.tts: tts.TTS = _NoSynthesis()
        """The ``tts`` of a session whose realtime model replies in text."""
        self._performer = performer
        # The reply being spoken: its words, how long it should take, what
        # to wait for, and whether all of it has been sent.
        self._words: list[str] = []
        self._length = 0.0
        self._sent: tuple[int, int] | None = None
        # lip_sync: the reply's audio not sent yet, whether sending it failed,
        # and the task sending its end.
        self._audio = bytearray()
        self._lost = False
        self._rest: asyncio.Task[None] | None = None
        self._complete = asyncio.Event()
        self._playback: asyncio.Task[None] | None = None
        self._started_at: float | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def tts_node(self, text: AsyncIterable[str]) -> AsyncIterable[rtc.AudioFrame]:
        """Split a reply into sentences for Realita.

        The frames carry the text to :meth:`capture_frame`, which the session
        calls when the reply is due to be heard; they hold no sound.
        """
        if self._lip_sync:
            raise RealitaError("a lip_sync performer speaks audio: leave tts_node as it is")
        sentences = tokenize.blingfire.SentenceTokenizer().stream()

        async def read() -> None:
            async for chunk in text:
                sentences.push_text(chunk)
            sentences.end_input()

        reader = asyncio.create_task(read())
        try:
            async for sentence in sentences:
                for line in textwrap.wrap(sentence.token.strip(), _MAX_LINE):
                    frame = rtc.AudioFrame.create(48000, 1, 480)
                    frame.userdata[_LINE] = line
                    yield frame
            await reader
        finally:
            reader.cancel()
            await sentences.aclose()

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if self._playback is None:
            self._words, self._length, self._sent = [], 0.0, None
            self._started_at = None
            self._audio, self._lost = bytearray(), False
            self._complete = asyncio.Event()
            self._playback = asyncio.create_task(self._play(self._complete))
        if self._lip_sync:
            if frame.sample_rate != _DRIVE_RATE or frame.num_channels != 1:
                raise ValueError(f"lip_sync takes mono audio at {_DRIVE_RATE} Hz")
            self._audio += frame.data.tobytes()
            self._length += frame.duration
            if self._sent is not None or len(self._audio) >= _FIRST_AUDIO:
                await self._send_audio(_AUDIO_BLOCK)
            return
        line = frame.userdata.get(_LINE)
        if not line:
            return
        try:
            sent = await self._performer._queue(line)
        except RealitaError as error:
            logger.error("Realita could not speak a line: %s", error)
            return
        words = line.split()
        self._words += words
        self._length += len(words) / _WORDS_PER_SECOND + _LINE_PADDING
        self._sent = sent

    async def _send_audio(self, least: int) -> None:
        """Send the reply's audio in blocks while at least ``least`` bytes wait."""
        audio = self._audio
        try:
            if self._sent is None:
                self._sent = self._performer._expect("audio_sent")[1]
            while len(audio) >= least:
                block = bytes(audio[:_AUDIO_BLOCK])
                del audio[:_AUDIO_BLOCK]
                await self._performer._drive(block)
        except RealitaError as error:
            audio.clear()
            if not self._lost:
                logger.error("Realita could not speak the audio: %s", error)
            self._lost = True  # said once for each reply

    async def _send_rest(self, complete: asyncio.Event) -> None:
        # The hub forwards whole packets: fill the last one.
        self._audio += bytes(-len(self._audio) % _AUDIO_PACKET)
        await self._send_audio(1)
        complete.set()

    def flush(self) -> None:
        super().flush()
        if self._lip_sync and self._playback is not None:
            self._rest = asyncio.create_task(self._send_rest(self._complete))
        else:
            self._complete.set()

    def clear_buffer(self) -> None:
        playback = self._playback
        if playback is None:
            return
        self._playback = None
        playback.cancel()
        if self._rest is not None:
            self._rest.cancel()
        heard = 0.0 if self._started_at is None else time.monotonic() - self._started_at
        self._spawn(self._interrupt())
        spoken = " ".join(self._words[: int(heard * _WORDS_PER_SECOND)])
        self.on_playback_finished(
            playback_position=min(heard, self._length) if self._lip_sync else heard,
            interrupted=True,
            synchronized_transcript=None if self._lip_sync else spoken,
        )

    async def _play(self, complete: asyncio.Event) -> None:
        """Report the reply's playback to the session as Realita speaks it."""
        try:
            await self._await_first_line(complete)
            if self._sent is not None:
                voiced = self._sent[0]
                await self._performer._started(self._sent)
                self._started_at = time.monotonic()
                self.on_playback_started(created_at=time.time())
                await complete.wait()
                if self._lip_sync:
                    await self._performer._heard(self._sent, self._started_at + self._length)
                else:
                    # No voice says this many words in less.
                    at_least = voiced + int(len(self._words) / _FASTEST_WORDS_PER_SECOND * _FPS)
                    await self._performer._spoken(self._sent, self._length, at_least)
        except RealitaError as error:
            logger.error("Realita stopped speaking: %s", error)
        heard = 0.0 if self._started_at is None else time.monotonic() - self._started_at
        self._playback = None
        self.on_playback_finished(playback_position=heard, interrupted=False)

    async def _await_first_line(self, complete: asyncio.Event) -> None:
        while self._sent is None and not complete.is_set():
            await asyncio.sleep(0.01)

    async def _interrupt(self) -> None:
        try:
            await self._performer.interrupt()
        except RealitaError as error:
            logger.error("%s", error)

    def _spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
