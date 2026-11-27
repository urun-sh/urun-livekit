# urun-livekit

Use `RealtimeModel` to send and receive speech through uRun's `voice-agent` endpoint, or `STT` for transcription in a pipeline with separate model providers. The package uses LiveKit Agents 1.8.13. To install from source, run `uv pip install -e .` from the repository root in your worker environment.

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

For a runnable end-to-end example — worker, local LiveKit server, room and microphone — see [examples/native-room](examples/native-room). The example is included in the installed package: after `pip install "urun-livekit[examples]"`, run the worker with `python -m urun_livekit.examples.native_room dev` (or `console` for local audio).
