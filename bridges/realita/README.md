# Realita performer in a LiveKit room

A server-side process that puts one [Realita](https://urun.sh) performance into a
LiveKit room as a single participant with a camera and a microphone track. No
browser is involved.

```text
hub realtime session ── admission, params, spoken lines ──┐
                                                          bridge.py ── LiveKit room
uRun media room ── H.264 + Opus RTP ── tap.mjs ───────────┘
```

`bridge.py` opens one hub realtime session, sets the reference image and prompt,
and sends each `--line` as a spoken direction on that same session. `tap.mjs`
joins the session's media room to receive only, using the public
`@urun-sh/openai` SDK. The bridge decodes the media and publishes it, keeping
audio and video on the sender's own timeline.

## Run it

Requirements: Python 3.12 or newer and Node.js 22 or newer.

From the repository root:

```sh
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e .
npm ci --omit=dev --prefix bridges/realita

export URUN_API_KEY=...                  # stays in this process
export LIVEKIT_URL=ws://127.0.0.1:7880   # for example: livekit-server --dev
export LIVEKIT_TOKEN=$(.venv/bin/python -c 'from datetime import timedelta
from urun_livekit.tokens import room_token
print(room_token("demo", "performer", ttl=timedelta(hours=1)))')

.venv/bin/python bridges/realita/bridge.py \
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

Give the bridge a short-lived token for one room, never your LiveKit API secret.

To watch from a second participant and record what it receives, start this in
another shell first, with a token for a different identity:

```sh
.venv/bin/python bridges/realita/subscribe.py recording.mp4
```

It writes `recording.mp4` and `recording.json`: when video and audio arrived,
when each line started and ended, the resolution, the frame count and the
received frame rate.

`--trace` records the bridge's side in seconds since the dial (queued, media
granted, first frames, each line, teardown), the region-bearing media host, and
counts of lost and dropped media. It holds no keys or grants.

## Limits

- It is verified against a live Realita performance at 1344x768
  (`--params '{"vsr": false}'`). Realita's default 1080p output is verified only
  with a local stand-in performer.
- `--playout-delay` (0.5 s) adds that much latency. It is also how long the bridge
  waits for retransmitted video, so a value below the network's recovery time
  drops pictures.
- The performer can repeat the end of a line. The bridge publishes the
  performance as it arrives and does not correct it.
- It speaks fixed lines. It does not listen to the room, hold a conversation or
  support interruption.
- A line's end is detected from 1.2 s of silence in the received audio.
- Video is decoded and re-encoded in software on the machine that runs it.
- It is not part of the `urun-livekit` package and adds no Python API.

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
