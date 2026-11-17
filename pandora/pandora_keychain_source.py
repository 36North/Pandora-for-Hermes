"""Plugin-registered secret source: the OS keychain entry written by
``hermes pandora login`` (see :mod:`pandora.pandora_keychain`).

Feeding the per-profile secret scope is the whole job — every credential
resolution path (``relogin``, ``status``, ``credential_source``) then sees
the keychain password through Hermes's single resolution path, with no
keyring reads sprinkled through the plugin.

Zero user configuration by design: the source reports itself always enabled
and yields nothing until a login has written an entry for this profile's
PANDORA_EMAIL (or the stored session's username). With no entry, the scope
stays exactly as before — ``.env`` values and externally managed secrets are
unaffected.
"""

from __future__ import annotations

import os
from pathlib import Path

from agent.secret_sources.base import SECRET_SOURCE_API_VERSION, FetchResult, SecretSource


class PandoraKeychainSource(SecretSource):
    """Bulk-shaped source exposing ``PANDORA_PASSWORD`` from the OS keychain.

    ``bulk`` (not ``mapped``) because the binding is fixed by the plugin, not
    chosen by the user: one keychain entry, one destination variable. There is
    nothing for a ``secrets: pandora_keychain: {env: {...}}`` section to say.
    """

    api_version = SECRET_SOURCE_API_VERSION
    name = "pandora_keychain"
    label = "OS keychain (Hermes pandora entry)"
    shape = "bulk"

    def is_enabled(self, cfg: dict) -> bool:  # noqa: ARG002 - plugin-managed
        # Not a user-configured source: enabled whenever the plugin loads.
        # fetch() is cheap and yields nothing until an entry exists.
        return True

    def fetch(self, cfg: dict, home_path: Path) -> FetchResult:  # noqa: ARG002
        """Resolve the stored password; MUST NOT raise (base-class contract)."""
        try:
            from . import pandora_keychain

            email = (os.environ.get("PANDORA_EMAIL") or "").strip()
            if not email:
                # Installs that never wrote PANDORA_EMAIL keep the account name
                # in the session state; the keychain account is the email, so
                # resolve it the same way the rest of the plugin does.
                from .pandora_auth import load_state

                email = str((load_state() or {}).get("username") or "").strip()
            if not email:
                return FetchResult()
            password = pandora_keychain.fetch_password(email)
            if not password:
                return FetchResult()
            return FetchResult(secrets={"PANDORA_PASSWORD": password})
        except Exception as exc:  # never let a scope build die on us
            return FetchResult(error=f"pandora keychain source failed: {exc}"[:300])
