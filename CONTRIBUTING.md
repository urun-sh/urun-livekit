# Contributing

Report bugs with the package and Python versions, expected behavior, and a minimal reproduction using synthetic input. For sensitive reports, see [SECURITY.md](SECURITY.md).

## Local development

Use Python 3.12 or 3.13. From the repository root:

```sh
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e '.[dev]'
.venv/bin/ruff check src tests
.venv/bin/python -m pytest tests
```

Building the distributions (`uv build`) also needs Node.js 22 or newer with npm:
the build bundles the Realita media tap in `realita-tap/` into the package. An
editable install skips that step; to run the Realita performer from a checkout,
build the bundle once with
`npm --prefix realita-tap ci && npm --prefix realita-tap run build`.

The tests use local fixtures and require no uRun credentials. Live sessions send audio to the configured endpoint and may incur charges.

The release workflow publishes on `v*` tags; do not create release tags as part of a contribution.

## Pull requests

Sign commits, describe changes to public behavior, and include the checks you ran. Changes to `main` require a reviewed pull request and passing CI and are squash-merged. Contributions use the repository's [BSD-2-Clause license](LICENSE).
