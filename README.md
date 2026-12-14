# urun-livekit

uRun's `voice-agent` endpoint for [LiveKit Agents](https://docs.livekit.io/agents/) — speech in, spoken reply back, in a LiveKit room or a local terminal.

## Contents

- [Get started](#get-started)
- [What it provides](#what-it-provides)
- [Installation](#installation)
- [Compatibility and tests](#compatibility-and-tests)

## Get started

Run the [native room example](https://github.com/urun-sh/urun-livekit/blob/main/examples/native-room/README.md):
a one-file uRun voice agent on LiveKit Agents' standard room input and
output. You need Python 3.12 or 3.13; the example mints its own room
tokens, so you do not need the LiveKit CLI.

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
waiting for rooms. In a second shell with the same environment, create a
token:

```sh
python -m urun_livekit.examples.native_room token --room demo --identity you
```

The command prints only the token on standard output, so you can pipe it
to your clipboard (for example `| pbcopy`). It signs with
`LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`, or with the dev server's
`devkey` and `secret` when they are unset; `--valid-for` sets the lifetime
(default `24h`). Open [LiveKit Meet](https://meet.livekit.io), choose the
Custom tab, enter `ws://localhost:7880` as the server URL and paste the
token.

Allow microphone access and speak, then pause: the endpoint detects the
turn server-side and the agent's reply plays in the room. No push-to-talk,
no commit step. Live sessions send participant audio to the configured
endpoint and may incur charges.

To run the same agent against your local microphone and speakers, use
console mode. It needs no LiveKit server and no token, only
`URUN_API_KEY`:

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

`RealtimeModel` sends the agent's instructions and function tools to the
server in a `session.update`, and runs the server's function calls through
LiveKit's tool runner: each output goes back to the server, which speaks
the result in its own next reply. The `session.update` also asks for
spoken output only (`output_modalities: ["audio"]`). An agent with no
instructions and no tools sends no `session.update` and keeps the
endpoint's default behavior. `tool_choice` is sent only as `auto` or
`none`.

The server may queue a new session before it listens, and caller audio
sent before then is not heard. `RealtimeSession.wait_until_ready()`
returns once the server has started the session and applied its
configuration; an agent reaches it as `agent.realtime_llm_session`.

`RealtimeModel` returns assistant transcripts, each reply's text once, and
the server's transcript of each caller turn as a final user transcript.
It does not support barge-in: it sends no `response.cancel` and no
`conversation.item.truncate`. It does not send local chat history to the
server, because the server keeps its own conversation.

`room_token(room, identity)` returns a LiveKit join token for local
testing; the example's `token` command uses it:

```python
from datetime import timedelta
from urun_livekit import room_token

token = room_token("demo", "you", ttl=timedelta(hours=1))
```

It signs with the `api_key` and `api_secret` arguments, then
`LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`, then the dev server's built-in
`devkey` and `secret`. The token grants joining that one room.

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
