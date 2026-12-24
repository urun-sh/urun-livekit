#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Talk with a Realita performer in a LiveKit room.

One participant speaks; uRun's voice agent hears them, ends their turn and
writes the reply as text, and Realita speaks it. With ``--lip-sync`` the voice
agent speaks the reply itself and Realita moves the lips to it. Speaking over
the reply interrupts it, as soon as this process hears the speech start.

Environment: URUN_API_KEY, LIVEKIT_URL, LIVEKIT_TOKEN (a short-lived token for
one room that may publish; this program never needs the LiveKit API secret).

Needs ``pip install 'urun-livekit[realita]'``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path

from livekit import rtc
from livekit.agents import NOT_GIVEN, Agent, AgentSession, inference, room_io, utils
from livekit.agents.job import DEFAULT_PARTICIPANT_KINDS

from urun_livekit import DEFAULT_BASE_URL, RealtimeModel
from urun_livekit.realita import DEFAULT_MODEL, RealitaError, RealitaPerformer, RealitaVoice

GREETING = "Hello, I am listening."
INSTRUCTIONS = (
    "You are on a video call. Your words are spoken aloud, so answer in one or "
    "two short sentences of plain spoken English."
)


class Host(Agent):
    def __init__(self, voice: RealitaVoice, instructions: str) -> None:
        super().__init__(instructions=instructions)
        self._voice = voice

    def tts_node(self, text, model_settings):
        return self._voice.tts_node(text)


def interrupt_on_speech(session: AgentSession) -> None:
    """Stop the reply when the session's VAD hears the caller start to speak.

    With a realtime model that detects turns, LiveKit interrupts on the model's
    ``speech_started`` alone, which the voice agent can send seconds into the
    caller's speech. The VAD hears only the caller's track; their client has to
    keep Realita's voice out of it. As with LiveKit's own interruptions,
    nothing is cut while echo cancellation settles on the first reply; a caller
    still speaking once it has settled cuts it then.
    """
    settled = 0.0

    def still_speaking() -> None:
        if session.user_state == "speaking":
            session.interrupt()

    def agent_state(ev) -> None:
        nonlocal settled
        if ev.new_state == "speaking" and not settled:
            warmup = session.options.aec_warmup_duration or 0.0
            settled = time.monotonic() + warmup
            if warmup:
                # For a caller who began during the warm-up and is still at it.
                asyncio.get_running_loop().call_later(warmup, still_speaking)

    def user_state(ev) -> None:
        if ev.new_state == "speaking" and time.monotonic() >= settled:
            session.interrupt()

    session.on("agent_state_changed", agent_state)
    session.on("user_state_changed", user_state)


