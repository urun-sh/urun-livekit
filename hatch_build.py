"""Stage the repository's examples into the package tree before every build.

The committed source of truth for each example lives at ``examples/<name>``;
the published wheel ships it as ``urun_livekit.examples`` so users can run it
from an installed package, for example::

    python -m urun_livekit.examples.native_room

The hook copies the source tree into ``src/urun_livekit/examples`` first, so
the wheel and the repository always carry the same example files and no
second, hand-maintained copy can drift. Because the staging happens before
every build, building from an sdist works the same way: the sdist contains
``examples/`` (it is tracked), and the hook re-stages from it.

Directory names with hyphens, like ``native-room``, are not valid Python
package names, so each example is staged under its underscored name and gets
generated ``__init__.py`` files. An example whose ``agent.py`` defines an
``AgentServer`` also gets a generated ``__main__.py`` that imports and runs
that server, so ``python -m urun_livekit.examples.<name>`` works while the
original file stays runnable as a script from the repository.

The generated ``__main__.py`` must stay thin and import the entrypoint from
``agent`` rather than define it: LiveKit Agents runs each job in a
multiprocessing subprocess, and on Linux the forkserver start method only
re-imports ``__main__`` for script runs (``python agent.py``), not for
``python -m`` runs. An entrypoint defined in the importable ``agent`` module
unpickles there; one defined in ``__main__`` does not.
"""

import shutil
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

EXAMPLES_DIR = "examples"
AGENT_ENTRYPOINT = "agent.py"


def _package_name(example_dir: Path) -> str:
    return example_dir.name.replace("-", "_")


def stage_examples(repo_root: Path) -> Path:
    """Stage ``examples/`` into ``repo_root/src/urun_livekit/examples``."""
    examples = repo_root / EXAMPLES_DIR
    dest = repo_root / "src" / "urun_livekit" / "examples"
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    (dest / "__init__.py").write_text(
        '"""Runnable examples, staged from the repository\'s examples/ tree."""\n',
        encoding="utf-8",
    )
    for example_dir in sorted(examples.iterdir()):
        if not example_dir.is_dir():
            continue
        target = dest / _package_name(example_dir)
        shutil.copytree(
            example_dir,
            target,
            # the wheel artifacts rule force-includes the staged tree despite
            # .gitignore, so credential files must be excluded here as well;
            # .env.* also drops .env.example templates, which no example uses
            ignore=shutil.ignore_patterns(
                "__pycache__", ".env", ".env.*", "*.key", "*.pem"
            ),
        )
        (target / "__init__.py").write_text(
            f'"""Staged from examples/{example_dir.name}."""\n', encoding="utf-8"
        )
        agent = target / AGENT_ENTRYPOINT
        if agent.exists():
            # Thin runner: the entrypoint stays in the importable agent module
            # so job subprocesses can unpickle it under any start method.
            package = f"urun_livekit.examples.{_package_name(example_dir)}.agent"
            (target / "__main__.py").write_text(
                "from livekit.agents import cli\n"
                "\n"
                f"from {package} import server\n"
                "\n"
                'if __name__ == "__main__":\n'
                "    cli.run_app(server)\n",
                encoding="utf-8",
            )
    return dest


class ExamplesBuildHook(BuildHookInterface):
    PLUGIN_NAME = "examples"

    def initialize(self, version, build_data):
        stage_examples(Path(self.root))
