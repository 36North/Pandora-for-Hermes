"""Pandora authentication: session store, login, re-login.

Pandora has no public developer OAuth for listeners, so this plugin logs in
the same way the pandora.com web player does:

1. ``GET /`` to obtain the ``csrftoken`` cookie (sent afterwards as
   ``X-CsrfToken``);
2. ``POST /api/v1/auth/login`` with ``{username, password, redirectPath}``.

The response carries the listener auth token at
``entities.listeners[<listenerId>].authToken`` (sent afterwards as
``X-AuthToken``). The legacy ``/api/v1/listener/emailPassword`` endpoint is
DEAD (always returns ``200 {}`` with no session) — do not use it.

The API token is short-lived (Pandora's ``inactivityTimeout`` is 14400 s =
4 h of idle), so the plugin keeps the account's email/password and re-logs
in transparently whenever a 401 hits: ``relogin()`` resolves the password
from the OS keychain entry (or from a ``PANDORA_PASSWORD`` the user set
themselves, through Hermes's secret scope). ``hermes pandora login`` stores
the password in the **OS keychain** — Windows Credential Manager, macOS
Keychain, or a Linux Secret Service (entry ``Hermes pandora`` / account
email, shared by every profile of the OS user) — via the ``keyring``
package that ships with the plugin. There is **no plaintext fallback**: the
plugin never writes ``.env``. When the keychain is unreachable the password
is NOT stored at all (the session still works until the token lapses); a
user who wants a plaintext copy sets ``PANDORA_PASSWORD`` themselves.

PerimeterX: Pandora fronts ``/api/v1/auth/login`` with PerimeterX bot
detection. Scripted attempts usually get through, but when they do not the
API answers 403 (``errorCode 1215 s2s_high_score``). The plugin signs in
only with the user's own credentials and does NOT bypass bot protection —
it does not copy or replay a browser's PerimeterX cookies. On a 403 the
error tells the user to wait and retry ``hermes pandora login``, or use the
official Pandora app.

Credentials flow through Hermes's secret scope
(``agent.secret_scope.get_secret``): the keychain secret source registered
by the plugin, a ``PANDORA_PASSWORD`` the user set in the active profile's
``.env`` / managed env layer / external secret source — with a direct
OS-keychain read as the password's fallback when the scope has nothing
(Hermes only APPLIES plugin-registered sources for profiles that declare a
``secrets:`` block; the plugin must work with zero config). The plugin only
READS these values; it never writes them and never reads another profile's
files.

Session state (token, cookie jar, device id) lives in the plugin's OWN data
directory — ``plugins.plugin_storage.plugin_data_dir("pandora") /
session.json`` (mode 0600) — never in Hermes' ``auth.json`` and never through
a private Hermes auth API. Because credentials resolve from the profile's
scope, a profile with no saved session self-heals on first use: the next
call re-auths automatically from the stored password.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from hermes_constants import get_hermes_home
from plugins.plugin_storage import plugin_data_dir

logger = logging.getLogger(__name__)

PROVIDER = "pandora"
DEFAULT_BASE_URL = "https://www.pandora.com"
LOGIN_PATH = "/api/v1/auth/login"
SIGNIN_URL = "https://www.pandora.com/account/sign-in"
SIGNUP_URL = "https://www.pandora.com/account/register"
DOCS_URL = "https://github.com/36North/Pandora-for-Hermes"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)


class PandoraAuthError(RuntimeError):
    """Authentication failed in a way the caller should surface."""

    def __init__(self, message: str, *, code: str = "pandora_auth_error",
                 relogin_required: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.relogin_required = relogin_required


class PandoraAuthRequiredError(PandoraAuthError):
    """No usable session — the user must run ``hermes pandora login``."""


# ── settings ────────────────────────────────────────────────────────────────

def _keychain_password(email: str) -> str:
    """The OS-keychain entry's password for ``email`` (``""`` when absent)."""
    try:
        from . import pandora_keychain

        return pandora_keychain.fetch_password(email) if email else ""
    except Exception:
        return ""


