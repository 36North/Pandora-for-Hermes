"""OS-keychain credential storage: write/read/delete, fallbacks, secret source."""

from __future__ import annotations

from pathlib import Path

import pytest

from pandora import pandora_auth, pandora_keychain
from pandora.pandora_keychain_source import PandoraKeychainSource


class FakeKeyring:
    """In-memory stand-in for the OS backend (same three-method surface)."""

    def __init__(self):
        self.entries: dict[tuple[str, str], str] = {}

    def set_password(self, service, account, password):
        self.entries[(service, account)] = password

    def get_password(self, service, account):
        return self.entries.get((service, account))

    def delete_password(self, service, account):
        if (service, account) not in self.entries:
            # keyring raises PasswordDeleteError (a RuntimeError) for missing entries
            raise RuntimeError("no such entry")
        del self.entries[(service, account)]


class WriteOnlyKeyring(FakeKeyring):
    """Accepts writes it cannot return — the store must reject it (core rule)."""

    def get_password(self, service, account):
        return None


class _Writer:
    def __init__(self):
        self.saved: dict[str, str] = {}
        self.removed: list[str] = []

    def save(self, name, value):
        self.saved[name] = value

    def remove(self, name):
        self.removed.append(name)


def _no_keychain():
    from agent.vault_keychain import KeychainUnavailable

    raise KeychainUnavailable("test: keyring not installed")


@pytest.fixture(autouse=True)
def _no_explicit_backend(monkeypatch):
    """Never let the real Windows backend be probed during tests."""
    monkeypatch.setattr(pandora_keychain, "_explicit_windows_backend", lambda: None)
    monkeypatch.setattr(pandora_keychain, "_EXPLICIT_BACKEND", None)


@pytest.fixture
def fake_keyring(monkeypatch):
    backend = FakeKeyring()
    monkeypatch.setattr(pandora_keychain, "os_keyring", lambda: backend)
    return backend


@pytest.fixture
def env_writer(monkeypatch):
    import hermes_cli.config as config

    writer = _Writer()
    monkeypatch.setattr(config, "save_env_value", writer.save)
    monkeypatch.setattr(config, "remove_env_value", writer.remove)
    return writer


def _unavailable(monkeypatch):
    monkeypatch.setattr(pandora_keychain, "os_keyring", _no_keychain)


# ── storage primitives ──────────────────────────────────────────────────────

def test_store_fetch_delete_round_trip(fake_keyring):
    assert pandora_keychain.store_password("Me@Example.com", "pw") is True
    assert ("Hermes pandora", "me@example.com") in fake_keyring.entries
    assert pandora_keychain.fetch_password("me@example.com") == "pw"
    assert pandora_keychain.delete_password("me@example.com") is True
    assert pandora_keychain.fetch_password("me@example.com") == ""
    # deleting twice is fine (idempotent)
    assert pandora_keychain.delete_password("me@example.com") is True


def test_store_rejects_a_write_only_backend(monkeypatch):
    monkeypatch.setattr(pandora_keychain, "os_keyring", lambda: WriteOnlyKeyring())
    assert pandora_keychain.store_password("me@example.com", "pw") is False


def test_store_and_fetch_degrade_when_the_keychain_is_unreachable(monkeypatch):
    _unavailable(monkeypatch)
    assert pandora_keychain.store_password("me@example.com", "pw") is False
    assert pandora_keychain.fetch_password("me@example.com") == ""
    assert pandora_keychain.delete_password("me@example.com") is False


def test_backend_falls_back_to_the_explicit_windows_backend(monkeypatch, env_writer):
    """keyring auto-selection can land on `fail` (broken cffi chain); the
    explicit backend keeps the password in the OS store instead of .env."""
    backend = FakeKeyring()
    monkeypatch.setattr(pandora_keychain, "os_keyring", _no_keychain)
    monkeypatch.setattr(pandora_keychain, "_explicit_windows_backend", lambda: backend)
    assert pandora_auth.save_credentials("me@example.com", "pw") == "keychain"
    assert backend.entries[("Hermes pandora", "me@example.com")] == "pw"


def test_entry_account_normalization():
    assert pandora_keychain.entry_account("Me@Example.COM ") == "me@example.com"
    assert pandora_keychain.entry_account("") == "default"


# ── save_credentials targets ────────────────────────────────────────────────

def test_save_credentials_auto_prefers_the_keychain_and_scrubs_env(fake_keyring, env_writer):
    assert pandora_auth.save_credentials("me@example.com", "pw") == "keychain"
    assert fake_keyring.entries[("Hermes pandora", "me@example.com")] == "pw"
    assert env_writer.saved == {}
    assert env_writer.removed == ["PANDORA_PASSWORD", "PANDORA_EMAIL"]


