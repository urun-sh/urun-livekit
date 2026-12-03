# Changelog

## 0.1.1

- The README opens with the quickstart: install the package, set the uRun keys, run the native-room example, and see the expected output, so the package page matches the code.

## 0.1.0

- Tag-driven release workflow: a `v*` tag whose version matches `pyproject.toml` builds the wheel and sdist, gates on a clean-consumer install, publishes to PyPI through trusted publishing, verifies the registry serves the release, and attaches the same files to a GitHub release.
- `urun_livekit.__version__` reports the package version.
- `RealtimeModel` connects a LiveKit `AgentSession` to the uRun voice endpoint for server-detected turns and spoken replies.
- `STT` provides streaming transcription with LiveKit-controlled turn boundaries.
