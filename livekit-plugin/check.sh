#!/usr/bin/env bash
# Install livekit-plugins-urun into a livekit/agents checkout and run that
# repository's offline checks on it.
#
# Usage: livekit-plugin/check.sh /path/to/livekit/agents
#
# The checkout needs a synced environment (`uv sync --all-extras --dev`, or a
# .venv with livekit-agents installed in editable mode plus ruff, mypy,
# pytest, pytest-asyncio and pytest-asyncio-concurrent). The script copies the
# plugin and its tests into the checkout, registers the plugin as a workspace
# member and an `urun` extra, and sends no audio to a hosted endpoint.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
lk="$(cd "${1:?usage: $0 /path/to/livekit/agents}" && pwd)"
plugin="livekit-plugins/livekit-plugins-urun"

rm -rf "${lk:?}/${plugin}"
cp -R "${here}/${plugin}" "${lk}/${plugin}"
cp "${here}"/tests/test_plugin_urun_*.py "${lk}/tests/"

cd "${lk}"
grep -q '^livekit-plugins-urun = ' pyproject.toml ||
    sed -i 's/^livekit-plugins-phonic = { workspace = true }$/&\nlivekit-plugins-urun = { workspace = true }/' pyproject.toml
grep -q '^urun = ' livekit-agents/pyproject.toml ||
    sed -i 's/^phonic = \["livekit-plugins-phonic>=\(.*\)"\]$/&\nurun = ["livekit-plugins-urun>=\1"]/' livekit-agents/pyproject.toml
grep -q '^livekit-plugins-urun = ' pyproject.toml
grep -q '^urun = ' livekit-agents/pyproject.toml

python=".venv/bin/python"
uv pip install --quiet --python "${python}" --no-deps -e "${plugin}"

paths=("${plugin}" tests/test_plugin_urun_realtime.py tests/test_plugin_urun_stt.py)
"${python}" -m ruff format --check "${paths[@]}"
"${python}" -m ruff check "${paths[@]}"
"${python}" scripts/check_exception_logging.py
"${python}" -m mypy -p livekit.plugins.urun
"${python}" -m pytest --unit -q tests/test_plugin_urun_realtime.py tests/test_plugin_urun_stt.py
"${python}" -m pytest --unit -q tests/stt_harness/test_contract.py -k urun
"${python}" -m pytest -q tests/stt_harness/test_registry.py
