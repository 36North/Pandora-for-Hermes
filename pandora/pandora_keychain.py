"""OS-keychain password storage for the Pandora login.

``hermes pandora login`` (default ``--save-to auto``) stores the password in
the OS credential store — Windows Credential Manager, macOS Keychain, or a
Linux Secret Service — via the optional ``keyring`` package, under one entry:

    service: ``Hermes pandora``
    account: the account email (``default`` when unknown)

The entry is shared by all profiles of the same OS user (the keychain is
per-OS-user), so one login covers every profile, exactly like the managed
env layer did. When the keychain is unreachable (no ``keyring`` extra,
headless box, plaintext keyring backend) ``--save-to auto`` refuses to
store the password rather than writing plaintext; only an explicit
``--save-to env`` targets the profile ``.env`` file — see
:func:`pandora_auth.save_credentials`.

Reads happen in two ways: the registered secret source
(:mod:`pandora.pandora_keychain_source`) feeds the per-profile secret scope,
and ``pandora_auth`` reads the entry directly as a fallback — Hermes only
applies plugin-registered sources for profiles whose config declares a
``secrets:`` block, and this plugin must work with zero user config. With
no entry stored, both paths yield nothing and the ``.env`` / capture-only
flows are unaffected.

Coordinates and backend guards are inherited from Hermes core
(``agent.vault_keychain``): the same OS backend whitelist that protects the
vault key applies here (no ``fail``/``null``/plaintext backends).
"""

from __future__ import annotations

import sys

from agent.vault_keychain import KeychainUnavailable, backend_label, os_keyring

SERVICE = "Hermes pandora"

# Cached result of the explicit Windows-backend attempt (see _backend()).
_EXPLICIT_BACKEND = None


def _explicit_windows_backend():
    """Select the real Windows backend when keyring's auto-detection fails.

    keyring 25.x falls back to its ``fail`` backend when the Windows
    dependency chain cannot be imported — observed on a machine where a stray
    ``PYTHONPATH`` shadowed ``cffi``, making the pywin32-ctypes import raise.
    Core's ``os_keyring()`` correctly refuses the ``fail`` backend, so without
    this the password would silently land in ``.env``. The explicit backend is
    only handed out after a write/read/delete probe proves it works.
    """
    global _EXPLICIT_BACKEND
    if _EXPLICIT_BACKEND is not None:
        return _EXPLICIT_BACKEND
    if sys.platform != "win32":
        return None
    try:
        from keyring.backends.Windows import WinVaultKeyring
    except Exception:
        return None
    backend = WinVaultKeyring()
    probe = "__hermes_pandora_probe__"
    try:
        backend.set_password(SERVICE, probe, "probe")
        ok = backend.get_password(SERVICE, probe) == "probe"
        backend.delete_password(SERVICE, probe)
    except Exception:
        return None
    if not ok:
        return None
    try:
        import keyring.core

        keyring.core.set_keyring(backend)  # keep other in-process keyring users consistent
    except Exception:
        pass
    _EXPLICIT_BACKEND = backend
    return backend


def _backend():
    """The OS keychain backend, or raise :class:`KeychainUnavailable`."""
    try:
        return os_keyring()
    except KeychainUnavailable:
        backend = _explicit_windows_backend()
        if backend is None:
            raise
        return backend


def entry_account(email: str) -> str:
    """Keychain account for an email (``default`` when no email is known)."""
    return str(email or "").strip().lower() or "default"


def available() -> str:
    """Human status line: the backend label, or ``unavailable: <reason>``."""
    return backend_label()


def store_password(email: str, password: str) -> bool:
    """Write the entry; ``True`` on a verified write, ``False`` when the
    keychain is unreachable or refuses the write (caller uses the fallback)."""
    try:
        backend = _backend()
    except KeychainUnavailable:
        return False
    service, account = SERVICE, entry_account(email)
    try:
        backend.set_password(service, account, password)
        readback = backend.get_password(service, account)
    except Exception:
        return False
    # A store that accepts a write it cannot return is unusable (core rule).
    return readback == password


def fetch_password(email: str) -> str:
    """The stored password, or ``""`` (also when the keychain is
    unreachable or holds no entry). Never raises."""
    try:
        backend = _backend()
    except KeychainUnavailable:
        return ""
    try:
        return backend.get_password(SERVICE, entry_account(email)) or ""
    except Exception:
        return ""


def delete_password(email: str) -> bool:
    """Remove the entry (idempotent — missing entries are fine); ``True``
    once it is confirmed gone. Returns ``False`` when the keychain is
    unreachable, in which case the caller keeps retrying (logout/wipe)."""
    try:
        backend = _backend()
    except KeychainUnavailable:
        return False
    try:
        backend.delete_password(SERVICE, entry_account(email))
    except Exception:
        pass  # missing entries raise backend-specific delete errors
    try:
        return backend.get_password(SERVICE, entry_account(email)) is None
    except Exception:
        return False
