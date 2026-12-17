#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""A minimal uRun voice agent for LiveKit.

One file, standard room input and output: LiveKit Agents' RoomIO
subscribes the session to the linked participant's microphone track,
the session streams that audio to the uRun voice endpoint, and the
spoken reply is published back to the room. There is no custom media
bridge and no separate STT, LLM or TTS components — the uRun endpoint
detects turns server-side and streams spoken replies back over one
WebSocket.

Besides LiveKit's ``dev``, ``console`` and ``start`` commands, the example
has a ``token`` command that prints a room join token for local testing.
"""

import argparse
import os
import re
import sys
from datetime import timedelta
from urllib.parse import urlencode

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    APIConnectOptions,
    JobContext,
    cli,
)

from urun_livekit import DEFAULT_BASE_URL, RealtimeModel, room_token

server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    """Run one agent session per room.

    With no ``agent_name`` on the decorator, LiveKit dispatches the agent
    to every new room automatically — the first participant to join gets
    the agent.
    """
    await ctx.connect()

    model = RealtimeModel(
        # this example does not redial a failed connection
        conn_options=APIConnectOptions(max_retry=0),
        # point at a different endpoint with URUN_BASE_URL; the WebSocket
        # URL is derived from this /v1 root and the model is bound to it
        base_url=os.environ.get("URUN_BASE_URL") or DEFAULT_BASE_URL,
    )
    # the endpoint tells the agent's own echo from the caller's speech;
    # LiveKit's AEC warm-up would send it silence for the first 3 s of the
    # agent's first reply
    session = AgentSession(llm=model, aec_warmup_duration=None)
    # Instructions stay local: the uRun voice endpoint binds its behavior
    # at connect time and receives no instruction sync from the session.
    await session.start(room=ctx.room, agent=Agent(instructions=""))


def _duration(value: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([hms])", value)
    if not match or int(match[1]) == 0:
        raise argparse.ArgumentTypeError(
            f"expected a positive duration such as 24h, 90m or 3600s, got {value!r}"
        )
    unit = {"h": "hours", "m": "minutes", "s": "seconds"}[match[2]]
    return timedelta(**{unit: int(match[1])})


def print_token(argv: list[str]) -> None:
    """Print a join token on stdout and how to use it on stderr.

    The token is signed with ``LIVEKIT_API_KEY`` and ``LIVEKIT_API_SECRET``,
    or with the dev server's ``devkey`` and ``secret`` when they are unset.
    """
    runner = f"python -m {__package__}" if __package__ else os.path.basename(sys.argv[0])
    parser = argparse.ArgumentParser(
        prog=f"{runner} token",
        description="Print a LiveKit token that joins one room, for local testing.",
    )
    parser.add_argument("--room", default="demo", help="room to join (default: demo)")
    parser.add_argument("--identity", default="you", help="participant identity (default: you)")
    parser.add_argument("--name", default="you", help="participant display name (default: you)")
    parser.add_argument(
        "--valid-for",
        type=_duration,
        default="24h",
        metavar="DURATION",
        help="token lifetime such as 24h, 90m or 3600s (default: 24h)",
    )
    args = parser.parse_args(argv)

    token = room_token(args.room, args.identity, ttl=args.valid_for, name=args.name)
    url = os.environ.get("LIVEKIT_URL") or "ws://localhost:7880"
    print(token)
    print(
        f"To join room {args.room!r} as {args.identity!r}, open this LiveKit Meet link:\n"
        f"  {meet_link(url, token)}\n"
        f"or open https://meet.livekit.io, choose the Custom tab, enter {url} as the"
        " server URL and paste the token above.",
        file=sys.stderr,
    )


def meet_link(url: str, token: str) -> str:
    """A LiveKit Meet link that joins ``url`` with ``token`` in one click."""
    return "https://meet.livekit.io/custom?" + urlencode({"liveKitUrl": url, "token": token})


def main() -> None:
    """Run LiveKit's agent CLI, or print a join token for ``token``."""
    if sys.argv[1:2] == ["token"]:
        print_token(sys.argv[2:])
    else:
        cli.run_app(server)


if __name__ == "__main__":
    main()
