"""Credential persistence: the OS keychain is the only store; .env is never written."""

from __future__ import annotations

import pytest

from pandora import pandora_auth


class _Writer:
    """Stand-in for hermes_cli.config's .env writers (must never be called)."""

    def __init__(self):
        self.saved: dict[str, str] = {}
        self.removed: list[str] = []

    def save(self, name: str, value: str) -> None:
        self.saved[name] = value

    def remove(self, name: str) -> None:
        self.removed.append(name)


@pytest.fixture
def env_writer(monkeypatch):
    """Spy on the .env writers AND force the keychain path.

    On a dev machine with `keyring` installed the real OS backend is
    reachable, and a test must never write to it — so the OS backend is
    replaced with one that raises, exercising the keychain-only default.
    """
    import hermes_cli.config as config

    from pandora import pandora_keychain
    from pandora.pandora_keychain import KeychainUnavailable

    writer = _Writer()
    monkeypatch.setattr(config, "save_env_value", writer.save)
    monkeypatch.setattr(config, "remove_env_value", writer.remove)

    def _no_keychain():
        raise KeychainUnavailable("test: keyring not installed")

    monkeypatch.setattr(pandora_keychain, "os_keyring", _no_keychain)
    # Also block the explicit Windows-backend probe: under a clean
    # PYTHONPATH the real backend works, and a test must never write to it.
    monkeypatch.setattr(pandora_keychain, "_explicit_windows_backend", lambda: None)
    monkeypatch.setattr(pandora_keychain, "_EXPLICIT_BACKEND", None)
    return writer


def test_save_credentials_never_writes_the_env(env_writer):
    """The plugin must not write (or scrub) .env — plaintext is the user's job."""
    with pytest.raises(pandora_auth.PandoraAuthError):
        pandora_auth.save_credentials("me@example.com", "pw")
    assert env_writer.saved == {}
    assert env_writer.removed == []


def test_save_credentials_stores_nothing_without_a_password(env_writer):
    assert pandora_auth.save_credentials("me@example.com", "") == "keychain"
    assert env_writer.saved == {}
    assert env_writer.removed == []


def test_secret_resolves_from_the_process_env(monkeypatch):
    # Single-profile execution: get_secret falls through to os.environ.
    monkeypatch.setenv("PANDORA_PASSWORD", "pw")
    assert pandora_auth._secret("PANDORA_PASSWORD") == "pw"
    monkeypatch.delenv("PANDORA_PASSWORD", raising=False)


def test_secret_email_falls_back_to_the_session(monkeypatch):
    monkeypatch.delenv("PANDORA_EMAIL", raising=False)
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {"username": "state@example.com"})
    assert pandora_auth._secret("PANDORA_EMAIL") == "state@example.com"


def test_credential_source_env(monkeypatch):
    monkeypatch.setenv("PANDORA_PASSWORD", "pw")
    assert pandora_auth.credential_source() == "env"


def test_credential_source_none(monkeypatch):
    monkeypatch.delenv("PANDORA_PASSWORD", raising=False)
    monkeypatch.delenv("PANDORA_EMAIL", raising=False)
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {})
    # Never consult a real keychain entry on the dev machine.
    monkeypatch.setattr(pandora_auth, "_keychain_password", lambda email: "")
    assert pandora_auth.credential_source() == "none"
