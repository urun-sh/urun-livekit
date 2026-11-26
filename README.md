# urun-livekit

Use the combined uRun `voice-agent` endpoint in a LiveKit Agents worker, or import `STT` for a pipeline with separate model providers. This is an initial adapter for LiveKit Agents 1.8.13, not a PyPI release. From a checkout, install it with `uv pip install -e .` in your worker environment.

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

**Spike limitations:** the adapter does not implement barge-in, function calling, user transcription, or synchronization of agent instructions and chat history to the server. Only assistant transcripts are surfaced. Do not rely on `Agent.instructions` to configure model behavior. The offline tests exercise a real `AgentSession` against a simulated endpoint; production qualification of this native adapter is still pending.

To run the offline suite: `uv pip install -e '.[dev]'` then `python -m pytest tests`.

For a runnable end-to-end example — worker, local LiveKit server, room and microphone — see [examples/native-room](examples/native-room).
