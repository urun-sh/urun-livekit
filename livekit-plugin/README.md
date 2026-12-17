# livekit-plugins-urun

This directory holds `livekit-plugins-urun`, laid out as it sits in the [livekit/agents](https://github.com/livekit/agents) repository. It provides `from livekit.plugins import urun` with `urun.RealtimeModel` and `urun.STT` for `livekit-agents` 1.9.4 and later on Python 3.10 and later. See [its README](livekit-plugins/livekit-plugins-urun/README.md) for usage.

This integration is developed and maintained by the uRun team.

It is a separate package from `urun-livekit`, which this repository publishes and which keeps its own `urun_livekit` imports and `livekit-agents==1.8.13` pin. The plugin directory is licensed under Apache-2.0, the license of livekit/agents.

| Path | Destination in livekit/agents |
| --- | --- |
| `livekit-plugins/livekit-plugins-urun/` | `livekit-plugins/livekit-plugins-urun/` |
| `livekit-plugins/livekit-plugins-urun/tests/stt_protocol.py` | the plugin's local wire protocol for the shared STT contract suite in `tests/stt_harness/` |
| `tests/test_plugin_urun_realtime.py`, `tests/test_plugin_urun_stt.py` | `tests/` |

## Checks

`check.sh` copies the plugin and its tests into a livekit/agents checkout, registers the package as a workspace member and as the `urun` extra of `livekit-agents`, and runs that repository's offline checks: `ruff format --check`, `ruff check`, `scripts/check_exception_logging.py`, strict mypy, the plugin's unit tests and the STT contract suite.

```sh
git clone https://github.com/livekit/agents.git ../agents
(cd ../agents && uv sync --all-extras --dev)
livekit-plugin/check.sh ../agents
```

The tests run against local WebSocket servers and send no audio to uRun.