async def run(args: argparse.Namespace) -> None:
    url, token = os.environ.get("LIVEKIT_URL"), os.environ.get("LIVEKIT_TOKEN")
    key = os.environ.get("URUN_API_KEY")
    if not (url and token and key):
        raise RealitaError("set URUN_API_KEY, LIVEKIT_URL and LIVEKIT_TOKEN")
    performer = RealitaPerformer(
        reference_image=args.reference_image,
        prompt=args.prompt,
        params=json.loads(args.params),
        model=args.model,
        base_url=args.base_url,
        queue_timeout=args.queue_timeout,
        playout_delay=args.playout_delay,
        lip_sync=args.lip_sync,
        node=args.node,
    )
    voice = RealitaVoice(performer)
    # The voice agent replies in text only: Realita is the only voice. With
    # --lip-sync the voice agent speaks. The VAD here only interrupts; the voice
    # agent still ends the caller's turns.
    model = RealtimeModel(
        api_key=key,
        base_url=args.base_url,
        modalities=["audio", "text"] if args.lip_sync else ["text"],
    )
    session = AgentSession(
        llm=model,
        tts=voice.tts,
        vad=inference.VAD(model="silero", min_speech_duration=0.2),
    )
    session.output.audio = voice
    interrupt_on_speech(session)
    events: list[dict[str, object]] = []

    def record(event: str, **fields: object) -> None:
        events.append({"at": round(time.time(), 3), "event": event, **fields})

    session.on("user_state_changed", lambda ev: record("user_state", state=ev.new_state))
    session.on("agent_state_changed", lambda ev: record("agent_state", state=ev.new_state))

    def heard(ev) -> None:
        if ev.item.type == "message":
            record(
                "message",
                role=ev.item.role,
                text=ev.item.text_content,
                interrupted=ev.item.interrupted,
            )

    session.on("conversation_item_added", heard)
    closed: asyncio.Future = asyncio.get_running_loop().create_future()
    session.on("close", lambda ev: closed.done() or closed.set_result(ev.error))
    caller: str | None = None

    def left(participant: rtc.RemoteParticipant) -> None:
        # The session closes only when a caller hangs up; one whose connection
        # is lost must not keep the Realita seat either. A second join under
        # the same identity replaces the first, and is not leaving.
        replaced = participant.disconnect_reason == rtc.DisconnectReason.DUPLICATE_IDENTITY
        if participant.identity == caller and not replaced and not closed.done():
            closed.set_result(None)

    room = rtc.Room()
    room.on("participant_disconnected", left)
    await room.connect(url, token)
    try:
        await performer.start(room)
        host = Host(voice, args.instructions)
        # Only the caller is heard: the linked participant, never the performer's
        # own published track.
        # Text is published as it is written: pacing it by the audio output would
        # follow the silent frames, and overrule what RealitaVoice says was heard.
        # With --lip-sync the frames are the reply's sound, so it is paced.
        await session.start(
            host,
            room=room,
            room_options=room_io.RoomOptions(
                participant_identity=args.caller or NOT_GIVEN,
                audio_output=False,
                text_output=room_io.TextOutputOptions(sync_transcription=args.lip_sync),
            ),
        )
        # Until the caller leaves or the performance ends.
        performing = asyncio.ensure_future(performer.wait_closed())

        async def listening() -> None:
            nonlocal caller
            participant = await utils.wait_for_participant(
                room, identity=args.caller, kind=DEFAULT_PARTICIPANT_KINDS
            )
            # The one the session listens to: with several joining at once, the
            # first to be ready need not be it.
            caller = (session.room_io.linked_participant or participant).identity
            await host.realtime_llm_session.wait_until_ready()

        ready = asyncio.ensure_future(listening())
        try:
            done, _ = await asyncio.wait(
                [ready, closed, performing], return_when=asyncio.FIRST_COMPLETED
            )
            if done == {ready}:
                # The caller is in the room and the voice agent can hear them.
                ready.result()
                record("ready")
                # Without a TTS the voice agent has no way to say a fixed line.
                if not args.lip_sync:
                    session.say(GREETING)
                await asyncio.wait([closed, performing], return_when=asyncio.FIRST_COMPLETED)
            if performing.done():
                performing.result()
            elif closed.done() and (error := closed.result()):
                raise RealitaError(f"the agent session failed: {error.error}")
        finally:
            ready.cancel()
            performing.cancel()
    finally:
        await session.aclose()
        await model.aclose()
        await performer.aclose()
        if args.trace:
            report = {**performer.report(), "conversation": events}
            args.trace.write_text(json.dumps(report, indent=2) + "\n")
        await room.disconnect()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--reference-image", required=True, help="file, https URL or data URL")
    p.add_argument("--prompt", required=True, help="who performs, and how")
    p.add_argument("--instructions", default=INSTRUCTIONS, help="for the voice agent")
    p.add_argument("--caller", help="identity of the participant to listen to (default: first)")
    p.add_argument("--params", default="{}", help="extra session params as a JSON object")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="HTTP API root ending in /v1")
    p.add_argument("--model", default=DEFAULT_MODEL, help="the Realita model")
    p.add_argument("--queue-timeout", type=float, default=60.0)
    p.add_argument("--playout-delay", type=float, default=0.5)
    p.add_argument(
        "--lip-sync",
        action="store_true",
        help="the voice agent speaks and Realita moves the lips to it",
    )
    p.add_argument("--node", default="node", help="Node.js 22+ executable for the media tap")
    p.add_argument("--trace", type=Path, help="write timings and the conversation to this file")
    return p


async def _main(args: argparse.Namespace) -> int:
    task = asyncio.create_task(run(args))
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        return 130
    except (RealitaError, rtc.ConnectError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    args = parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
