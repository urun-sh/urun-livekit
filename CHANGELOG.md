# Changelog

## Unreleased

- Preview: `RealitaPerformer(lip_sync=True)` moves the performer's lips to the
  audio of an `AgentSession`, such as the voice agent's own voice, instead of
  generating speech from the reply's text. `RealitaVoice` passes the audio on.
  `converse.py` takes `--lip-sync`. The default is unchanged.

## 0.3.1

- Fix: a reply sent to the Realita performer right after an interruption is
  heard. Realita spoke it with the sound muted.

## 0.3.0

- `RealtimeModel(modalities=["text"])` takes the voice agent's replies as text,
  for an `AgentSession` that voices them itself. The session still hears the
  caller and reports when they start speaking.
- Preview: `urun_livekit.realita.RealitaVoice` makes the Realita performer the
  voice of a LiveKit `AgentSession`: Realita speaks the reply sentence by
  sentence, and speaking over it interrupts it. There is no text-to-speech
  service.
- `RealitaPerformer.interrupt()` silences the published audio and drops the
  lines not yet spoken.
- `python -m urun_livekit.examples.realita.converse` talks with one participant
  through the voice agent. It interrupts a reply as soon as its own voice
  activity detector hears the caller, without waiting for the voice agent's
  `speech_started`.
- The Realita performer no longer loses video to bursts of packets on a small
  machine: its media tap empties the socket on a thread of its own.
- When Realita's media stops for 5 s, `RealitaPerformer.wait_closed()` and
  `say()` raise `RealitaError` and the session closes. Each later line used to
  wait 30 s and fail on its own.

## 0.2.0

- Preview: `urun_livekit.realita.RealitaPerformer` puts a Realita video
  performance into a LiveKit room you connect, with `start`, `say`,
  `wait_closed`, `aclose` and `report`. It speaks fixed lines: no conversation
  and no interruption. Install it with `urun-livekit[realita]`; it needs
  Node.js 22 or newer on `PATH`, and says so when `start` cannot find it.
- The wheel carries the performer's receive-only media tap as one bundled
  JavaScript file, with the bundled packages' licenses; there is nothing to
  `npm install`.
- `python -m urun_livekit.examples.realita` replaces the repository-only
  `bridges/realita` program, which is removed.
- The base install's dependencies are unchanged.

## 0.1.7

- The session sends caller audio in 20 ms appends instead of 100 ms. The
  server sees the start of a barge-in up to 80 ms sooner.
- The README and both examples build the session with
  `AgentSession(llm=model, aec_warmup_duration=None)`. The endpoint tells the
  agent's own echo from the caller's speech. LiveKit's default 3 s AEC warm-up
  replaced the caller's audio with silence during the agent's first reply, so
  a caller who spoke over that reply was not heard for about 2 s.
- The docstrings now describe server-side interruption: the endpoint sends
  `input_audio_buffer.speech_started` and cancels the reply itself.
- README: the barge-in stop time is now the measured value, 0.33 s median and
  0.36 s at the 95th percentile, replacing "about 0.2 s".
- The session logs `session.queued` at `INFO` on the `urun_livekit` logger,
  with the queue position and elapsed wait when the server supplies them.

## 0.1.6

- README: quickstart first. One Quickstart section replaces the Install and API key sections, followed by the restaurant example, the LiveKit room steps, the code example, limits and compatibility.

## 0.1.5

- Package metadata declares the license as the SPDX expression `BSD-2-Clause` and links the issue tracker and changelog.
- `python -m urun_livekit.examples.restaurant console` takes a practice pickup
  order with a per-session cart and Python pricing. It also runs in a room.
- The README's Limits no longer claim that a cut-short reply's message keeps
  the whole reply in the chat history: the history can end at the last text
  streamed before the cut, while the model's transcript may hold words that
  were never played.

## 0.1.4

0.1.3 was tagged but never reached PyPI, so 0.1.4 is the first published release with the 0.1.3 changes below.

- The build backend is pinned to `hatchling==1.27.0`, which writes Metadata-Version 2.4. Newer hatchling releases write 2.5, which the release workflow's PyPI publish step rejects.

## 0.1.3

0.1.2 was tagged but never reached PyPI, so 0.1.3 is the first published release with the 0.1.2 changes below.

- The native-room example's `token` command also prints a LiveKit Meet link (`https://meet.livekit.io/custom?liveKitUrl=...&token=...`) that joins the room with the new token in one click.
- The README covers only the `voice-agent` session: install, API key, one example, a complete LiveKit room walkthrough that needs only Docker, console mode, limits observed against the production endpoint, and compatibility. The speech-to-text path and the LiveKit CLI are no longer documented there.
- `RealtimeModel` sends the agent's instructions, function tools and `tool_choice` (`auto` or `none`) in a `session.update`, again first on every reconnect; an agent with neither instructions nor tools sends none, as before. Server function calls run through LiveKit's tool runner, each output goes back as a `function_call_output`, and the server speaks the result itself (`auto_tool_reply_generation=True`, no `response.create`).
- `RealtimeModel` reports the server's transcript of each caller turn, which arrives as the user item's `conversation.item.done`, as a final user transcript (`user_transcription=True`). The transcript reaches `user_input_transcribed` and the chat history. The reply's text comes from the audio transcript alone, so the server's parallel `response.output_text.delta` stream no longer risks doubling it.
- `RealtimeModel`'s `session.update` asks for spoken output only (`output_modalities: ["audio"]`), as the agent plays every reply as audio.
- `RealtimeSession.wait_until_ready()` returns once the server has started the session and applied its configuration (`session.updated`, or `session.created` when there is nothing to configure). The server may queue a new session before it listens, so an app can hold the caller until then. Each reconnect waits again.

## 0.1.2

- `urun_livekit.room_token(room, identity)` mints a LiveKit room join token for local testing, signed with explicit credentials, then `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET`, then the dev server's `devkey` and `secret`. The native-room example exposes it as `python -m urun_livekit.examples.native_room token [--room demo] [--identity you] [--name you] [--valid-for 24h]`, which prints only the token on standard output; `dev`, `console` and `start` are unchanged.
- The README and the native-room guide no longer require the LiveKit CLI: they create the join token with the example's `token` command, state that console mode needs no server and no token, and keep `lk` only as an optional tool with its install commands. The README links the example guide by absolute URL so the link works on PyPI.

## 0.1.1

- The README opens with the quickstart: install the package, set the uRun keys, run the native-room example, and see the expected output, so the package page matches the code.

## 0.1.0

- Tag-driven release workflow: a `v*` tag whose version matches `pyproject.toml` builds the wheel and sdist, gates on a clean-consumer install, publishes to PyPI through trusted publishing, verifies the registry serves the release, and attaches the same files to a GitHub release.
- `urun_livekit.__version__` reports the package version.
- `RealtimeModel` connects a LiveKit `AgentSession` to the uRun voice endpoint for server-detected turns and spoken replies.
- `STT` provides streaming transcription with LiveKit-controlled turn boundaries.
