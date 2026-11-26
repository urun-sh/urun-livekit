#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""uRun STT for LiveKit Agents.

Implements commit-driven streaming speech-to-text on LiveKit's public
``stt.STT`` / ``stt.RecognizeStream`` interfaces, backed by uRun's
realtime transcription session (``wss://<base>/v1/realtime`` — the
OpenAI Realtime transcription wire, with the session's model bound at
WebSocket upgrade time).

The design points that make it a drop-in ``stt=...`` for an
``AgentSession``:

- **One VAD, in the session.** The stream declares ``manual_flush`` so
  LiveKit owns the turn boundaries: the session's VAD end-of-speech and
  turn commits arrive as a flush on the stream. The adapter owns no VAD
  and runs no server-side turn detection.
- **The URL binds the model.** The model rides the connect URL
  (``?model=...``, URL-encoded); the ``session.update`` selects the
  transcription configuration without naming a nested model and with
  server-side turn detection off.
- **No audio before the ack.** An ``input_audio_buffer.append`` that
  reaches the server before its ``session.update`` locks the session
  as a plain realtime session, which then refuses the transcription
  update — no transcripts, ever. Audio and boundaries are held back in
  order until ``session.updated``, then delivered in order.
- **Commit-driven finals.** The server finalizes a turn only when the
  client commits, so every boundary flush commits the buffered audio.
  Only nonempty turns are committed, which also makes the natural
  ``flush()`` followed by ``end_input()`` sequence a single commit, not
  two.
- **Honest endings.** A clean input end waits, bounded, for the
  trailing final. An ambiguous delivery — a connection that drops with
  audio the server may or may not have heard, a commit whose final
  never arrives — fails loudly instead of replaying audio or emitting
  a stale final. Cancellation discards the pending final: nothing is
  emitted after the stream is closed.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import weakref
from collections import deque
from urllib.parse import quote_plus, urlparse, urlunparse

import aiohttp
from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIError,
    APIStatusError,
    APITimeoutError,
    LanguageCode,
    stt,
    utils,
)
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import is_given
from livekit.agents.utils.aio import ChanClosed
from yarl import URL

__all__ = ["STT"]

logger = logging.getLogger("urun_livekit")

SAMPLE_RATE = 24000
"""The uRun realtime transcription session's input format: 24 kHz mono PCM16."""

DEFAULT_MODEL = "nemotron-3.5-asr:fp16"
"""Default STT model id (the shared nemotron ASR card)."""

DEFAULT_BASE_URL = "https://inference.urun.sh/v1"
"""Default HTTP API root; the WebSocket URL is derived from it."""

_PENDING_MAX_BYTES = 60 * SAMPLE_RATE * 2
"""Held-back audio cap while the session is not configured, in bytes.

The hold bridges a sub-second configuration window; this much backlog
means the session is dead, and failing loudly beats discarding speech.
"""

_EOF_ACK_DRAIN_TIMEOUT = 2.0
"""Seconds the clean end waits for a late session configuration before
giving up on held-back audio. Past the wait the stream fails loudly
(through the retry budget when retries remain — held-back audio was
never sent, so a fresh session can still deliver it) rather than
closing in silence."""

_TRAILING_FINAL_TIMEOUT = 2.0
"""Seconds the clean end waits for the final of the trailing committed
turn. A commit is answered by a final; a clean end that outlives this
wait is an ambiguous delivery, not a success."""

_NO_INPUT = object()
"""Marker for a sender wake-up that carried no input item (the receiver
signalled; the input channel still has nothing to say)."""


def _realtime_url(base_url: str, model: str) -> str:
    """Derive the realtime WebSocket URL from an HTTP ``/v1`` root.

    ``https://host/v1`` dials ``wss://host/v1/realtime``, ``http`` dials
    ``ws``, and the model rides the URL fully URL-encoded — the session
    is bound to it at upgrade time.
    """
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"base_url must be an http(s) /v1 API root, got {base_url!r}")
    if not parsed.netloc:
        raise ValueError(f"base_url must be an absolute URL, got {base_url!r}")
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = parsed.path.rstrip("/") + "/realtime"
    query = f"intent=transcription&model={quote_plus(model)}"
    return urlunparse((scheme, parsed.netloc, path, "", query, ""))


