# Native room example

`agent.py` is a uRun voice agent in one file. It uses LiveKit Agents'
standard room input and output: the agent subscribes to the linked
participant's microphone, the session streams that audio to the uRun
`voice-agent` endpoint, and the spoken reply is published back to the
room. The uRun endpoint detects turns server-side, so there is no
separate STT, LLM, TTS or VAD to configure, and no custom media bridge
in the example.

LiveKit Agents used here: 1.8.13 (`AgentServer`, `AgentSession`,
`RoomIO` through `session.start(room=…)`). You need Python 3.12 or
3.13.

## 1. Install the package

The example ships inside the `urun-livekit` wheel, so you can run it from an
installed package without a checkout. Install the package with its example
extra:

```sh
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python 'urun-livekit[examples]'
source .venv/bin/activate
```

To work from a checkout of this repository instead, install it editable:

```sh
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e '.[examples]'
source .venv/bin/activate
```

Both installs give you `urun_livekit` and the pinned
`livekit-agents==1.8.13`; the `examples` extra adds `sounddevice`, which only
the console mode in step 4 needs. Room mode runs with the base install alone.
The activation applies to the steps below.

## 2. Get the pieces you need

- **A uRun API key** — export it as `URUN_API_KEY` on the worker. Live
  sessions send participant audio to the configured endpoint and may
  incur charges.
- **A LiveKit server** — for local development, run one in dev mode.
  Install it with `brew install livekit` (macOS) or
  `curl -sSL https://get.livekit.io | bash` (Linux), or run it with
  Docker:

  ```sh
  docker run --rm -p 7880:7880 -p 7881:7881 -p 7882:7882/udp \
    livekit/livekit-server --dev --bind 0.0.0.0
  ```

  Dev mode starts the server on `ws://localhost:7880` with the API key
  `devkey` and secret `secret`.
- **Optional: the LiveKit CLI** (`lk`) — the example prints its own room
  tokens, so you need `lk` only for `lk agent dev` reload and for
  explicit dispatch in step 4. Install it with
  `brew install livekit-cli` (macOS) or
  `curl -sSL https://get.livekit.io/cli | bash` (Linux).

## 3. Run the worker

You don't need a LiveKit Cloud account. For a local server started with
`--dev`, use `devkey` and `secret` exactly as written below. Your uRun API
key is the only personal credential: export it as `URUN_API_KEY` in the
worker's shell. Never paste it into the room client.

From the environment where you installed the wheel, run:

```sh
export LIVEKIT_URL=ws://localhost:7880
export LIVEKIT_API_KEY=devkey
export LIVEKIT_API_SECRET=secret
python -m urun_livekit.examples.native_room dev
```

From a source checkout, use the same environment variables and run this
from the repository root instead:

```sh
python examples/native-room/agent.py dev
```

With the LiveKit CLI, `lk agent dev --deployment production
examples/native-room/agent.py` from the repository root runs the same
worker and adds automatic reload on file changes. Without
`--deployment`, `lk agent dev` registers the worker under a random
`dev-` deployment, which the dispatch commands below do not target.

`dev` mode runs the worker with colored, detailed logging. In 1.8.13
the Python CLI prints two deprecation notes for this command — they are
expected; the matching LiveKit CLI commands are `lk agent dev` and
`lk agent console`. When the log shows the worker registered, it is
connected to the server and waiting for rooms:

```text
... "registered worker" ...
```

## 4. Join the room and speak

The example sets no `agent_name`, so LiveKit dispatches the agent to
every new room automatically: the first participant to join a room
gets the agent. Pick any client that publishes a microphone.

**Browser with microphone selection** — create a token, then join the
room from [LiveKit Meet](https://meet.livekit.io). In a second shell with
the same environment variables as the worker, run:

```sh
python -m urun_livekit.examples.native_room token --room demo --identity you
```

From a checkout, run `python examples/native-room/agent.py token --room demo
--identity you` instead. The command prints only the token on standard
output (pipe it to `pbcopy` or another clipboard tool if you like) and how
to join on standard error. It signs with `LIVEKIT_API_KEY` and
`LIVEKIT_API_SECRET`, or with the dev server's `devkey` and `secret` when
they are unset. `--name` sets the display name and `--valid-for` the
lifetime (`24h`, `90m` or `3600s` style; default `24h`).

On the machine running the local server, open [LiveKit Meet](https://meet.livekit.io),
choose the **Custom** tab, enter `ws://localhost:7880` as the server URL,
and paste the token as the participant token.
Allow microphone access. Your
browser picks the input device — choose your microphone in the
browser's or the page's device controls. The agent joins the room,
listens continuously, and replies by voice: speak, then pause, and the
server commits the turn and sends the reply.

**Terminal, without a browser** — `console` mode runs the agent
against your local microphone and speakers directly, with no LiveKit
server and no token. With the `examples` extra installed, run:

```sh
python -m urun_livekit.examples.native_room console
```

From a checkout, run `python examples/native-room/agent.py console` instead.

Pass `--list-devices` to list input and output devices, and
`--input-device <id>` to pick a microphone other than the system
default. `lk agent console` is the newer way to run the same mode.
This example needs audio input: the uRun voice wire carries no text
input, so typed text is never sent to the endpoint.

**Dispatching explicitly** — automatic dispatch suits a 1:1 example;
named agents are dispatched only when something asks for them. Change
the decorator to `@server.rtc_session(agent_name="urun-voice")`,
restart the worker, join the room as above, then dispatch the agent to
it. This step needs the LiveKit CLI (`lk`, see step 2):

```sh
lk dispatch create \
  --url ws://localhost:7880 \
  --api-key devkey \
  --api-secret secret \
  --room demo --agent-name urun-voice
```

## 5. What to expect

- The agent joins the room shortly after the first participant.
- It subscribes to the participant's microphone and streams it to the
  uRun endpoint continuously, silence included — the server runs its
  own turn detection, so there is no push-to-talk or commit step.
- The reply audio is published to the room; participants hear it
  through their client's audio output.
- Both sides of the conversation surface in the session's chat history:
  the server's transcript of each user turn and the agent's reply.
- Speaking over the agent stops its reply within about 0.2 s.

## Limitations

The agent's instructions and function tools are sent to the session, and
the endpoint calls the tools. The limits are those of the repository
[README](../../README.md):

- Only the `voice-agent` model is available: one endpoint does turn
  detection, speech recognition, the reply and the voice. You can't pick
  separate speech-to-text, LLM or text-to-speech models.
- The endpoint ends the user's turn after 500 ms of silence.
- When the user cuts a reply short, the reply's message in the chat history
  still holds the whole reply the model wrote, including the words that were
  never played.
- A new session can wait for capacity before it starts. While it waits, the
  server sends only `session.queued` events. With four sessions opened at
  once, the third waited 3 s and the fourth 14 s.

## Troubleshooting

- **The worker does not register** — check `LIVEKIT_URL`,
  `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` against the server's
  key pair (dev mode: `devkey` / `secret`).
- **The agent never joins the room** — confirm the worker log shows
  `registered worker` before the first participant joins, and that
  the token's room matches the room the client joins.
- **`401` from the endpoint** — `URUN_API_KEY` is missing or wrong.
  The example does not redial a failed connection
  (`APIConnectOptions(max_retry=0)`), so restart the worker after
  fixing credentials.
- **No reply audio** — the server commits a turn only after speech
  followed by a pause; steady background noise reads as continuous
  speech, and silence never triggers a reply.
