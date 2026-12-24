# urun-livekit

`urun_livekit.RealtimeModel` runs a [LiveKit Agents](https://docs.livekit.io/agents/) voice agent on [uRun](https://urun.sh)'s `voice-agent` session: one WebSocket takes the user's speech and returns the agent's spoken reply, in place of separate STT, LLM and TTS plugins.

## Quickstart

Python 3.12 or 3.13. The `examples` extra adds `sounddevice`, which the demo
uses for your microphone and speakers:

```sh
pip install 'urun-livekit[examples]'
export URUN_API_KEY="urun_sk_..."   # create a key in https://console.urun.sh/settings/api-keys
python -m urun_livekit.examples.native_room console
```

Wear headphones. Console mode uses your microphone and speakers directly, with no LiveKit server and no token. Speak, then pause: the agent answers when the endpoint detects the end of your turn.

On Linux, `sudo apt install libportaudio2` first (Ubuntu or Debian). `--list-devices` lists audio devices and `--input-device <id>` picks a microphone.

## Take a restaurant order

With the same `examples` extra and `URUN_API_KEY`, put on headphones and run:

```sh
python -m urun_livekit.examples.restaurant console
```

For a room, run `python -m urun_livekit.examples.restaurant dev` **instead of**
the native-room worker in step 2 of the room steps below. Use the same server and token commands.

Speak first. Wait for each reply before making the next change:

1. “Sam here. For pickup at 7:30 PM, two veggie burgers, one large fries and two lemonades.”
2. “Swap one burger for a chicken sandwich. No onions on the veggie burger.”
3. “Make that one lemonade and move pickup to 8 PM. Read back my order.”

The menu is $8 per veggie burger, $10 per chicken sandwich, $4 per large fries
and $3 per lemonade. The totals are **$26, $28 and $25**, with no tax or fees.
`update_cart` sets quantities and calculates the total in Python. `get_cart`
reads the current order. Listen for missed changes and repeat them if needed.
Each session starts empty. This demo sends audio to uRun but never submits an
order or collects payment. Press Ctrl+C to exit.

## In a LiveKit room

The package ships a one-file agent, `urun_livekit.examples.native_room`. You
can also talk to it in a LiveKit room from your browser.

You need [Docker](https://docs.docker.com/get-docker/) to run a local
[LiveKit server](https://docs.livekit.io/home/self-hosting/local/); the rest
comes with `pip install 'urun-livekit[examples]'`.

1. Start the LiveKit server in dev mode. Its built-in API key and secret are
   `devkey` and `secret`; no LiveKit Cloud account is needed:

   ```sh
   docker run --rm -p 7880:7880 -p 7881:7881 -p 7882:7882/udp \
     livekit/livekit-server --dev --bind 0.0.0.0
   ```

2. In a second shell, start the agent. Wait for `registered worker` in its log:

   ```sh
   export URUN_API_KEY="urun_sk_..."
   export LIVEKIT_URL=ws://localhost:7880
   export LIVEKIT_API_KEY=devkey
   export LIVEKIT_API_SECRET=secret
   python -m urun_livekit.examples.native_room dev
   ```

3. In a third shell, create a join token for room `demo`. It is signed with
   the dev server's key and secret unless `LIVEKIT_API_KEY` and
   `LIVEKIT_API_SECRET` say otherwise:

   ```sh
   python -m urun_livekit.examples.native_room token --room demo --identity you
   ```

   It prints the token, and a [LiveKit Meet](https://meet.livekit.io) link
   that joins the room with it.

4. Open the link in a browser on the same machine and allow the
   microphone. (Without the link: open https://meet.livekit.io, choose the
   **Custom** tab, enter `ws://localhost:7880` as the server URL and paste the
   token.) The agent joins the room within a few seconds.

5. Say something, then pause. The agent answers by voice in the room when the
   endpoint detects the end of your turn. It does not speak first.

## Example

Pass `RealtimeModel` as the session's `llm`. It connects to
`wss://inference.urun.sh/v1/realtime?model=voice-agent`; the endpoint detects
turns itself, so the session needs no VAD, STT or TTS:

```python
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli, function_tool

from urun_livekit import RealtimeModel


@function_tool
async def get_weather(city: str) -> str:
    """Get the current weather for a city.

    Args:
        city: The city, e.g. "Paris".
    """
    return f"Sunny and 21 degrees in {city}."


class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions="You are a friendly voice assistant. Keep replies short.",
            tools=[get_weather],
        )


server = AgentServer()


@server.rtc_session()
async def entrypoint(ctx: JobContext) -> None:
    await ctx.connect()
    # The endpoint tells the agent's own echo from the caller's speech.
    # LiveKit's AEC warm-up would send it silence for the first 3 s of the
    # agent's first reply, so a caller who speaks over that reply would not
    # be heard until the warm-up ends.
    session = AgentSession(llm=RealtimeModel(), aec_warmup_duration=None)
    await session.start(room=ctx.room, agent=Assistant())


if __name__ == "__main__":
    cli.run_app(server)
```

The agent's instructions and function tools are sent to the session; the
endpoint calls the tools, and LiveKit runs them and returns their results.
Speaking over the agent stops its reply about 0.33 s after the caller starts
(median; 0.36 s at the 95th percentile), timed from the caller's first audio
frame to the last reply sample LiveKit plays.

## Limits

- Only the `voice-agent` model is available: one endpoint does turn
  detection, speech recognition, the reply and the voice. You can't pick
  separate speech-to-text, LLM or text-to-speech models.
- The endpoint ends the user's turn after 500 ms of silence.
- When the user cuts a reply short, what gets recorded can differ from what
  was spoken. The model's transcript of the reply may hold words that were
  never played, while the chat history can end earlier, at the last text
  streamed before the cut. Neither is guaranteed to match the audio.
- A new session can wait for capacity before it starts. While it waits, the
  server sends `session.queued` events. The `urun_livekit` logger reports
  these at `INFO`, including position and elapsed wait when supplied.
  `wait_until_ready()` continues to wait for the session to accept audio.

## Realita video performer (preview)

`urun_livekit.realita` puts a Realita video performance into a LiveKit room as
one participant with a camera and a microphone track. It speaks the lines you
give it, or, with `RealitaVoice`, the replies of a LiveKit `AgentSession` that
listens to a participant and can be interrupted. It needs Node.js 22 or newer
on `PATH`.

```sh
pip install 'urun-livekit[realita]'
```

```python
from urun_livekit.realita import RealitaPerformer

performer = RealitaPerformer(reference_image="performer.png", prompt="A friendly host.")
await performer.start(room)  # a connected livekit.rtc.Room
await performer.say("Hello, and welcome.")
await performer.aclose()  # ends the session and frees its seat
```

Limits: it is a preview whose API can change. It is verified live at 1920x1080
(Realita's default) and at 1344x768 (`params={"vsr": False}`); one live 1080p
run, on a 2 vCPU machine, froze the picture for 3 s. The
[example](https://github.com/urun-sh/urun-livekit/tree/main/examples/realita)
runs a performance from the command line and a conversation with a participant.

## Compatibility and license

- Python 3.12 and 3.13.
- `livekit-agents==1.8.13` (pinned).

BSD 2-Clause; see [LICENSE](https://github.com/urun-sh/urun-livekit/blob/main/LICENSE).
Changes are listed in
[CHANGELOG.md](https://github.com/urun-sh/urun-livekit/blob/main/CHANGELOG.md);
to report a vulnerability, see
[SECURITY.md](https://github.com/urun-sh/urun-livekit/blob/main/SECURITY.md).
