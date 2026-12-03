"""The build hook stages examples/ into the installable package.

The wheel ships each example as ``urun_livekit.examples.<name>`` so users can
run it from an installed package, for example
``python -m urun_livekit.examples.native_room``. These tests check the
staging contract the wheel build depends on: one source of truth under
``examples/``, regenerated copies, and the generated package files.
"""

import shutil
from pathlib import Path

from hatch_build import stage_examples


def make_repo(tmp_path: Path) -> Path:
    examples = tmp_path / "examples" / "native-room"
    examples.mkdir(parents=True)
    (examples / "agent.py").write_text("ENTRYPOINT = 'agent'\n", encoding="utf-8")
    (examples / "README.md").write_text("# Native room example\n", encoding="utf-8")
    return tmp_path


def test_staging_excludes_credential_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    examples = repo / "examples" / "native-room"
    for name in (".env", ".env.local", "service.key", "cert.pem"):
        (examples / name).write_text("secret\n", encoding="utf-8")

    stage_examples(repo)

    staged = repo / "src" / "urun_livekit" / "examples" / "native_room"
    for name in (".env", ".env.local", "service.key", "cert.pem"):
        assert not (staged / name).exists()
    assert (staged / "agent.py").is_file()


def test_stages_examples_as_package_modules(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    stage_examples(repo)

    staged = repo / "src" / "urun_livekit" / "examples"
    assert (staged / "__init__.py").is_file()
    room = staged / "native_room"
    assert (room / "__init__.py").is_file()
    # hyphenated directory names are not valid Python package names, so the
    # staged name is the underscored form
    assert not (staged / "native-room").exists()
    assert (room / "agent.py").read_text(encoding="utf-8") == "ENTRYPOINT = 'agent'\n"
    # __main__.py makes `python -m urun_livekit.examples.native_room` work; it
    # imports main() from the importable agent module because the job
    # subprocesses must be able to unpickle the entrypoint without re-running
    # __main__ (the forkserver start method does not re-import it for -m runs)
    main = (room / "__main__.py").read_text(encoding="utf-8")
    assert "from urun_livekit.examples.native_room.agent import main" in main
    assert "    main()" in main
    assert "def " not in main
    assert (room / "README.md").is_file()


def test_staging_regenerates_and_removes_stale_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    stage_examples(repo)

    stale = repo / "src" / "urun_livekit" / "examples" / "native_room" / "stale.py"
    stale.write_text("leftover\n", encoding="utf-8")
    source = repo / "examples" / "native-room" / "agent.py"
    source.write_text("ENTRYPOINT = 'changed'\n", encoding="utf-8")

    stage_examples(repo)

    assert not stale.exists()
    staged_agent = repo / "src" / "urun_livekit" / "examples" / "native_room" / "agent.py"
    assert staged_agent.read_text(encoding="utf-8") == "ENTRYPOINT = 'changed'\n"


def test_example_without_agent_entrypoint_stages_without_main(tmp_path: Path) -> None:
    extra = tmp_path / "examples" / "text-demo"
    extra.mkdir(parents=True)
    (extra / "README.md").write_text("# Text demo\n", encoding="utf-8")
    make_repo(tmp_path)

    stage_examples(tmp_path)

    staged = tmp_path / "src" / "urun_livekit" / "examples" / "text_demo"
    assert (staged / "__init__.py").is_file()
    assert (staged / "README.md").is_file()
    assert not (staged / "__main__.py").exists()


def test_staging_ignores_pycache(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    cache = repo / "examples" / "native-room" / "__pycache__"
    cache.mkdir()
    (cache / "agent.cpython-312.pyc").write_bytes(b"")

    stage_examples(repo)

    staged_cache = repo / "src" / "urun_livekit" / "examples" / "native_room" / "__pycache__"
    assert not staged_cache.exists()
    # leave the checkout as it was found
    shutil.rmtree(cache)
