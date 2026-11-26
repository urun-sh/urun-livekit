# Repository conventions

Write documentation, comments, commit messages and pull requests for public contributors. Describe observable behavior, compatibility and tradeoffs. Keep private tickets, agent conversations, experiment identifiers and release-planning commentary out of them.

State capabilities and limitations in the present tense: “The adapter does not support barge-in.” In PR descriptions, explain the change and how to verify it rather than narrating the work.

`src/urun_livekit` contains the installable package; `tests` exercises the adapters through LiveKit Agents and local WebSocket fixtures. Keep microphone, room and worker setup outside the adapter classes. Preserve documented imports and distinguish capabilities of the adapter from those of the hosted model.

Use the offline checks in [CONTRIBUTING.md](CONTRIBUTING.md). Do not send audio to a hosted endpoint as part of CI. When changing packaging, build and install the wheel outside the checkout to check imports.