def test_save_credentials_auto_refuses_instead_of_writing_plaintext(monkeypatch, env_writer):
    """The default must never degrade to a plaintext .env password."""
    _unavailable(monkeypatch)
    with pytest.raises(pandora_auth.PandoraAuthError) as err:
        pandora_auth.save_credentials("me@example.com", "pw")
    assert err.value.code == "pandora_keychain_unavailable"
    assert "NOT stored" in str(err.value)
    assert "--save-to env" in str(err.value)
    assert env_writer.saved == {}


def test_save_credentials_keychain_only_raises_when_unreachable(monkeypatch):
    _unavailable(monkeypatch)
    with pytest.raises(pandora_auth.PandoraAuthError) as err:
        pandora_auth.save_credentials("me@example.com", "pw", save_to="keychain")
    assert err.value.code == "pandora_keychain_unavailable"


def test_save_credentials_env_only_never_touches_the_keychain(fake_keyring, env_writer):
    assert pandora_auth.save_credentials("me@example.com", "pw", save_to="env") == "env"
    assert fake_keyring.entries == {}
    assert env_writer.saved == {"PANDORA_EMAIL": "me@example.com", "PANDORA_PASSWORD": "pw"}


def test_save_credentials_rejects_an_unknown_target(env_writer):
    with pytest.raises(pandora_auth.PandoraAuthError) as err:
        pandora_auth.save_credentials("me@example.com", "pw", save_to="cloud")
    assert err.value.code == "pandora_bad_save_target"


# ── secret source + status + logout ─────────────────────────────────────────

def test_source_yields_the_password_for_the_env_email(fake_keyring, monkeypatch):
    pandora_keychain.store_password("me@example.com", "pw")
    monkeypatch.setenv("PANDORA_EMAIL", "me@example.com")
    result = PandoraKeychainSource().fetch({}, Path("."))
    assert result.secrets == {"PANDORA_PASSWORD": "pw"}
    assert result.error is None


def test_source_falls_back_to_the_state_username(fake_keyring, monkeypatch):
    pandora_keychain.store_password("state@example.com", "pw")
    monkeypatch.delenv("PANDORA_EMAIL", raising=False)
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {"username": "state@example.com"})
    assert PandoraKeychainSource().fetch({}, Path(".")).secrets == {"PANDORA_PASSWORD": "pw"}


def test_source_is_silent_without_an_entry(fake_keyring, monkeypatch):
    monkeypatch.setenv("PANDORA_EMAIL", "me@example.com")
    assert PandoraKeychainSource().fetch({}, Path(".")).secrets == {}


def test_source_never_raises_when_the_keychain_breaks(monkeypatch):
    monkeypatch.setattr(pandora_keychain, "os_keyring", _no_keychain)
    monkeypatch.setenv("PANDORA_EMAIL", "me@example.com")
    result = PandoraKeychainSource().fetch({}, Path("."))
    assert result.secrets == {} and result.error is None


def test_source_enabled_without_any_config_section():
    assert PandoraKeychainSource().is_enabled({}) is True


def test_credential_source_reports_keychain(monkeypatch):
    import agent.secret_scope as scope

    monkeypatch.setattr(scope, "get_secret", lambda name: "pw")
    monkeypatch.setattr(scope, "secret_source_label", lambda name: " (from OS keychain (Hermes pandora entry))")
    assert pandora_auth.credential_source() == "keychain"


def test_secret_password_falls_back_to_the_keychain(fake_keyring, monkeypatch):
    """Scope miss (no `secrets:` block -> source never applied) -> direct read.

    Hermes only applies plugin-registered secret sources for profiles that
    declare a `secrets:` section; without the fallback the keychain password
    would be invisible on a zero-config profile.
    """
    import agent.secret_scope as scope

    pandora_keychain.store_password("me@example.com", "kp")
    monkeypatch.setattr(scope, "get_secret", lambda name: None)
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {"username": "me@example.com"})
    assert pandora_auth._secret("PANDORA_PASSWORD") == "kp"
    assert pandora_auth.credential_source() == "keychain"


def test_scope_password_beats_the_keychain(fake_keyring, monkeypatch):
    import agent.secret_scope as scope

    pandora_keychain.store_password("me@example.com", "kp")
    monkeypatch.setattr(scope, "get_secret", lambda name: "env-pw" if name == "PANDORA_PASSWORD" else None)
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {"username": "me@example.com"})
    assert pandora_auth._secret("PANDORA_PASSWORD") == "env-pw"
    assert pandora_auth.credential_source() == "env"


def test_logout_deletes_the_keychain_entry(fake_keyring, monkeypatch):
    pandora_keychain.store_password("me@example.com", "pw")
    monkeypatch.setattr(pandora_auth, "load_state", lambda: {"username": "me@example.com"})
    monkeypatch.setattr(pandora_auth, "clear_state", lambda: None)
    monkeypatch.setattr(pandora_auth, "forget_credentials", lambda **kw: None)
    pandora_auth.logout()
    assert fake_keyring.entries == {}
