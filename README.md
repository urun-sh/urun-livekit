# urun-livekit

uRun's `voice-agent` endpoint for [LiveKit Agents](https://docs.livekit.io/agents/) — speech in, spoken reply back, in a LiveKit room or a local terminal.

## Contents

- [Get started](#get-started)
- [What it provides](#what-it-provides)
- [Installation](#installation)
- [Compatibility and tests](#compatibility-and-tests)

## Get started

Run the [native room example](examples/native-room/README.md): a one-file
uRun voice agent on LiveKit Agents' standard room input and output. You
need Python 3.12 or 3.13 and the [LiveKit CLI](https://docs.livekit.io/home/cli/cli-setup/) (`lk`).

Install the package with its example extra:

```sh
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python 'urun-livekit[examples]'
source .venv/bin/activate
```

Start a LiveKit server in dev mode (no LiveKit Cloud account needed —
`devkey` and `secret` are its built-in credentials):

```sh
docker run --rm -p 7880:7880 -p 7881:7881 -p 7882:7882/udp \
  livekit/livekit-server --dev --bind 0.0.0.0
```

Configure the worker. Your uRun API key (from the
[uRun console](https://console.urun.sh/settings/api-keys)) is the only
personal credential; it stays on the worker, never in the room client:

```sh
export URUN_API_KEY="urun_sk_..."
export LIVEKIT_URL=ws://localhost:7880
export LIVEKIT_API_KEY=devkey
export LIVEKIT_API_SECRET=secret
```

Run the demo:

```sh
python -m urun_livekit.examples.native_room dev
```

When the log shows `registered worker`, the agent is connected and
waiting for rooms. Create a token and join from
[LiveKit Meet](https://meet.livekit.io) (Custom tab, server URL
`ws://localhost:7880`, paste the token):

```sh
lk token create \
  --url ws://localhost:7880 \
  --api-key devkey \
  --api-secret secret \
  --join --room demo --identity you --valid-for 24h
```

Allow microphone access and speak, then pause: the endpoint detects the
turn server-side and the agent's reply plays in the room. No push-to-talk,
no commit step. Live sessions send participant audio to the configured
endpoint and may incur charges.

To run the same agent against your local microphone and speakers without
any LiveKit server, use console mode:

```sh
python -m urun_livekit.examples.native_room console
```

## What it provides

Use `RealtimeModel` to send and receive speech through uRun's
`voice-agent` endpoint, or `STT` for transcription in a pipeline with
separate model providers. The package uses LiveKit Agents 1.8.13.

Inside your worker's room entrypoint:

```python
from livekit.agents import APIConnectOptions, Agent, AgentSession
from urun_livekit import RealtimeModel

async def entry(ctx):
    model = RealtimeModel(conn_options=APIConnectOptions(max_retry=0))
    session = AgentSession(llm=model)
    await session.start(room=ctx.room, agent=Agent(instructions=""))
```

The participant chooses their microphone in the room client. The model
receives continuous audio; the server detects turns and sends spoken
replies. The example disables automatic redial. You do not need separate
STT, LLM and TTS credentials for this path.

`RealtimeModel` returns assistant transcripts, but not user transcripts.
It does not support barge-in or function calling, and it does not send
`Agent.instructions` or local chat history to the server — the endpoint
binds its behavior at connect time.

## Installation

The example ships inside the `urun-livekit` wheel, so you can run it from
an installed package without a checkout; the `examples` extra adds
`sounddevice`, which only console mode needs. To work from a checkout of
this repository instead:

```sh
uv pip install -e '.[examples]'
```

## Compatibility and tests

The package pins `livekit-agents==1.8.13` and needs Python 3.12 or 3.13.
To run the offline suite:

```sh
uv pip install -e '.[dev]'
python -m pytest tests
```

For vulnerability reporting, see [SECURITY.md](SECURITY.md).
