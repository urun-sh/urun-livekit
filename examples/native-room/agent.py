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
"""

import os

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    APIConnectOptions,
    JobContext,
    cli,
)

from urun_livekit import DEFAULT_BASE_URL, RealtimeModel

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
    session = AgentSession(llm=model)
    # Instructions stay local: the uRun voice endpoint binds its behavior
    # at connect time and receives no instruction sync from the session.
    await session.start(room=ctx.room, agent=Agent(instructions=""))


if __name__ == "__main__":
    cli.run_app(server)
