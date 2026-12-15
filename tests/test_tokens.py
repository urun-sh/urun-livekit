"""Room join tokens for local testing, without the LiveKit CLI.

``urun_livekit.room_token`` mints a LiveKit join token, and the native-room
example exposes it as a ``token`` subcommand. These tests verify the minted
tokens with LiveKit's own verifier and exercise the subcommand with a patched
``sys.argv``; nothing here needs a LiveKit server, audio or network access.
"""

import importlib.util
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from livekit import api

from urun_livekit import room_token

AGENT_PATH = Path(__file__).resolve().parents[1] / "examples" / "native-room" / "agent.py"


@pytest.fixture
def no_livekit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"):
        monkeypatch.delenv(name, raising=False)


def lifetime(token: str) -> int:
    claims = jwt.decode(token, options={"verify_signature": False})
    return claims["exp"] - claims["nbf"]


def test_dev_defaults_mint_a_join_token_for_the_dev_server(no_livekit_env: None) -> None:
    token = room_token("demo", "you")

    claims = api.TokenVerifier("devkey", "secret").verify(token)

    assert claims.video.room_join is True
    assert claims.video.room == "demo"
    assert claims.identity == "you"
    assert claims.name == ""
    assert abs(lifetime(token) - 24 * 3600) <= 2


def test_environment_credentials_override_the_dev_defaults(
    no_livekit_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVEKIT_API_KEY", "envkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "env-secret-long-enough-for-hs256")

    token = room_token("demo", "you")

    assert api.TokenVerifier("envkey", "env-secret-long-enough-for-hs256").verify(token)
    with pytest.raises(jwt.InvalidTokenError):
        api.TokenVerifier("devkey", "secret").verify(token)


def test_explicit_credentials_name_and_ttl_take_precedence(
    no_livekit_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVEKIT_API_KEY", "envkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "env-secret-long-enough-for-hs256")

    token = room_token(
        "lobby",
        "ana",
        ttl=timedelta(minutes=5),
        api_key="argkey",
        api_secret="arg-secret-long-enough-for-hs256",
        name="Ana",
    )

    claims = api.TokenVerifier("argkey", "arg-secret-long-enough-for-hs256").verify(token)
    assert claims.video.room == "lobby"
    assert claims.identity == "ana"
    assert claims.name == "Ana"
    assert abs(lifetime(token) - 300) <= 2


@pytest.fixture
def agent():
    spec = importlib.util.spec_from_file_location("native_room_agent", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_main(agent, monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", [str(AGENT_PATH), *args])
    agent.main()


def test_token_subcommand_prints_only_the_jwt_on_stdout(
    agent, no_livekit_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(agent.cli, "run_app", pytest.fail)

    run_main(agent, monkeypatch, "token")

    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 1
    claims = api.TokenVerifier("devkey", "secret").verify(lines[0])
    assert claims.video.room_join is True
    assert claims.video.room == "demo"
    assert claims.identity == "you"
    assert claims.name == "you"
    assert abs(lifetime(lines[0]) - 24 * 3600) <= 2
    assert "ws://localhost:7880" in err
    assert "demo" in err
    assert "secret" not in err


def test_token_subcommand_options(
    agent, no_livekit_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.livekit.cloud")

    run_main(
        agent,
        monkeypatch,
        "token",
        "--room",
        "lobby",
        "--identity",
        "ana",
        "--name",
        "Ana",
        "--valid-for",
        "90m",
    )

    out, err = capsys.readouterr()
    claims = api.TokenVerifier("devkey", "secret").verify(out.strip())
    assert claims.video.room == "lobby"
    assert claims.identity == "ana"
    assert claims.name == "Ana"
    assert abs(lifetime(out.strip()) - 90 * 60) <= 2
    assert "wss://example.livekit.cloud" in err


def test_token_subcommand_prints_a_meet_link_that_joins_with_the_token(
    agent, no_livekit_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    run_main(agent, monkeypatch, "token", "--room", "demo", "--identity", "you")

    out, err = capsys.readouterr()
    (link,) = [word for word in err.split() if word.startswith("https://meet.livekit.io/custom?")]
    query = parse_qs(urlsplit(link).query)
    assert query == {"liveKitUrl": ["ws://localhost:7880"], "token": [out.strip()]}


@pytest.mark.parametrize("valid_for", ["3600s", "24h"])
def test_token_subcommand_duration_units(
    agent,
    valid_for: str,
    no_livekit_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    run_main(agent, monkeypatch, "token", "--valid-for", valid_for)

    out, _ = capsys.readouterr()
    expected = {"3600s": 3600, "24h": 24 * 3600}[valid_for]
    assert abs(lifetime(out.strip()) - expected) <= 2


@pytest.mark.parametrize(
    "args", [["--valid-for", "10x"], ["--valid-for", "0h"], ["--valid-for", "h"], ["--bogus"]]
)
def test_token_subcommand_rejects_bad_arguments(
    agent,
    args: list[str],
    no_livekit_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    with pytest.raises(SystemExit) as exc:
        run_main(agent, monkeypatch, "token", *args)

    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("args", [["dev"], ["console"], ["start"], ["--help"], []])
def test_other_commands_go_to_the_livekit_cli(
    agent, args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(agent.cli, "run_app", lambda server: calls.append((server, sys.argv[1:])))

    run_main(agent, monkeypatch, *args)

    assert calls == [(agent.server, args)]
