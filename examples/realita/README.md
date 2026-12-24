# Realita performer in a LiveKit room (preview)

A server-side process that puts one [Realita](https://urun.sh) performance into a
LiveKit room as a single participant with a camera and a microphone track, and
speaks the lines you give it. No browser is involved.

```text
hub realtime session ── admission, params, spoken lines ──┐
                                                          RealitaPerformer ── LiveKit room
uRun media room ── H.264 + Opus RTP ── media tap (Node) ──┘
```

`agent.py` connects to a LiveKit room and uses the package's
`urun_livekit.realita.RealitaPerformer`. The performer opens one hub realtime
session, sets the reference image and prompt, and sends each line as a spoken
direction on that session. Its media tap joins the session's media room to
receive only, using the public `@urun-sh/openai` SDK. The performer decodes the
media and publishes it, keeping audio and video on the sender's own timeline.

## Run it

Requirements: Python 3.12 or newer and Node.js 22 or newer on `PATH`. The media
tap ships inside the wheel, so there is nothing to `npm install`.

```sh
pip install 'urun-livekit[realita]'

export URUN_API_KEY=...                  # stays in this process
export LIVEKIT_URL=ws://127.0.0.1:7880   # for example: livekit-server --dev
export LIVEKIT_TOKEN=$(python -c 'from datetime import timedelta
from urun_livekit.tokens import room_token
print(room_token("demo", "performer", ttl=timedelta(hours=1)))')

python -m urun_livekit.examples.realita \
  --reference-image performer.png \
  --prompt "A friendly host in a bright studio, looking at the camera." \
  --line "Hello, and welcome." \
  --line "Here is a second sentence on the same session." \
  --trace trace.json
```

A run takes a Realita seat from the moment it dials until it exits, and waits in
the queue when none is free (`--queue-timeout`, 60 s by default). Ctrl-C,
`SIGTERM`, a failed line or a lost room connection closes the hub session and
leaves the room.

Give the process a short-lived token for one room, never your LiveKit API secret.

To watch from a second participant and record what it receives, start this in
another shell first, with a token for a different identity:

```sh
python -m urun_livekit.examples.realita.subscribe recording.mp4
```

It writes `recording.mp4` and `recording.json`: when video and audio arrived,
when each line started and ended, the resolutions, the frame count and the
received frame rate.

`--trace` writes `RealitaPerformer.report()`: the performer's side in seconds
since the start (queued, media granted, first frames, each line, teardown), the
region-bearing media host, and counts of lost and dropped media. It holds no
keys or grants.

## In your own program

```python
from livekit import rtc
from urun_livekit.realita import RealitaPerformer

room = rtc.Room()
await room.connect(livekit_url, token)
performer = RealitaPerformer(
    reference_image="performer.png",
    prompt="A friendly host in a bright studio, looking at the camera.",
)
try:
    await performer.start(room)  # takes a seat; returns at the first picture
    await performer.say("Hello, and welcome.")  # returns once it has been spoken
finally:
    await performer.aclose()  # ends the session and frees the seat
    await room.disconnect()
```

The room is yours: the performer publishes into it and never connects or
disconnects it. `wait_closed()` returns after `aclose()` and raises
`RealitaError` if the performance fails on its own, for example when no media
has arrived for 5 s. A performer runs one performance. `interrupt()` stops what
is being spoken.

## Talk with it

`converse.py` listens to one participant and answers through Realita. uRun's
voice agent (the `voice-agent` realtime session) hears them, detects the end of
their turn and writes the reply as text; each sentence goes to Realita as a
spoken direction. Realita generates the speech from that text, so it is the only
voice.

```sh
pip install 'urun-livekit[realita]'

python -m urun_livekit.examples.realita.converse \
  --reference-image performer.png \
  --prompt "A friendly host in a bright studio, looking at the camera." \
  --trace trace.json
```

It takes the same environment as above, listens to the first participant who
joins (or `--caller IDENTITY`) and never to its own track. It runs until that
participant leaves or you stop it. Participants should use echo cancellation or
headphones, as browsers do by default: speech from their speakers that reaches
their microphone interrupts the reply.

Speaking over a reply interrupts it: the published audio goes silent and Realita
is told to drop the sentences it has not spoken. It takes that on its next
chunk, so the picture keeps talking a little longer. An interrupted reply is not
resumed.

`converse.py` interrupts when its own voice activity detector (Silero, on the
caller's track) hears speech start. The voice agent also reports
`speech_started`, but that can arrive several seconds into the caller's speech,
and with a realtime model that detects turns LiveKit acts on nothing else. A
noise the detector takes for speech also cuts the reply.

In your own agent, `RealitaVoice` is the session's audio output and its
`tts_node`, and `RealtimeModel(modalities=["text"])` makes the voice agent reply
in text:

```python
from livekit.agents import Agent, AgentSession, room_io
from urun_livekit import RealtimeModel
from urun_livekit.realita import RealitaPerformer, RealitaVoice

voice = RealitaVoice(performer)  # performer already started


class Host(Agent):
    def tts_node(self, text, model_settings):
        return voice.tts_node(text)


session = AgentSession(llm=RealtimeModel(modalities=["text"]), tts=voice.tts)
session.output.audio = voice
await session.start(
    Host(instructions="..."),
    room=room,
    # Synchronised transcription would follow the silent frames.
    room_options=room_io.RoomOptions(
        audio_output=False,
        text_output=room_io.TextOutputOptions(sync_transcription=False),
    ),
)
```

This session interrupts on the model's `speech_started` alone. To interrupt as
soon as your process hears the caller, give the session a `vad` and call
`session.interrupt()` when `user_state_changed` reports `speaking`, as
`interrupt_on_speech` in `converse.py` does.

A session with its own STT and LLM instead of a realtime model works too; it
needs `tts=voice.tts` only for `session.say()`.

## The voice agent's own voice

By default Realita generates the speech, from text. With `lip_sync=True` it moves
the performer's lips to the voice agent's speech instead (Realita's `refa2v`
mode). Realita then does not wait for a sentence to be written and generates no
sound, so a reply starts sooner. The voice is the voice agent's, not one that
Realita matched to the picture.

```sh
python -m urun_livekit.examples.realita.converse --lip-sync \
  --params '{"resolution": "864x480"}' --playout-delay 0.2 \
  --reference-image performer.png \
  --prompt "A friendly host in a bright studio, looking at the camera."
```

In your own agent the session keeps its audio replies and needs no `tts_node`:

```python
performer = RealitaPerformer(..., lip_sync=True, params={"resolution": "864x480"})

session = AgentSession(llm=RealtimeModel())
session.output.audio = RealitaVoice(performer)  # performer already started
await session.start(
    Agent(instructions="..."),
    room=room,
    room_options=room_io.RoomOptions(audio_output=False),
)
```

- It has been checked against a local stand-in for Realita, not in a live
  performance.
- Use a 480p size. At 1344x768 Realita can fall behind realtime in this mode.
- After an interruption the published audio goes silent at once, but the lips
  can move for up to 3 s longer: the performer sends audio up to 1.2 s ahead, and
  Realita plays what it has. The next reply waits for that to end.
- The voice agent's audio has to arrive at realtime or faster, about 70 KB/s on
  its connection. When it is late, the reply has a hole in it.
- `RealitaPerformer.say()` raises, and `converse.py` gives no greeting: speak
  first.
- A session with its own STT, LLM and TTS works too: Realita moves the lips to
  its TTS.

## Reply time

The time from the caller falling silent to Realita's voice in the room adds up
from these steps, each measured on its own at 1344x768 without `lip_sync`:

| Step | Seconds |
| --- | --- |
| The voice agent ends the turn and writes the first sentence | 0.5 to 1.0; up to 1.8 after a short "bye" |
| Realita waits for its next 0.7 s chunk of video | 0 to 0.7 |
| Realita generates that chunk and the next one, which completes its sound | 1.4 to 1.7 |
| Silence at the start of the generated sound | 0.2 to 0.7 |
| The network, between the caller, the room, your process and Realita | 0.5 to 1.5 |
| `playout_delay` | 0.5 |

By that sum most replies take 4 to 5 s; no live call has confirmed it. The
lowest values already add up to 3.1 s, so do not plan on a reply under 3 s at
this size.

Three settings shorten it:

- `playout_delay=0.2` takes off 0.3 s. It leaves less time to recover a lost
  video packet, so use it where the network to uRun is short and clean.
- `params={"resolution": "864x480"}` generates a chunk in a little over half the
  time. Realita upscales the picture to 1080p unless `vsr` is `False`; it is
  softer than one generated at 1344x768. The performer has not been run live at
  this size.
- `lip_sync=True` takes off the wait for a sentence, the second chunk and the
  silence at the start of the generated sound.

The caller's audio has to reach the voice agent steadily. A connection that
holds it up for a second sounds like a pause: the voice agent can take it for the
end of the turn, or end the turn late.

## Limits

- It is a preview: the API can change between releases.
- It is verified against a live Realita performance at the default 1920x1080
  and at 1344x768 (`params={"vsr": False}`). One live 1080p run, on a 2 vCPU
  machine, froze the picture for 3 s. Loss handling is since checked by
  replaying captured media, not by another live 1080p run.
- A conversation is verified by one live run at 1344x768, over a connection that
  held the audio up for more than a second at a time. The caller waited 4.9 to
  13 s for each reply.
- A video packet that is lost and not retransmitted within `playout_delay`
  freezes the picture until the next keyframe.
- It needs Node.js 22 or newer.
- `playout_delay` (0.5 s) adds that much latency. It is also how long the
  performer waits for retransmitted video, so a value below the network's
  recovery time drops pictures.
- Realita can repeat the end of a line. The performer publishes the performance
  as it arrives and does not correct it.
- Without `lip_sync`, a line's end is detected from 1.2 s of silence in the
  received audio. A reply of several sentences also ends only once enough speech
  has been heard for its words, or after 4 s of silence.
- Without `lip_sync`, the chat history of an interrupted reply keeps as many
  words as 2.5 words a second puts before the interruption; it is an estimate,
  not what was heard.
- The voice agent does not know what Realita has said aloud. Its own history
  keeps the whole text of an interrupted reply, and it cannot recognise an echo
  of Realita's voice: the caller's client has to cancel it.
- LiveKit's AEC warm-up (`aec_warmup_duration`, 3 s by default) applies to the
  first reply: the caller cannot interrupt during it.
- Video is decoded and re-encoded in software on the machine that runs it.
