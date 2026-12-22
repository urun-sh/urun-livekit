#!/usr/bin/env bash
# Release gate for a v* tag: the tag must match pyproject.toml and be
# canonical PEP 440, and the built wheel must install and import in a clean
# consumer. Leaves dist/ for the publish job in .github/workflows/release.yaml
# (PyPI, trusted publishing).
set -euo pipefail
GITHUB_OUTPUT="$(mktemp)"
# --- version
case "$GITHUB_REF" in
  refs/tags/v*) version="${GITHUB_REF#refs/tags/v}" ;;
  *)
    echo "::error::release runs only from a v* tag ref (got ${GITHUB_REF}). For a re-run, dispatch this workflow from the tag."
    exit 1
    ;;
esac
py="$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')"
if [ "$version" != "$py" ]; then
  echo "::error::tag v${version} does not match pyproject.toml version (${py}); fix the version and re-tag."
  exit 1
fi
# urun-livekit ships one package from the repo root, so the wheel
# embeds the root LICENSE.
test -f LICENSE
# The tag decides the release class, so it must be a canonical,
# PyPI-publishable PEP 440 string: rc/dev segments make a
# prerelease (never "latest"); post releases are final. Parse
# with the stdlib — the runner makes no packaging guarantee — and
# refuse anything non-canonical rather than guessing: no leading
# zeros (they normalize away, so the tag would not match the
# published version string) and no local labels (+…, which PyPI
# rejects outright).
python3 - "$version" "$GITHUB_OUTPUT" <<'PY'
import re
import sys

version, out_path = sys.argv[1], sys.argv[2]
m = re.fullmatch(
    r"(?:(?:0|[1-9][0-9]*)!)?"                # epoch
    r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*"  # release
    r"(?:(?P<pre>a|b|rc)(?:0|[1-9][0-9]*))?"  # pre
    r"(?:\.post(?:0|[1-9][0-9]*))?"           # post
    r"(?:\.dev(?P<dev>(?:0|[1-9][0-9]*)))?",  # dev; no local labels
    version,
)
if m is None:
    print(
        f"::error::tag v{version} is not a canonical, PyPI-publishable "
        "PEP 440 version (expected e.g. v0.2.0 or v0.2.0rc1; no "
        "leading zeros, no +local labels); re-tag canonically."
    )
    sys.exit(1)
prerelease = "true" if (m.group("pre") or m.group("dev")) else "false"
with open(out_path, "a", encoding="utf-8") as f:
    f.write(f"prerelease={prerelease}\n")
print(f"Releasing urun-livekit v{version} (prerelease={prerelease}).")
PY
echo "version=${version}" >> "$GITHUB_OUTPUT"

VERSION="$version"; export VERSION
prerelease="$(sed -n "s/^prerelease=//p" "$GITHUB_OUTPUT")"
# --- Build the release distributions (sdist + wheel)
uv build
# --- Record the built distribution filenames
sdist="$(basename "$(ls dist/urun_livekit-*.tar.gz)")"
wheel="$(basename "$(ls dist/urun_livekit-*.whl)")"
# The digests let the verify job prove PyPI serves this build's
# bytes: it downloads both files from the registry and compares.
echo "Built ${sdist} and ${wheel}."

# --- Install the wheel into a clean consumer outside the checkout
CONSUMER="$RUNNER_TEMP/py-consumer"
mkdir -p "$CONSUMER"
cp dist/urun_livekit-*.whl "$RUNNER_TEMP/"
uv venv "$CONSUMER/.venv"
uv pip install --python "$CONSUMER/.venv/bin/python" \
  "$RUNNER_TEMP"/urun_livekit-*.whl

# --- Check the installed wheel imports and reports the release version
cd "$RUNNER_TEMP/py-consumer"
.venv/bin/python - <<'PY'
import os
import subprocess
import sys

import urun_livekit
from urun_livekit import DEFAULT_BASE_URL, RealtimeModel, STT
# The Realita media tap ships in the wheel, with its dependencies' licenses.
from urun_livekit.realita import _performer

assert _performer.TAP.is_file(), _performer.TAP
assert _performer.TAP.with_name("tap.bundle.LICENSES.txt").is_file()
subprocess.run(["node", str(_performer.TAP)], stdin=subprocess.DEVNULL, check=True, timeout=60)
subprocess.run(
    [sys.executable, "-m", "urun_livekit.examples.realita", "--help"], check=True
)
# The wheel must carry the staged native-room example, and its
# module must resolve the entrypoint by package-relative import so
# job subprocesses can unpickle it.
from urun_livekit.examples.native_room import agent

assert urun_livekit.__version__ == os.environ["VERSION"], (
    urun_livekit.__version__,
    os.environ["VERSION"],
)
print("clean consumer imports urun_livekit", urun_livekit.__version__)
# The `python -m` entry point must come up and parse args from the
# installed wheel alone; a command is required (bare runs print
# help and exit).
subprocess.run(
    [sys.executable, "-m", "urun_livekit.examples.native_room", "--help"],
    check=True,
)
print("clean consumer runs urun_livekit.examples.native_room --help")
PY

cd "$GITHUB_WORKSPACE"
# GitHub release with the exact distributions (was job github-release; it now
# precedes the upload, which is idempotent: skip-existing + the registry check).
flags=(--prerelease=false --latest); [ "$prerelease" = true ] && flags=(--prerelease)
gh release view "v${VERSION}" >/dev/null 2>&1 || gh release create "v${VERSION}" dist/* --title "v${VERSION}" --generate-notes "${flags[@]}"
