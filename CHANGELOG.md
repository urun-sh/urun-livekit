# Changelog

## Unreleased

- `STT` defaults to `parakeet-tdt-0.6b-v3:bf16`, a model the hosted endpoint serves. The previous default, `nemotron-3.5-asr:fp16`, is not served there, so a default `STT()` was refused with a WebSocket 404. Pass `model="nemotron-3.5-asr:fp16"` to keep the old model on a deployment that serves it.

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
