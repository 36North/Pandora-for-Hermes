"""Pandora authentication: session store, passwordless re-mint, re-login.

Pandora has no public developer OAuth for listeners, so this plugin logs in the
same way the pandora.com web player does:

1. ``GET /`` to obtain the ``csrftoken`` cookie (sent afterwards as
   ``X-CsrfToken``);
2. ``POST /api/v1/auth/login`` with ``{username, password, redirectPath}``.

The response carries the listener auth token at
``entities.listeners[<listenerId>].authToken`` (sent afterwards as
``X-AuthToken``). The legacy ``/api/v1/listener/emailPassword`` endpoint is
DEAD (always returns ``200 {}`` with no session) — do not use it.

Session renewal is **passwordless** — exactly what the web app does. The
SPA's cached token (localStorage ``loginAuthToken``) is short-lived; when
it expires the SPA re-auths with ``CACHED_LOGIN``: the same
``/api/v1/auth/login`` call **without a password**, carrying the stored
token in ``X-AuthToken`` and the long-lived ``lithiumSSO:pandora.prod``
SSO cookie (~1 year, re-stamped by Pandora on each visit). The web app's
real persistence is that cookie, not the localStorage token. The plugin
mirrors the call in ``remint_session()``; ``relogin()`` tries it first,
then stored email/password, then asks for a fresh ``hermes pandora
capture``. The SSO cookie is not HttpOnly, so the capture snippet can read
it from ``document.cookie``; manual copies go through
``hermes pandora import-session --cookie NAME=VALUE``. A token-only
install (no stored password) therefore needs no password at all — only a
~yearly re-capture at most.

PerimeterX: Pandora fronts ``/api/v1/auth/login`` with PerimeterX bot
detection. Headless attempts usually get through, but when they do not the
API answers 403 (``errorCode 1215 s2s_high_score``) — for both password
logins and re-mints. The fallback is a one-time sign-in in the user's real
browser:

- ``hermes pandora capture`` starts a loopback listener (127.0.0.1:18642) and
  prints a browser-console snippet; the signed-in browser POSTs the token +
  csrftoken + cookies, and the plugin stores them; or
- ``hermes pandora import-session --token ... --csrf ... [--cookie ...]``
  stores values copied from devtools (Application → Local Storage, the
  ``loginAuthToken`` state key; Application → Network → Cookies).

Credentials flow ONLY through Hermes's secret scope
(``agent.secret_scope.get_secret``): the active profile's ``.env``, any
external secret source the user has configured, or the managed env layer
(``$HERMES_MANAGED_DIR/.env``, ``/etc/hermes``) for all-profiles use. The
plugin keeps no credential store of its own and never reads another
profile's files. ``hermes pandora login`` persists the values into the
ACTIVE profile's scope via ``hermes_cli.config.save_env_value`` (Hermes's
own ``.env`` writer, which also refreshes the scope cache); a value placed
in the managed layer instead is visible to every profile, so one login
serves all of them. With a captured SSO cookie the password is optional:
renewals succeed without it.

Session state (token, SSO + PerimeterX cookie jar, device id) lives in the
ACTIVE profile's ``auth.json`` under ``providers.pandora`` (same convention
as the official Spotify plugin). Because credentials resolve from the
profile's scope, a profile with no stored session self-heals on first use:
the next call re-auths automatically (passwordless re-mint while the SSO
cookie is alive, otherwise from stored credentials — Pandora's
``inactivityTimeout`` is 14400 s = 4 h for a plain token).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

PROVIDER = "pandora"
DEFAULT_BASE_URL = "https://www.pandora.com"
LOGIN_PATH = "/api/v1/auth/login"
# The web app's long-lived SSO session cookie (~1 year, re-stamped per visit).
# The passwordless CACHED_LOGIN re-mint is validated against it. Not HttpOnly,
# so the capture snippet can read it from document.cookie; Chrome's cookie
# store percent-encodes the ':' (lithiumSSO%3Apandora.prod) but the wire name
# is the literal one below.
SSO_COOKIE_NAME = "lithiumSSO:pandora.prod"
SIGNIN_URL = "https://www.pandora.com/account/sign-in"
SIGNUP_URL = "https://www.pandora.com/account/register"
DOCS_URL = "https://github.com/36North/Pandora-for-Hermes"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)

# Loopback capture listener used by the browser-console fallback.
CAPTURE_HOST = "127.0.0.1"
CAPTURE_PORT = 18642
CAPTURE_PATH = "/capture"
CAPTURE_CONSOLE_SNIPPET = """\
(async () => {
  // Hermes Pandora plugin: send your Pandora session to the local capture
  // listener. Run in the browser console on a SIGNED-IN pandora.com tab.
  let token = "", username = "", fromStore = false;
  // Fast path: the SPA's own cached token, if it happens to be there.
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    try {
      const value = JSON.parse(localStorage.getItem(key) || "null");
      const state = value && typeof value === "object" ? (value.state || value) : null;
      if (state && typeof state.loginAuthToken === "string" && state.loginAuthToken) {
        token = state.loginAuthToken;
        username = state.username || "";
        fromStore = true;
        break;
      }
    } catch (e) { /* keep scanning */ }
  }
  // Fallback: ask the server directly, same-origin, exactly like the web
  // app's own bootstrap. The SPA's localStorage token is short-lived and can
  // be absent even while the SSO cookie keeps you signed in — the SSO cookie
  // is what makes this call return the account token instead of a guest one.
  if (!token) {
    try {
      const res = await fetch("/api/v1/auth/anonymousLogin", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" }, body: "{}"
      });
      if (res.status === 200) {
        const j = await res.json().catch(() => null);
        if (j && typeof j.authToken === "string" && j.authToken) token = j.authToken;
      }
    } catch (e) { /* no token — reported below */ }
  }
  if (!token) {
    alert("No Pandora session token found. Make sure pandora.com is showing signed-in in THIS browser (reload once, wait a few seconds, re-run). If you are signed in a different browser, run this snippet there instead.");
    return;
  }
  const csrf = ((document.cookie.match(/csrftoken=([^;]+)/) || [])[1]) || "";
  // Every JS-readable cookie — in particular lithiumSSO:pandora.prod (the
  // long-lived SSO session cookie, not HttpOnly) that makes future renewals
  // passwordless, plus the PerimeterX/anti-bot cookies.
  const cookies = {};
  for (const part of document.cookie.split(";")) {
    const p = part.trim();
    const i = p.indexOf("=");
    if (i > 0) {
      try { cookies[decodeURIComponent(p.slice(0, i))] = decodeURIComponent(p.slice(i + 1)); } catch (e) { }
    }
  }
  // A token minted here must be PROVEN to be the account: Pandora hands
  // anonymous visitors a fully working guest listener, so a zero-station
  // result means this browser is not signed in.
  if (!fromStore) {
    let stations = -1;
    try {
      const st = await fetch("/api/v1/station/getStations", {
        method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json",
                   "X-AuthToken": token,
                   "X-CsrfToken": decodeURIComponent(csrf) },
        body: "{}"
      });
      if (st.status === 200) {
        const sj = await st.json().catch(() => null);
        if (sj) stations = (typeof sj.totalStations === "number") ? sj.totalStations
                         : (Array.isArray(sj.stations) ? sj.stations.length : -1);
      }
    } catch (e) { }
    if (stations === 0) {
      alert("This browser is NOT signed in to pandora.com (the server answered with a guest session: zero stations). Run this snippet in the browser where pandora.com shows your account.");
      return;
    }
  }
  fetch("http://127.0.0.1:__PORT__/capture", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auth_token: token, csrf_token: decodeURIComponent(csrf), username: username, cookies: cookies }),
  })
    .then((r) => r.text())
    .then((t) => alert("Session sent to Hermes: " + t))
    .catch((e) => alert("Could not reach the Hermes capture listener (is `hermes pandora capture` running?): " + e));
})();
"""


class PandoraAuthError(RuntimeError):
    """Authentication failed in a way the caller should surface."""

    def __init__(self, message: str, *, code: str = "pandora_auth_error",
                 relogin_required: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.relogin_required = relogin_required


class PandoraAuthRequiredError(PandoraAuthError):
    """No usable session — the user must run ``hermes pandora login``."""


def capture_snippet(port: int = CAPTURE_PORT) -> str:
    """Browser-console snippet wired to the given capture listener port."""
    return CAPTURE_CONSOLE_SNIPPET.replace("__PORT__", str(port))


# ── settings ────────────────────────────────────────────────────────────────

def _secret(name: str, default: str = "") -> str:
    """Resolve a credential through Hermes's profile secret scope.

    ``get_secret`` reads the ACTIVE profile's scope only (its ``.env``, any
    external secret source, and the managed env layer) and never another
    profile's values. The email additionally falls back to the provider
    state's ``username`` (non-secret metadata).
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
    return default