def _secret(name: str, default: str = "") -> str:
    """Resolve a credential through Hermes's profile secret scope, then the OS keychain.

    ``get_secret`` reads the ACTIVE profile's scope only (a ``PANDORA_*``
    value the user set in its ``.env``, any external secret source, and the
    managed env layer) and never another profile's values. The email
    additionally falls back to the session's ``username`` (non-secret
    metadata). The plugin only READS these values — it never writes them.

    The password additionally falls back to a direct OS-keychain read:
    Hermes only *applies* plugin-registered secret sources for a profile
    whose ``config.yaml`` declares a ``secrets:`` section
    (``env_loader._apply_external_secret_sources`` / the routed hydrate path
    both return early on an empty block), and a store plugin must not
    require users to edit config. The scope still wins whenever it supplies
    a value, so a user-set ``.env`` / external source behaves exactly as
    before.
    """
    try:
        from agent.secret_scope import get_secret

        value = get_secret(name)
    except Exception:
        value = None
    if value:
        return str(value).strip()
    if name == "PANDORA_EMAIL":
        value = load_state().get("username")
        if value:
            return str(value).strip()
    elif name == "PANDORA_PASSWORD":
        value = _keychain_password(_secret("PANDORA_EMAIL"))
        if value:
            return value.strip()
    return default


def credential_source() -> str:
    """Where the saved password resolves from — never the value itself.

    ``keychain`` = the OS keychain entry written by ``pandora login``;
    ``env`` = a ``PANDORA_PASSWORD`` the user set in the profile's ``.env`` /
    process environment, a ``(from <source>)`` suffix names an external
    secret source; ``none`` = nothing resolvable.
    """
    try:
        from agent.secret_scope import get_secret, secret_source_label

        scope_value = get_secret("PANDORA_PASSWORD")
        label = (secret_source_label("PANDORA_PASSWORD") or "") if scope_value else ""
    except Exception:
        scope_value, label = None, ""
    if scope_value:
        if "keychain" in label.lower():
            return "keychain"
        return "env" + label
    # Scope miss: _secret()'s direct keychain fallback is the source.
    if _keychain_password(_secret("PANDORA_EMAIL")):
        return "keychain"
    return "none"


def base_url() -> str:
    return (_secret("PANDORA_API_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")


def save_credentials(email: str, password: str) -> str:
    """Persist the password in the OS keychain ONLY — never write ``.env``.

    The OS keychain (Windows Credential Manager / macOS Keychain / Secret
    Service) via the plugin's ``keyring`` dependency. When the keychain is
    unreachable the password is NOT stored anywhere and
    :class:`PandoraAuthError` says so — failing the default is preferred over
    silently writing a plaintext password. A user who wants a plaintext copy
    sets ``PANDORA_PASSWORD`` themselves (Hermes reads it through its secret
    scope); the plugin never writes it. Returns ``"keychain"``.
    """
    if not (email and password):
        return "keychain"  # nothing to store
    from . import pandora_keychain

    if pandora_keychain.store_password(email, password):
        return "keychain"
    raise PandoraAuthError(
        "The OS keychain is unreachable ("
        + pandora_keychain.available()
        + "), so the password was NOT stored. The sign-in above still "
        "works until the token expires. To keep a plaintext copy yourself, "
        "set PANDORA_PASSWORD in your environment or profile .env (Hermes "
        "reads it through its secret scope); the plugin never writes "
        "plaintext passwords.",
        code="pandora_keychain_unavailable")


def keychain_entry(email: str) -> str:
    """Human description of the OS keychain entry for *email* (never the value)."""
    from . import pandora_keychain

    return f"{pandora_keychain.SERVICE} / {pandora_keychain.entry_account(email)}"


# ── state (the plugin's own data dir: session.json, never Hermes' auth.json) ─

def _session_path() -> Path:
    """``<HERMES_HOME>/plugin-data/pandora/session.json`` — plugin-owned."""
    return plugin_data_dir("pandora") / "session.json"


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(_session_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    """Atomically write the session as a 0600 file in the plugin's data dir.

    A temp file + ``os.replace`` keeps concurrent readers (the dashboard polls
    while a tool writes) from ever seeing a half-written file. No private
    Hermes auth API is involved.
    """
    path = _session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2).encode("utf-8")
    tmp = path.with_name(f".session.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    try:
        os.chmod(str(tmp), 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(path))


def clear_state() -> None:
    try:
        _session_path().unlink()
    except FileNotFoundError:
        pass


def device_uuid() -> str:
    """Stable per-profile device id. Pandora scopes playback state to devices."""
    state = load_state()
    existing = str(state.get("device_uuid") or "").strip()
    if existing:
        return existing
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"hermes-pandora:{_install_id()}"))


