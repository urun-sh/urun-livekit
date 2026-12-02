# Release verification runbook

What a human runs after a release to prove the published artifact is the
tested artifact. The release workflow already verifies the publish in CI;
this is the independent check from outside, against the public registries.

## Step 1 — create the release tag

Create and push the `v*` tag on the `main` head whose CI is green, with the
tag version matching `pyproject.toml` exactly (for example `v0.2.0`). The
tag is the release decision: the tag-driven release workflow publishes to
PyPI through trusted publishing only once the owner has given the go-ahead
by having the tag pushed, and the workflow asserts that the released
commit's `pyproject.toml` version equals the tag.

The `release tags` ruleset protects `v*` tag creation, update and deletion,
but its bypass list is not empty: the `urun-sandbox` GitHub App is a bypass
actor and can create the tag through the API, so no human is required. For
actors not on the bypass list the ruleset applies in full; pushing by hand
still works:

```sh
git tag -a v0.2.0 <reviewed-main-sha> -m "v0.2.0"
git push origin v0.2.0
```

## Step 2 — wait for the release workflow

Watch the `release` workflow on the tag until every job is green
(`version`, `python-gate`, `publish`, `verify`, `github-release`). It builds
the sdist and wheel once, publishes exactly those files to PyPI, and
attaches the same files to the `v0.2.0` GitHub release.

## Step 3 — verify the published release

From a checkout of the released commit (package and repository names are
read from `pyproject.toml`), run with a Python 3.12+ interpreter:

```sh
python3.12 scripts/verify-release.py 0.2.0
```

The script needs only the stdlib plus `uv` (or `python -m venv` + pip) for
the clean install; `uv` is used when available. Optional:

- `GITHUB_TOKEN=<token>` — raises the GitHub API rate limit for the release
  lookup (any read-only token).
- `--install-timeout 1800` — the clean install pulls the package's real
  dependencies (livekit-agents and friends) from PyPI; raise this on slow
  networks.
- `--keep-venv` — keep the scratch venv for debugging a failed import.
- `--package NAME --repo OWNER/NAME` — verify some other package/repository.

## What "verified" looks like

One `ok <check>` line per check, then a machine-readable summary:

```
ok pypi_version PyPI serves urun-livekit 0.2.0 with 2 files
ok github_release sdist=urun_livekit-0.2.0.tar.gz wheel=urun_livekit-0.2.0-py3-none-any.whl
ok artifacts_match sdist and wheel sha256 digests match the GitHub release build
ok clean_install installed urun-livekit==0.2.0 from pypi.org into a clean venv (uv, /tmp/verify-release-…)
ok import_version urun_livekit reports 0.2.0
RESULT {"package": "urun-livekit", "version": "0.2.0", "repo": "urun-sh/urun-livekit", "ok": true, "checks": […]}
```

The checks, in order:

1. `pypi_version` — the PyPI JSON API serves the package at this version
   and lists distribution files.
2. `github_release` — the `v<version>` GitHub release carries exactly one
   sdist and one wheel (the files the workflow built and attached).
3. `artifacts_match` — the bytes downloaded from the GitHub release hash to
   the same sha256 that PyPI serves: the published artifact is the tested
   artifact.
4. `clean_install` — a fresh venv installs `<package>==<version>` from
   pypi.org only (no cache, no local path).
5. `import_version` — the installed package imports and reports exactly
   this version.

Exit codes: `0` verified, `1` a named check failed, `2` a registry or
tooling was unreachable. Any nonzero exit means *not verified* — a network
failure prints `fail registry_unreachable …` and never a green line.

Record the `RESULT` line and the digests with the release ticket; the
packaged example run (from a `urun-livekit` install in a clean venv)
completes the acceptance evidence.

## When a check fails

- `pypi_version` — the publish never ran or never finished; re-dispatch the
  release workflow from the tag.
- `github_release` — the workflow did not finish attaching its build, or
  the tag names a different package; do not verify a partial release.
- `artifacts_match` — PyPI serves different bytes than the build (a
  mixed or rebuilt release). Remove the PyPI files or re-cut the release;
  never re-upload a rebuild over the mismatch.
- `clean_install` / `import_version` — the package does not install or
  import as released; check the recorded detail, rerun with `--keep-venv`.
- `registry_unreachable` — decide nothing while the registry is down; run
  again once it answers.