def credential_source() -> str:
    """Where the saved password resolves from — never the value itself.

    ``keychain`` = the OS keychain entry written by ``pandora login``;
    ``env`` = the profile's ``.env`` / process environment, a
    ``(from <source>)`` suffix names an external secret source; ``none`` =
    nothing resolvable.
    """
    if not _secret("PANDORA_PASSWORD"):
        return "none"
    try:
        from agent.secret_scope import secret_source_label

        label = secret_source_label("PANDORA_PASSWORD") or ""
    except Exception:
        label = ""
    if "pandora_keychain" in label:
        return "keychain"
    return "env" + label


def base_url() -> str:
    return (_secret("PANDORA_API_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")


def save_credentials(email: str, password: str, *, save_to: str = "auto") -> str:
    """Persist credentials: the OS keychain when reachable, else this profile's ``.env``.

    ``save_to`` decides where:

    * ``auto`` (default) — the OS keychain (Windows Credential Manager /
      macOS Keychain / Secret Service) via the optional ``keyring`` package;
      falls back to the profile ``.env`` when the keychain is unreachable.
    * ``keychain`` — keychain only; raises :class:`PandoraAuthError` when the
      keychain is unreachable.
    * ``env`` — the profile ``.env`` file only (the pre-keychain behavior).

    A successful keychain write removes the plaintext ``.env`` lines, so the
    password lives in exactly one place (PLAN.md §10). Returns ``"keychain"``
    or ``"env"``. ``hermes_cli.config.save_env_value`` is Hermes's own
    ``.env`` writer (it refreshes the secret-scope cache), so ``.env`` values
    land exactly where ``get_secret`` reads them; this function never touches
    another profile.
    """
    mode = (save_to or "auto").strip().lower()
    if mode not in {"auto", "keychain", "env"}:
        raise PandoraAuthError(
            f"Unknown save target {save_to!r}; use auto, keychain or env.",
            code="pandora_bad_save_target")
    if mode in {"auto", "keychain"} and email and password:
        from . import pandora_keychain

        if pandora_keychain.store_password(email, password):
            from hermes_cli.config import remove_env_value

            remove_env_value("PANDORA_PASSWORD")
            remove_env_value("PANDORA_EMAIL")
            return "keychain"
        if mode == "keychain":
            raise PandoraAuthError(
                "The OS keychain is unreachable ("
                + pandora_keychain.available()
                + "), so the password was not stored. Install the keychain "
                "extra (`keyring`) or use `--save-to env`.",
                code="pandora_keychain_unavailable")
    from hermes_cli.config import save_env_value

    if email:
        save_env_value("PANDORA_EMAIL", email)
    if password:
        save_env_value("PANDORA_PASSWORD", password)
    return "env"


def keychain_entry(email: str) -> str:
    """Human description of the OS keychain entry for *email* (never the value)."""
    from . import pandora_keychain

    return f"{pandora_keychain.SERVICE} / {pandora_keychain.entry_account(email)}"


def forget_credentials(*, keep_email: bool = True) -> None:
    from hermes_cli.config import remove_env_value

    if not keep_email:
        remove_env_value("PANDORA_EMAIL")
    remove_env_value("PANDORA_PASSWORD")


# ── state (auth.json: providers.pandora) ────────────────────────────────────

def load_state() -> dict[str, Any]:
    from hermes_cli.auth import get_provider_auth_state
    return dict(get_provider_auth_state(PROVIDER) or {})


def save_state(state: dict[str, Any]) -> None:
    # No public provider-state writer exists; this is the same seam the official
    # Spotify plugin uses. The transaction yields the store the state was read
    # from (profile, or the global-root fallback) and the write keeps
    # active_provider untouched.
    from hermes_cli.auth import _provider_state_transaction, _save_provider_state_to_source

    with _provider_state_transaction(PROVIDER) as (auth_store, _current, source_path):
        _save_provider_state_to_source(auth_store, PROVIDER, state, source_path)


def clear_state() -> None:
    from hermes_cli.auth import clear_provider_auth
    clear_provider_auth(PROVIDER)


def device_uuid() -> str:
    """Stable per-profile device id. Pandora scopes playback state to devices."""
    state = load_state()
    existing = str(state.get("device_uuid") or "").strip()
    if existing:
        return existing
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"hermes-pandora:{_install_id()}"))