def _install_id() -> str:
    path = get_hermes_home() / "install_id"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    return f"{uuid.getnode():x}"


def auth_status() -> dict[str, Any]:
    state = load_state()
    token = str(state.get("auth_token") or "")
    return {
        "logged_in": bool(token),
        "username": state.get("username") or "",
        "device_uuid": state.get("device_uuid") or device_uuid(),
        "last_login": state.get("last_login") or "",
        "auth_type": str(state.get("auth_type") or ""),
        "base_url": base_url(),
        "login_command": "hermes pandora login",
    }


# ── login ───────────────────────────────────────────────────────────────────

def _find_token(payload: Any, depth: int = 0) -> str:
    """Find the auth token in whatever shape the login response uses."""
    if depth > 6:
        return ""
    if isinstance(payload, dict):
        # Direct hits first: exact/partial key names seen across Pandora API eras.
        for key in ("authToken", "auth_token", "userAuthToken", "token", "sessionToken"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for key, value in payload.items():
            if isinstance(value, str) and value.strip() and "token" in str(key).lower():
                if "csrf" not in str(key).lower() and "refresh" not in str(key).lower():
                    return value.strip()
        # Then recurse (e.g. {"listener": {"authToken": ...}}).
        for value in payload.values():
            found = _find_token(value, depth + 1)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_token(value, depth + 1)
            if found:
                return found
    return ""


def _extract_token(payload: Any) -> str:
    """Primary extraction: the web login puts the token in entities.listeners."""
    if isinstance(payload, dict):
        entities = payload.get("entities")
        if isinstance(entities, dict):
            listeners = entities.get("listeners")
            if isinstance(listeners, dict):
                for value in listeners.values():
                    if isinstance(value, dict):
                        token = str(value.get("authToken") or "").strip()
                        if token:
                            return token
    return _find_token(payload)


def _error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:
        return (response.text or "").strip()[:300]
    if isinstance(payload, dict):
        for key in ("message", "errorMessage", "error", "errorString", "detail"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and first.get("message"):
                return str(first["message"]).strip()
    return (response.text or "").strip()[:300]


def _bot_protection_message() -> str:
    return (
        "Pandora's bot protection (PerimeterX) blocked this login attempt (HTTP 403). "
        "The plugin signs in only with your own credentials and does not bypass bot "
        "protection. Wait a few minutes and run `hermes pandora login` again, or sign "
        f"in with the official Pandora app ({SIGNIN_URL})."
    )


def login(username: str, password: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """Log in via the web player's ``/api/v1/auth/login`` flow and persist the session."""
    username = (username or "").strip()
    if not username or not password:
        raise PandoraAuthError(
            "Pandora email and password are required.",
            code="pandora_credentials_missing", relogin_required=True)

    url = f"{base_url()}{LOGIN_PATH}"
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": base_url(),
        "Referer": f"{base_url()}/account/sign-in",
    }
    try:
        # follow_redirects=False: these requests carry the password and the
        # CSRF token, and httpx only strips Authorization (not custom headers
        # such as X-CsrfToken) on a cross-host redirect — never let them leave
        # Pandora's host.
        with httpx.Client(follow_redirects=False, timeout=timeout, headers=headers) as client:
            # Page load first: the csrftoken cookie is set on it.
            try:
                client.get(base_url() + "/", headers={"Accept": "text/html"})
            except httpx.HTTPError:
                pass
            cookies = {c.name: c.value for c in client.cookies.jar}
            csrf = cookies.get("csrftoken", "")
            try:
                response = client.post(
                    url,
                    json={"username": username, "password": password, "redirectPath": "/"},
                    headers={"X-CsrfToken": csrf} if csrf else None)
            except httpx.HTTPError as exc:
                raise PandoraAuthError(
                    f"Could not reach Pandora ({type(exc).__name__}: {exc})",
                    code="pandora_login_network") from exc
            cookies = {c.name: c.value for c in client.cookies.jar}
            status_code = response.status_code
            body = response
    except httpx.HTTPError as exc:
        raise PandoraAuthError(
            f"Could not reach Pandora ({type(exc).__name__}: {exc})", code="pandora_login_network"
        ) from exc

    if status_code == 403:
        raise PandoraAuthError(_bot_protection_message(), code="pandora_login_http_403",
                               relogin_required=True)
    if status_code in (400, 401):
        detail = _error_message(body)
        suffix = "" if detail.lower().startswith("invalid username") else f" ({detail})"
        raise PandoraAuthError(
            f"Pandora rejected the login: invalid email or password{suffix}.",
            code=f"pandora_login_http_{status_code}", relogin_required=True)
    if status_code == 429:
        raise PandoraAuthError(
            "Pandora rate-limited the login. Wait a minute and retry.",
            code="pandora_login_http_429", relogin_required=True)
    if status_code >= 400:
        raise PandoraAuthError(
            f"Pandora login failed (HTTP {status_code}): {_error_message(body)}",
            code=f"pandora_login_http_{status_code}", relogin_required=True)

    try:
        payload = body.json()
    except Exception:
        payload = None
    token = _extract_token(payload)

    if not token:
        detail = _error_message(body) or "no auth token in the response"
        raise PandoraAuthError(
            f"Pandora login did not return a session token ({detail}). "
            f"Wait a minute and retry `hermes pandora login` — see {SIGNIN_URL}",
            code="pandora_login_no_token", relogin_required=True)

    now = datetime.now(timezone.utc).isoformat()
    state = {
        "auth_token": token,
        "csrf_token": cookies.get("csrftoken") or _find_token(
            payload.get("csrfToken") if isinstance(payload, dict) else None),
        "cookies": cookies,
        "username": username,
        "device_uuid": device_uuid(),
        "base_url": base_url(),
        "obtained_at": now,
        "last_login": now,
        "auth_type": "password",
    }
    save_state(state)
    logger.info("Pandora login successful for %s", username)
    return state


def relogin(*, timeout: float = 30.0) -> dict[str, Any]:
    """Renew the session from credentials in the profile's secret scope (no prompt).

    Tries the stored email/password: by default the OS keychain entry
    written by ``hermes pandora login`` (Windows Credential Manager / macOS
    Keychain / Linux Secret Service, entry ``Hermes pandora`` / account
    email), or a ``PANDORA_PASSWORD`` the user set themselves in the profile
    ``.env`` / managed env layer. Sessions expire after Pandora's
    inactivityTimeout (~4 h of idle), so this runs whenever a 401 hits. A
    masked/placeholder password (e.g. ``***``) is detected up front:
    re-logging in with it would just fail with a confusing "invalid password"
    error.
    """
    email = _secret("PANDORA_EMAIL")
    password = _secret("PANDORA_PASSWORD")
    if not email or not password:
        raise PandoraAuthRequiredError(
            "Pandora session expired and no saved credentials were found in this "
            "profile's secret scope (OS keychain or a PANDORA_PASSWORD you set). "
            "Run `hermes pandora login` here — it signs in and stores the "
            "password in the OS keychain (Windows Credential Manager on "
            "Windows) — or set PANDORA_EMAIL/PANDORA_PASSWORD yourself in the "
            "managed env layer to cover all profiles.",
            code="pandora_relogin_credentials_missing", relogin_required=True)
    if password.strip() in {"***", "REDACTED"}:
        raise PandoraAuthRequiredError(
            "Pandora session expired and the saved password is a masked placeholder "
            "(***), so it cannot be used to re-login. Run `hermes pandora login` "
            "and enter the real password when prompted.",
            code="pandora_password_placeholder", relogin_required=True)
    return login(email, password, timeout=timeout)


def resolve_credentials(*, force_relogin: bool = False) -> dict[str, Any]:
    """Return usable credentials, re-logging in from saved credentials if needed."""
    state = load_state()
    if state.get("auth_token") and not force_relogin:
        if not state.get("device_uuid"):
            state["device_uuid"] = device_uuid()
            save_state(state)
        return state
    return relogin()


def logout(*, clear_credentials: bool = True) -> dict[str, Any]:
    previous = load_state()
    email = str(previous.get("username") or "").strip() or _secret("PANDORA_EMAIL")
    clear_state()
    if clear_credentials and email:
        # Best-effort: delete_password never raises. A locked/unreachable
        # keychain leaves the entry for the next logout or the wipe script.
        # The plugin never touches .env — any PANDORA_* there is the user's.
        from . import pandora_keychain

        pandora_keychain.delete_password(email)
    return {"logged_out": True, "previous_username": previous.get("username") or ""}
