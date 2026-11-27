# urun-livekit

Use `RealtimeModel` to send and receive speech through uRun's `voice-agent` endpoint, or `STT` for transcription in a pipeline with separate model providers. The package uses LiveKit Agents 1.8.13.

To try the [native room example](examples/native-room/README.md) from an installed wheel, run `python -m urun_livekit.examples.native_room dev` after configuring the local server and worker as shown in the guide. You don't need a LiveKit Cloud account: `devkey` and `secret` are the local dev server's built-in credentials. Your `URUN_API_KEY` stays on the worker; the browser uses a room token instead.

Inside your worker's room entrypoint:

```python
from livekit.agents import APIConnectOptions, Agent, AgentSession
from urun_livekit import RealtimeModel

async def entry(ctx):
    model = RealtimeModel(conn_options=APIConnectOptions(max_retry=0))
    session = AgentSession(llm=model)
    await session.start(room=ctx.room, agent=Agent(instructions=""))
```

Set `URUN_API_KEY` on the worker. The participant chooses their microphone in the room client. The model receives continuous audio; the server detects turns and sends spoken replies. The example disables automatic redial. You do not need separate STT, LLM and TTS credentials for this path.

`RealtimeModel` returns assistant transcripts, but not user transcripts. It does not support barge-in or function calling, and it does not send `Agent.instructions` or local chat history to the server.

To run the offline suite: `uv pip install -e '.[dev]'` then `python -m pytest tests`.

To install from source instead, run `uv pip install -e .` from the repository root in your worker environment.
