#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""Talk with a Realita performer in a LiveKit room.

One participant speaks; the agent transcribes them with uRun's speech-to-text,
a language model on uRun writes the reply and Realita speaks it. Speaking over
the reply interrupts it.

Environment: URUN_API_KEY, LIVEKIT_URL, LIVEKIT_TOKEN (a short-lived token for
one room that may publish; this program never needs the LiveKit API secret).

Needs ``pip install 'urun-livekit[realita,examples]'``.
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
from livekit.agents import NOT_GIVEN, Agent, AgentSession, inference, room_io
from livekit.plugins import openai

from urun_livekit import DEFAULT_BASE_URL, STT
from urun_livekit import DEFAULT_MODEL as DEFAULT_STT
from urun_livekit.realita import DEFAULT_MODEL, RealitaError, RealitaPerformer, RealitaVoice

DEFAULT_LLM = "qwen3.8-27b:nvfp4"
INSTRUCTIONS = (
    "You are on a video call. Your words are spoken aloud as you write them, so "
    "answer in one or two short sentences of plain spoken English."
)


class Host(Agent):
    def __init__(self, voice: RealitaVoice, instructions: str) -> None:
        super().__init__(instructions=instructions)
        self._voice = voice

    def tts_node(self, text, model_settings):
        return self._voice.tts_node(text)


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
        node=args.node,
    )
    voice = RealitaVoice(performer)
    # Qwen's reasoning would be seconds of silence before the reply starts.
    llm = openai.LLM(
        model=args.llm,
        api_key=key,
        base_url=args.base_url,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    session = AgentSession(
        stt=STT(api_key=key, base_url=args.base_url, model=args.stt),
        llm=llm,
        vad=inference.VAD(model="silero"),
        turn_handling={"turn_detection": "vad"},
    )
    session.output.audio = voice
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

    room = rtc.Room()
    await room.connect(url, token)
    try:
        await performer.start(room)
        # Only the caller is heard: the linked participant, never the performer's
        # own published track.
        # Text is published as it is written: pacing it by the audio output would
        # follow the silent frames, and overrule what RealitaVoice says was heard.
        await session.start(
            Host(voice, args.instructions),
            room=room,
            room_options=room_io.RoomOptions(
                participant_identity=args.caller or NOT_GIVEN,
                audio_output=False,
                text_output=room_io.TextOutputOptions(sync_transcription=False),
            ),
        )
        session.generate_reply(instructions="Greet the caller in one short sentence.")
        # Until the caller leaves or the performance ends.
        performing = asyncio.ensure_future(performer.wait_closed())
        try:
            await asyncio.wait([closed, performing], return_when=asyncio.FIRST_COMPLETED)
            if performing.done():
                performing.result()
            elif error := closed.result():
                raise RealitaError(f"the agent session failed: {error.error}")
        finally:
            performing.cancel()
    finally:
        await session.aclose()
        await performer.aclose()
        if args.trace:
            report = {**performer.report(), "conversation": events}
            args.trace.write_text(json.dumps(report, indent=2) + "\n")
        await room.disconnect()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--reference-image", required=True, help="file, https URL or data URL")
    p.add_argument("--prompt", required=True, help="who performs, and how")
    p.add_argument("--instructions", default=INSTRUCTIONS, help="for the language model")
    p.add_argument("--llm", default=DEFAULT_LLM, help="chat model that writes the replies")
    p.add_argument("--stt", default=DEFAULT_STT, help="speech-to-text model")
    p.add_argument("--caller", help="identity of the participant to listen to (default: first)")
    p.add_argument("--params", default="{}", help="extra session params as a JSON object")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="HTTP API root ending in /v1")
    p.add_argument("--model", default=DEFAULT_MODEL, help="the Realita model")
    p.add_argument("--queue-timeout", type=float, default=60.0)
    p.add_argument("--playout-delay", type=float, default=0.5)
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