class STT(stt.STT):
    """Streaming STT backed by uRun's realtime transcription session.

    Args:
        model: The uRun STT model id, bound to the session at WebSocket
            upgrade time.
        api_key: The uRun organization API key, required at
            construction; callers resolve it from their environment.
        base_url: The HTTP API root ending in ``/v1`` — the same value
            the LLM and TTS legs take. The adapter derives the WebSocket
            scheme, path and encoded model from it; callers never
            construct a transcription session, URL, ack or commit.
        language: The transcription language reported in the session
            update (``stream(language=...)`` overrides it per stream).
    """

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        language: str = "en",
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("STT needs a model id to bind the session to; model is empty")
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("STT requires a nonempty uRun API key: pass api_key=... explicitly.")
        # Validate the derivation eagerly so a malformed base_url fails at
        # construction, not on the first stream.
        _realtime_url(base_url, model)

        self._model_id = model
        self._api_key = api_key
        self._base_url = base_url
        self._language = language

        super().__init__(
            capabilities=stt.STTCapabilities(
                streaming=True,
                interim_results=True,
                manual_flush=True,
                # uRun's transcription session is realtime-only; there is
                # no batch recognize() on the hub's /v1 surface to back it.
                offline_recognize=False,
            )
        )
        self._streams = weakref.WeakSet[UrunRealtimeStream]()
        self._client_session: aiohttp.ClientSession | None = None

    @property
    def model(self) -> str:
        return self._model_id

    @property
    def provider(self) -> str:
        return urlparse(self._base_url).netloc or "urun"

    async def _recognize_impl(
        self,
        buffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.SpeechEvent:
        raise NotImplementedError("uRun STT is streaming-only; use stream()")

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> UrunRealtimeStream:
        resolved_language = language if is_given(language) else self._language
        stream = UrunRealtimeStream(
            stt=self,
            conn_options=conn_options,
            language=resolved_language,
        )
        self._streams.add(stream)
        return stream

    async def aclose(self) -> None:
        for stream in list(self._streams):
            await stream.aclose()
        if self._client_session is not None:
            await self._client_session.close()
            self._client_session = None

    def _ensure_client_session(self) -> aiohttp.ClientSession:
        if self._client_session is None:
            self._client_session = aiohttp.ClientSession()
        return self._client_session


class UrunRealtimeStream(stt.RecognizeStream):
    """One live transcription session, speaking uRun's realtime wire.

    The stream holds audio and flush boundaries in order until the
    session acknowledges its configuration, then streams
    ``input_audio_buffer.append``/``commit`` events and translates the
    server's transcription deltas and completions into LiveKit
    ``SpeechEvent``s.
    """

    def __init__(self, *, stt: STT, conn_options: APIConnectOptions, language: str) -> None:
        super().__init__(stt=stt, conn_options=conn_options, sample_rate=SAMPLE_RATE)

        self._language = language
        # Held-back audio and boundary markers (`None`), in wire order.
        self._pending: deque[bytes | None] = deque()
        self._pending_bytes = 0
        # Per-connection state, reset by every connection attempt.
        self._acked = False
        self._input_ended = False
        # The server has appended audio it has not been asked to finalize.
        self._turn_open = False
        # Commits sent vs. finals received: a difference is a turn whose
        # final has not arrived yet.
        self._commits_sent = 0
        self._finals_received = 0
        self._interim = ""
        self._failure: Exception | None = None
        self._ack_event = asyncio.Event()
        self._final_event = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    # -- the public RecognizeStream surface LiveKit drives ---------------

    async def _run(self) -> None:
        """Run one connection attempt of the recognition session."""
        self._acked = False
        self._input_ended = False
        self._failure = None
        self._ack_event.clear()
        self._final_event.clear()
        self._wakeup.clear()

        ws = await self._connect()
        try:
            sender = asyncio.create_task(self._sender_task(ws))
            receiver = asyncio.create_task(self._receiver_task(ws))
            self._tasks = [sender, receiver]

            await sender
            if self._failure is not None:
                raise self._failure

            # Clean end: wait, bounded, for the final of every committed
            # turn. The receiver wakes this event on failure as well, so
            # a connection that dies first surfaces the real failure.
            while self._finals_received < self._commits_sent:
                try:
                    await asyncio.wait_for(self._final_event.wait(), _TRAILING_FINAL_TIMEOUT)
                except TimeoutError:
                    raise self._ambiguous_delivery(
                        f"a committed turn's final transcript did not arrive within "
                        f"{_TRAILING_FINAL_TIMEOUT}s; the delivery is ambiguous, so no "
                        "transcript is reported"
                    ) from None
                self._final_event.clear()
                if self._failure is not None:
                    raise self._failure
            if self._failure is not None:
                raise self._failure
        finally:
            for task in self._tasks:
                await utils.aio.cancel_and_wait(task)
            self._tasks = []
            await ws.close()

    async def _connect(self) -> aiohttp.ClientWebSocketResponse:
        assert isinstance(self._stt, STT)
        session = self._stt._ensure_client_session()
        try:
            async with asyncio.timeout(self._conn_options.timeout):
                return await session.ws_connect(
                    # `encoded=True`: the derived URL goes on the wire
                    # byte-for-byte — yarl's normalization must not
                    # re-encode the model the session is bound to.
                    URL(_realtime_url(self._stt._base_url, self._stt._model_id), encoded=True),
                    headers={"Authorization": f"Bearer {self._stt._api_key}"},
                )
        except TimeoutError:
            raise APITimeoutError() from None
        except aiohttp.ClientResponseError as e:
            raise APIStatusError(
                f"uRun realtime session refused the upgrade: {e.message}",
                status_code=e.status,
            ) from e
        except aiohttp.ClientError as e:
            raise APIConnectionError(f"failed to connect to {self._stt._base_url}") from e

    # -- sending: audio and boundaries, held in order ---------------------

    async def _sender_task(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Deliver audio and boundaries to the server, in order.

        Everything LiveKit pushes — frames and flush boundaries — goes
        through one ordered path. While the session is unacknowledged,
        items are held; once it is, they are sent, oldest first, ahead
        of anything that arrives later. The empty-buffer guard makes a
        boundary flush a no-op unless audio is actually open, so the
        natural ``flush()`` followed by ``end_input()`` commits a turn
        exactly once.
        """
        try:
            while True:
                data = await self._next_input()
                if data is None:
                    break  # the input channel closed: clean end
                if self._failure is not None:
                    # A retryable failure re-opens the session against the
                    # same pending queue; keep the dequeued item in wire
                    # order so the retry delivers it. Only a real flush
                    # boundary is stored — a receiver wake-up (`_NO_INPUT`)
                    # carries no boundary, and storing one would commit
                    # held audio before the utterance's continuation.
                    if isinstance(data, rtc.AudioFrame):
                        self._hold(data.data.tobytes())
                    elif isinstance(data, self._FlushSentinel):
                        self._hold(None)
                    return
                if self._acked and self._pending:
                    await self._drain_pending(ws)
                if isinstance(data, rtc.AudioFrame):
                    if self._acked:
                        await self._send_append(ws, data.data.tobytes())
                    else:
                        self._hold(data.data.tobytes())
                elif isinstance(data, self._FlushSentinel):
                    await self._close_boundary(ws)

            self._input_ended = True
            if self._pending and not self._acked:
                # Speech was held back and never sent: give a late
                # configuration one bounded window. Held audio was never
                # delivered, so past the window the failure stays
                # retryable — a fresh session can still deliver it.
                try:
                    await asyncio.wait_for(self._ack_event.wait(), _EOF_ACK_DRAIN_TIMEOUT)
                except TimeoutError:
                    raise APIConnectionError(
                        f"the transcription session did not acknowledge its configuration "
                        f"within {_EOF_ACK_DRAIN_TIMEOUT}s of input end; dropping "
                        f"{self._pending_bytes} bytes of held-back speech",
                        retryable=True,
                    ) from None
                if self._failure is not None:
                    return
            await self._drain_pending(ws)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._fail(e)

    async def _next_input(self) -> rtc.AudioFrame | None | object:
        """Await the next input item, or ``None`` once the input ends.

        The wait also races the receiver's wake-up so a connection that
        dies mid-turn fails the stream immediately instead of hanging
        until the next frame arrives.
        """
        recv: asyncio.Task = asyncio.ensure_future(self._input_ch.recv())
        wake: asyncio.Task = asyncio.ensure_future(self._wakeup.wait())
        try:
            done, _ = await asyncio.wait({recv, wake}, return_when=asyncio.FIRST_COMPLETED)
            if recv in done:
                try:
                    return recv.result()
                except ChanClosed:
                    return None
            # Woken by the receiver: hand control back so the sender can
            # observe the failure (or, harmlessly, loop back to waiting).
            self._wakeup.clear()
            return _NO_INPUT
        finally:
            for task in (recv, wake):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    continue
                if task.cancelled():
                    continue
                # Retrieve the outcome so a lost race (the input closing
                # under the wake-up) cannot leak an unretrieved ChanClosed.
                exc = task.exception()
                if exc is not None and not isinstance(exc, ChanClosed):
                    raise exc

    async def _close_boundary(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Handle a flush boundary: commit only if a turn is actually open.

        While the session is unacknowledged the boundary is held behind
        its audio; once acknowledged, an open turn is committed and an
        empty one is dropped — the flush that ``end_input()`` performs
        after the caller's own must not commit twice.
        """
        if not self._acked:
            self._hold(None)
        elif self._turn_open:
            await self._send_commit(ws)

    async def _drain_pending(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while self._pending:
            if not self._acked:
                return
            item = self._pending.popleft()
            if item is None:
                if self._turn_open:
                    await self._send_commit(ws)
            else:
                self._pending_bytes -= len(item)
                await self._send_append(ws, item)

    async def _send_append(self, ws: aiohttp.ClientWebSocketResponse, audio: bytes) -> None:
        # The turn is marked open before the send: a connection that drops
        # while an append is in flight has delivered audio the server may
        # have accepted — that is ambiguous delivery, not a replayable loss.
        self._turn_open = True
        await ws.send_str(
            json.dumps(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(audio).decode("utf-8"),
                }
            )
        )
        self._turn_open = True

    async def _send_commit(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        await ws.send_str(json.dumps({"type": "input_audio_buffer.commit"}))
        self._turn_open = False
        self._commits_sent += 1

    def _hold(self, item: bytes | None) -> None:
        if item is not None and self._pending_bytes + len(item) > _PENDING_MAX_BYTES:
            raise RuntimeError(
                f"the transcription session did not become ready; held-back audio passed "
                f"the {_PENDING_MAX_BYTES}-byte cap and more speech kept arriving. "
                "Check the realtime endpoint and API key."
            )
        self._pending.append(item)
        if item is not None:
            self._pending_bytes += len(item)

    # -- receiving: session configuration and transcripts ------------------

    async def _receiver_task(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                msg_type = data.get("type")
                if msg_type == "session.created":
                    # The update rides before any audio: the sender holds
                    # everything until the session acknowledges it.
                    await ws.send_str(json.dumps(self._session_update()))
                elif msg_type == "session.updated":
                    self._acked = True
                    self._ack_event.set()
                    # Held frames and boundaries drain now, in order,
                    # instead of waiting for the next push to release them.
                    self._wakeup.set()
                elif msg_type == "conversation.item.input_audio_transcription.delta":
                    # The server serializes one turn at a time: a manual
                    # commit that arrives while an earlier one is still
                    # pending is discharged first (the commit case of
                    # urun-ts' realtime connection — the pending item's
                    # `completed` rides the wire before the new commit
                    # freezes), so deltas never interleave and completions
                    # land in commit order. One shared interim accumulator
                    # is the protocol-correct shape, not an assumption.
                    self._interim += data.get("delta", "")
                    self._emit_transcript(stt.SpeechEventType.INTERIM_TRANSCRIPT, self._interim)
                elif msg_type == "conversation.item.input_audio_transcription.completed":
                    transcript = data.get("transcript")
                    if not isinstance(transcript, str):
                        self._fail(
                            APIStatusError(
                                "uRun realtime sent a transcription.completed "
                                "without a string transcript",
                                status_code=-1,
                                body=data,
                                retryable=False,
                            )
                        )
                        return
                    self._interim = ""
                    self._finals_received += 1
                    self._final_event.set()
                    self._emit_transcript(stt.SpeechEventType.FINAL_TRANSCRIPT, transcript)
                elif msg_type == "conversation.item.input_audio_transcription.failed":
                    # The lane failed under a committed item: the item gets
                    # NO `completed`. Its audio was delivered and cannot be
                    # replayed — the committed turn's transcript is lost, so
                    # surface the failure instead of waiting for a final
                    # that never comes.
                    self._fail(
                        APIStatusError(
                            f"uRun realtime transcription failed: "
                            f"{(data.get('error') or {}).get('message', 'unknown')}",
                            status_code=-1,
                            body=data,
                            retryable=False,
                        )
                    )
                    return
                elif msg_type == "error":
                    # The typed refusals (unsupported_field, model_not_found,
                    # insufficient_credits, queue_timeout) are all terminal
                    # for the session; the client's redial owns the retry.
                    self._fail(
                        APIStatusError(
                            f"uRun realtime session error: {data.get('message', 'unknown')}",
                            status_code=-1,
                            body=data,
                            retryable=False,
                        )
                    )
                    return
                # Other server events (input_audio_buffer.committed,
                # conversation.item.created, session.usage) carry no
                # transcript decision; they are not this stream's contract.
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._fail(e)
        else:
            if (
                not self._input_ended
                or not self._acked
                or self._finals_received < self._commits_sent
            ):
                # Classified by `_fail`: a turn in flight is ambiguous, an
                # idle connection loss or a close before the configuration
                # ack (held audio was never sent) is retryable.
                self._fail(ConnectionError("uRun realtime session closed unexpectedly"))
        finally:
            # Whatever happened, wake the sender and the clean-end wait so
            # both can observe the failure instead of hanging on it. The
            # ack event releases a sender parked on the configuration
            # wait, so a failure recorded here is seen at once rather
            # than after the held-audio drain timeout.
            self._wakeup.set()
            self._final_event.set()
            self._ack_event.set()

    def _session_update(self) -> dict:
        """The transcription ``session.update``: no nested model, no server VAD."""
        assert isinstance(self._stt, STT)
        return {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
                        "transcription": {"language": self._language},
                        # uRun offers no server-side turn detection on this
                        # session; LiveKit's VAD owns the boundaries.
                        "turn_detection": None,
                    }
                },
            },
        }

    def _emit_transcript(self, event_type: stt.SpeechEventType, text: str) -> None:
        self._event_ch.send_nowait(
            stt.SpeechEvent(
                type=event_type,
                alternatives=[stt.SpeechData(language=LanguageCode(self._language), text=text)],
            )
        )

    # -- failure classification -------------------------------------------

    def _ambiguous_delivery(self, detail: str) -> APIConnectionError:
        """The failure for speech whose delivery cannot be known.

        Raised instead of replaying audio on a fresh session: audio the
        server may already have heard cannot be sent again without
        risking duplicate transcripts, and a final that may already
        exist must not be fabricated.
        """
        return APIConnectionError(
            f"uRun realtime session failed mid-turn: {detail}. The delivery of the "
            "turn in flight is ambiguous — it is failed loudly rather than replayed "
            "on a new session.",
            retryable=False,
        )

    def _fail(self, exc: Exception) -> None:
        """Record the stream's failure, classifying ambiguous deliveries."""
        if self._failure is not None:
            return
        if isinstance(exc, (APIError, RuntimeError)):
            self._failure = exc
        elif self._turn_open or self._finals_received < self._commits_sent:
            self._failure = self._ambiguous_delivery(str(exc) or "connection lost")
        else:
            self._failure = APIConnectionError(
                f"uRun realtime session closed unexpectedly: {exc}", retryable=True
            )