def _install_id() -> str:
    from hermes_constants import get_hermes_home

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
        "sso_cookie": bool((state.get("cookies") or {}).get(SSO_COOKIE_NAME)),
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


def _perimeterx_fallback() -> str:
    return (
        "Pandora's bot protection (PerimeterX) blocked this login attempt (HTTP 403). "
        f"Sign in once in your real browser at {SIGNIN_URL}, then either: "
        "(1) run `hermes pandora capture` and execute the browser-console snippet it "
        "prints (F12 → Console on the signed-in pandora.com tab), or "
        "(2) copy the session token from devtools (Application → Local Storage → the "
        "`loginAuthToken` state key) and run `hermes pandora import-session "
        "--token <token> --csrf <csrftoken cookie>`."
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
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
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
        raise PandoraAuthError(_perimeterx_fallback(), code="pandora_login_http_403",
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
            f"The sign-in may need a browser instead — see {SIGNIN_URL}",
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


def remint_session(state: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    """Passwordless session re-mint — the web app's own CACHED_LOGIN flow.

    Mirrors what pandora.com does when its cached ``loginAuthToken`` has
    expired: ``POST /api/v1/auth/login`` with **no password** — the stored
    token goes in ``X-AuthToken`` and the long-lived
    ``lithiumSSO:pandora.prod`` SSO cookie (stored alongside the token by
    ``capture`` / ``import-session``) is what the server validates against.
    On success the state is updated with the fresh token, the rotated
    cookie jar and new timestamps, and persisted.

    Raises :class:`PandoraAuthError` when the re-mint cannot or did not
    succeed (``pandora_remint_skipped`` when the material is missing,
    ``pandora_remint_*`` otherwise) so callers can fall back to the
    password flow.
    """
    state = dict(state or {})
    token = str(state.get("auth_token") or "").strip()
    cookies = {str(k): str(v) for k, v in (state.get("cookies") or {}).items() if v}
    if not token or SSO_COOKIE_NAME not in cookies:
        raise PandoraAuthError(
            "Passwordless re-mint needs both the session token and the "
            f"{SSO_COOKIE_NAME} SSO cookie — stored by `hermes pandora capture` "
            "or `hermes pandora import-session --cookie`.",
            code="pandora_remint_skipped")
    username = str(state.get("username") or "").strip() or _secret("PANDORA_EMAIL")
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
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
            for name, value in cookies.items():
                try:
                    client.cookies.set(name, value, domain=".pandora.com")
                except Exception:
                    pass
            csrf = cookies.get("csrftoken") or str(state.get("csrf_token") or "")
            body: dict[str, str] = {"redirectPath": "/"}
            if username:
                body["username"] = username
            extra = {"X-AuthToken": token}
            if csrf:
                extra["X-CsrfToken"] = csrf
            try:
                response = client.post(url, json=body, headers=extra)
            except httpx.HTTPError as exc:
                raise PandoraAuthError(
                    f"Could not reach Pandora ({type(exc).__name__}: {exc})",
                    code="pandora_remint_network") from exc
            jar = {c.name: c.value for c in client.cookies.jar}
    except httpx.HTTPError as exc:
        raise PandoraAuthError(
            f"Could not reach Pandora ({type(exc).__name__}: {exc})",
            code="pandora_remint_network") from exc

    status_code = response.status_code
    if status_code in (400, 401, 403):
        detail = _error_message(response)
        raise PandoraAuthError(
            f"Pandora rejected the passwordless re-mint (HTTP {status_code})"
            f"{f' ({detail})' if detail else ''}.",
            code=f"pandora_remint_http_{status_code}")
    if status_code >= 400:
        raise PandoraAuthError(
            f"Pandora re-mint failed (HTTP {status_code}): {_error_message(response)}",
            code=f"pandora_remint_http_{status_code}")
    try:
        payload = response.json()
    except Exception:
        payload = None
    new_token = _extract_token(payload)
    if not new_token:
        raise PandoraAuthError(
            "Pandora re-mint returned no session token.",
            code="pandora_remint_no_token")

    now = datetime.now(timezone.utc).isoformat()
    merged = dict(cookies)
    merged.update({k: v for k, v in jar.items() if v})
    updated = dict(state)
    updated["auth_token"] = new_token
    updated["cookies"] = merged
    csrf_now = merged.get("csrftoken") or str(updated.get("csrf_token") or "")
    if csrf_now:
        updated["csrf_token"] = csrf_now
    if not str(updated.get("username") or "").strip() and username:
        updated["username"] = username
    updated["obtained_at"] = now
    updated["last_login"] = now
    save_state(updated)
    logger.info("Pandora session re-minted (passwordless) for %s",
                updated.get("username") or "unknown user")
    return updated


def relogin(*, timeout: float = 30.0) -> dict[str, Any]:
    """Renew the session without user interaction.

    Tries, in order:

    1. **Passwordless re-mint** — the same CACHED_LOGIN call the web app
       makes when its cached token expires: stored token + SSO cookie, no
       password. Works while the captured ``lithiumSSO:pandora.prod``
       cookie is alive (~1 year, refreshed by use), so token-only
       installs need no password and no re-capture for that long.
    2. **Stored email/password** from the profile's secret scope — the
       legacy path, and the only one left when no SSO cookie was captured.
    3. Nothing left → the user must run ``hermes pandora login`` or
       ``hermes pandora capture`` (capture also stores the SSO cookie,
       which makes future renewals passwordless).

    A masked/placeholder password (e.g. ``***``) is detected up front:
    re-logging in with it would just fail with a confusing "invalid
    password" error.
    """
    state = load_state()
    if state.get("auth_token") and (state.get("cookies") or {}).get(SSO_COOKIE_NAME):
        try:
            return remint_session(state, timeout=timeout)
        except PandoraAuthError as exc:
            logger.info("Pandora re-mint failed (%s); trying stored credentials", exc.code)
    email = _secret("PANDORA_EMAIL")
    password = _secret("PANDORA_PASSWORD")
    if email and password:
        if password.strip() in {"***", "REDACTED"}:
            raise PandoraAuthRequiredError(
                "Pandora session expired and the saved password is a masked placeholder "
                "(***), so it cannot be used to re-login. Run `hermes pandora login` "
                "and enter the real password when prompted.",
                code="pandora_password_placeholder", relogin_required=True)
        try:
            return login(email, password, timeout=timeout)
        except PandoraAuthError as exc:
            logger.info("Pandora password login failed (%s); no further fallback", exc.code)
    raise PandoraAuthRequiredError(
        "Pandora session expired and no saved credentials were found in this "
        "profile's secret scope. Run `hermes pandora login` here, or put "
        "PANDORA_EMAIL/PANDORA_PASSWORD in the managed env layer to cover "
        "all profiles. For a token-only setup, run `hermes pandora capture` "
        "from your signed-in browser tab (it also stores the SSO cookie that "
        "keeps future renewals passwordless).",
        code="pandora_relogin_credentials_missing", relogin_required=True)


def resolve_credentials(*, force_relogin: bool = False) -> dict[str, Any]:
    """Return usable credentials, re-logging in from saved credentials if needed."""
    state = load_state()
    if state.get("auth_token") and not force_relogin:
        if not state.get("device_uuid"):
            state["device_uuid"] = device_uuid()
            save_state(state)
        return state
    return relogin()


def import_session(token: str, csrf_token: str = "", username: str = "",
                   cookies: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store a session obtained outside the headless flow (browser fallback).

    Used by ``hermes pandora import-session`` and by the loopback capture
    listener started by ``hermes pandora capture``. ``cookies`` carries the
    extra cookies the browser sent (notably the long-lived
    ``lithiumSSO:pandora.prod`` SSO cookie, which is what makes later
    renewals passwordless); ``csrf_token`` is folded into that jar as
    ``csrftoken``.
    """
    token = (token or "").strip()
    if not token:
        raise PandoraAuthError(
            "A Pandora session token is required (auth_token).",
            code="pandora_import_no_token", relogin_required=True)
    cookie_map: dict[str, str] = {}
    for name, value in (cookies or {}).items():
        name = str(name).strip()
        value = str(value).strip()
        if name and value:
            cookie_map[name] = value
    if (csrf_token or "").strip():
        cookie_map["csrftoken"] = csrf_token.strip()
    now = datetime.now(timezone.utc).isoformat()
    state = {
        "auth_token": token,
        "csrf_token": (csrf_token or "").strip() or cookie_map.get("csrftoken", ""),
        "cookies": cookie_map,
        "username": (username or "").strip(),
        "device_uuid": device_uuid(),
        "base_url": base_url(),
        "obtained_at": now,
        "last_login": now,
        "auth_type": "browser",
    }
    save_state(state)
    logger.info("Pandora session imported (%s)", state["username"] or "unknown user")
    return state


def logout(*, clear_credentials: bool = True) -> dict[str, Any]:
    previous = load_state()
    email = str(previous.get("username") or "").strip() or _secret("PANDORA_EMAIL")
    clear_state()
    if clear_credentials:
        forget_credentials(keep_email=False)
        if email:
            # Best-effort: delete_password never raises. A locked/unreachable
            # keychain leaves the entry for the next logout or the wipe script.
            from . import pandora_keychain

            pandora_keychain.delete_password(email)
    return {"logged_out": True, "previous_username": previous.get("username") or ""}
