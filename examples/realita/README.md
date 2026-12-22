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
`RealitaError` if the performance fails on its own. A performer runs one
performance.

## Limits

- It is a preview: the API can change between releases.
- It speaks fixed lines. It does not listen to the room, hold a conversation or
  support interruption.
- It is verified against a live Realita performance at the default 1920x1080
  and at 1344x768 (`params={"vsr": False}`). One live 1080p run, on a 2 vCPU
  machine, froze the picture for 3 s. Loss handling is since checked by
  replaying captured media, not by another live 1080p run.
- A video packet that is lost and not retransmitted within `playout_delay`
  freezes the picture until the next keyframe.
- It needs Node.js 22 or newer.
- `playout_delay` (0.5 s) adds that much latency. It is also how long the
  performer waits for retransmitted video, so a value below the network's
  recovery time drops pictures.
- Realita can repeat the end of a line. The performer publishes the performance
  as it arrives and does not correct it.
- A line's end is detected from 1.2 s of silence in the received audio.
- Video is decoded and re-encoded in software on the machine that runs it.

## Toward conversation

Realita generates speech itself from the text of a direction, so a voice agent
does not need a separate text-to-speech service:

1. Transcribe participants in the agent process (`urun_livekit.STT`).
2. Send the language model's reply sentence by sentence as `speak` directions on
   the open session.
3. On interruption, append a direction with `replace: true` to discard queued
   lines. Speech already generated still plays; how long that takes has to be
   measured on a live performance.

An agent that brings its own voice needs Realita's audio-driven mode
(`input_audio_buffer.append`) instead, which is a different input path with its
own latency to measure.
