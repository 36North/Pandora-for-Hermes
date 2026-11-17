"""OS-keychain storage for the Pandora password (Windows / macOS / Linux).

Uses the ``keyring`` package DIRECTLY (a declared plugin dependency) — no
private Hermes wrapper. ``keyring`` auto-selects the OS-native backend:
Windows Credential Manager, macOS Keychain, or a Linux Secret Service
(SecretStorage/jeepney). On Windows keyring pulls ``pywin32-ctypes`` via its
``sys_platform == "win32"`` marker, so a store install with ``--yes-deps``
gets a working keychain with nothing extra for the user to install.

The entry is service ``Hermes pandora``, account = the Pandora account
email (lowercased). It is scoped to the OS user, not to a Hermes profile,
so every profile of the same OS user resolves the same stored password.

A minimal local guard (``os_keyring`` / ``KeychainUnavailable`` /
``backend_label``) reproduces the safety rules Hermes applies to its own
vault: it refuses the ``fail``/``null`` backends keyring falls back to when
no OS store is reachable, and the plaintext/``keyrings.alt`` backends. When
the keychain is unreachable the plugin stores nothing and surfaces an
explicit error — it never writes a plaintext password (v0.5.1 policy).

Tests patch ``pandora_keychain.os_keyring`` and
``pandora_keychain._explicit_windows_backend`` (autouse fixtures) so the
real Credential Manager is never touched.
"""

from __future__ import annotations

import logging
import sys

import keyring
import keyring.core

logger = logging.getLogger(__name__)

SERVICE = "Hermes pandora"

# Memoized explicit Windows backend (reset to None by the test fixtures).
_EXPLICIT_BACKEND = None


class KeychainUnavailable(RuntimeError):
    """The OS keychain is missing, locked, or has no usable backend."""


def _is_unusable(backend) -> bool:
    cls = type(backend)
    if cls.__module__.startswith("keyrings.alt"):
        return True
    return cls.__name__ in {"Keyring", "NullKeyring"} or cls.__module__ == "keyring.backends.fail"


def os_keyring():
    """The OS-native keyring backend, or raise :class:`KeychainUnavailable`.

    Mirrors Hermes' vault guard: refuse the fail/null fallbacks keyring
    selects when no OS store is reachable, and the plaintext ``keyrings.alt``
    backends. ``keyring.get_keyring()`` returns the active backend (possibly
    a chainer); its usable inner backend is what matters.
    """
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        raise KeychainUnavailable(f"keyring import/init failed: {exc}") from exc
    inner = getattr(backend, "_keyring", backend)
    if _is_unusable(inner):
        raise KeychainUnavailable(
            f"no OS keychain backend (got {type(inner).__module__}.{type(inner).__name__})")
    return backend


def backend_label() -> str:
    """Human-readable name of the active keyring backend (for status/diagnostics)."""
    try:
        backend = keyring.get_keyring()
    except Exception as exc:
        return f"unavailable: {exc}"
    inner = getattr(backend, "_keyring", backend)
    return f"{type(inner).__module__}.{type(inner).__name__}"


def entry_account(email: str) -> str:
    """Keychain account name for an email (stable, lowercase)."""
    return (email or "").strip().lower() or "default"


def _explicit_windows_backend():
    """Force the Windows Credential Manager backend and verify it round-trips.

    keyring's auto-selection can land on the ``fail`` backend when a backend
    import fails (e.g. a stray ``PYTHONPATH`` shadows ``cffi`` and breaks
    ``pywin32-ctypes``). Selecting ``WinVaultKeyring`` explicitly and probing
    a write/read/delete recovers the real store when it is actually usable.
    Returns the backend, or ``None`` when it cannot be made to work.
    """
    global _EXPLICIT_BACKEND
    if _EXPLICIT_BACKEND is not None:
        return _EXPLICIT_BACKEND
    if sys.platform != "win32":
        return None
    try:
        from keyring.backends.Windows import WinVaultKeyring

        backend = WinVaultKeyring()
        probe_service, probe_account = SERVICE, "__hermes_pandora_probe__"
        backend.set_password(probe_service, probe_account, "probe")
        ok = backend.get_password(probe_service, probe_account) == "probe"
        backend.delete_password(probe_service, probe_account)
        if ok:
            keyring.core.set_keyring(backend)
            _EXPLICIT_BACKEND = backend
            return backend
    except Exception as exc:
        logger.debug("explicit Windows keyring backend unavailable: %s", exc)
    return None


def _backend():
    try:
        return os_keyring()
    except KeychainUnavailable:
        backend = _explicit_windows_backend()
        if backend is not None:
            return backend
        raise


def available() -> str:
    """Describe the keychain for status output (never raises)."""
    try:
        _backend()
        return backend_label()
    except KeychainUnavailable as exc:
        return f"unavailable: {exc}"
    except Exception as exc:
        return f"unavailable: {exc}"


def store_password(email: str, password: str) -> bool:
    """Write the password to the OS keychain. Returns True on success.

    Raises :class:`KeychainUnavailable` when no usable backend exists; other
    errors (locked store, permission) propagate so the caller can fall back.
    """
    if not password:
        return False
    try:
        backend = _backend()
    except KeychainUnavailable:
        return False
    account = entry_account(email)
    backend.set_password(SERVICE, account, password)
    # Core rule: a backend that accepts writes it cannot return is unusable —
    # reject it (and clean up the orphaned write) rather than report success.
    if backend.get_password(SERVICE, account) != password:
        try:
            backend.delete_password(SERVICE, account)
        except Exception:
            pass
        return False
    return True


def fetch_password(email: str) -> str:
    """Read the password from the OS keychain; ``""`` when absent/unreachable."""
    try:
        backend = _backend()
        return backend.get_password(SERVICE, entry_account(email)) or ""
    except Exception:
        return ""


def delete_password(email: str) -> bool:
    """Remove the keychain entry. Best-effort; returns True if deleted."""
    try:
        backend = _backend()
        account = entry_account(email)
        # Already absent → idempotent success (keyring raises on missing entries).
        if backend.get_password(SERVICE, account) is None:
            return True
        backend.delete_password(SERVICE, account)
        return True
    except Exception:
        return False
