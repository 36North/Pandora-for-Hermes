"""``hermes pandora connect`` — automatic, password-free session capture.

How it works (all of it observed from pandora.com's own behaviour):

1. The user's Chrome profile is copied (Chrome 136+ refuses CDP attach to a
   running default profile, and a copy also keeps the real profile untouched).
2. A *windowed* Chrome is launched on the copy with a loopback CDP port.
   Headless is never used: Pandora's SSO exchange and PerimeterX reject
   headless fingerprints.
3. The page is navigated to pandora.com. If the copy carries a *valid*
   ``lithiumSSO:pandora.prod`` cookie the page signs itself in; the capture is
   only accepted once that is provable — the SPA's own station list comes back
   with stations, or a real ``auth/login`` completed in the page. A stale
   cookie yields an *anonymous* session (an anonymous listener with zero
   stations): the page's bootstrap will happily hand out an anonymous
   ``authToken``, which is why cookie presence is never taken as a session.
4. An instrumentation script installed before navigation records those
   responses; the token is read back over CDP. No password is typed, stored
   or transmitted, and no console snippet is needed.
5. The session (token + CSRF + cookie jar incl. the SSO cookie) is stored via
   :func:`pandora_auth.import_session`. Future token expiry is renewed
   passwordlessly from the SSO cookie.

Browser choice: the profile to copy is the one the user is actually signed
into pandora.com on — detected by scanning the installed Chromium browsers
(their cookie DBs, readable only while the browser is *not* running) for a
real account session (a ``lithiumSSO`` SSO cookie **plus** the ``at``
auth-token cookie; the guest SSO anonymous visitors receive has the former
without the latter). The OS default browser wins ties; it is the fallback
when no browser carries a session.

Failure modes are explicit: browser missing, browser running (profile locked,
copy can only reuse the last snapshot), no saved Pandora session in the
profile (the window stays open and the user signs in there — one time), or
no token before the deadline. One platform wall is diagnosed, not guessed
at: browsers from Chrome 137 onwards *app-bound-encrypt* profile cookies, so
a copied profile can never carry the sign-in — measured on Chrome 157 (2026-
11-15): a freshly taken copy with the browser fully closed still launched
signed out, every copied cookie discarded, DPAPI key identical. When that is
detected (session present in the copy, page stays signed out, browser
version >= 137) the guidance points at ``hermes pandora capture`` — a snippet
run in the user's own signed-in browser — instead of advising pointless
browser restarts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

PANDORA_HOME = "https://www.pandora.com/"
SIGN_IN_MARKER = "/account/sign-in"
DEFAULT_WAIT = 180
NAV_RETRIES = 2
PROMPT_AFTER = 15.0
POLL_INTERVAL = 1.5


class ConnectError(RuntimeError):
    """Fatal setup problem (no browser, locked profile, CDP never came up)."""


@dataclass
class ConnectResult:
    ok: bool
    reason: str = ""
    source: str = ""
    token_len: int = 0
    sso: bool = False
    jar_size: int = 0
    stations: int = -1
    elapsed: float = 0.0


# ── page instrumentation ────────────────────────────────────────────────────

INSTRUMENT_JS = r"""
(() => {
  if (window.__pdc) return;
  window.__pdc = { calls: [], token: '', source: '', accountToken: '', stations: -1 };
  const isApi = (u) => /pandora\.com\/(api|account)|\/api\/v1/i.test(String(u || ''));
  const record = (url, status, text) => {
    const u = String(url || '').split('?')[0];
    window.__pdc.calls.push({ url: u.slice(0, 120), status });
    if (status !== 200 || !text) return;
    let j = null;
    try { j = JSON.parse(text); } catch (e) { return; }
    if (!j || typeof j !== 'object') return;
    if (typeof j.authToken === 'string' && j.authToken) {
      window.__pdc.token = j.authToken;
      window.__pdc.source = 'page-' + u;
      // A token that came out of a credential login is the account's, always.
      if (/auth\/(login|deviceLogin)/i.test(u)) window.__pdc.accountToken = j.authToken;
    }
    if (/station\/getStations/i.test(u)) {
      const n = (typeof j.totalStations === 'number') ? j.totalStations
              : (Array.isArray(j.stations) ? j.stations.length : -1);
      if (n >= 0) window.__pdc.stations = n;
    }
  };
  const of = window.fetch;
  window.fetch = function() {
    const url = (typeof arguments[0] === 'string') ? arguments[0]
                : ((arguments[0] && arguments[0].url) || '');
    return of.apply(this, arguments).then(resp => {
      if (isApi(url)) {
        const c = resp.clone();
        c.text().then(t => record(url, resp.status, t)).catch(() => record(url, resp.status));
      }
      return resp;
    }).catch(e => { record(url, 0); throw e; });
  };
  const OX = window.XMLHttpRequest;
  const OOpen = OX.prototype.open, OSend = OX.prototype.send;
  OX.prototype.open = function(m, u) { this.__u = u; return OOpen.apply(this, arguments); };
  OX.prototype.send = function() {
    this.addEventListener('loadend', () => {
      try { if (isApi(this.__u)) record(this.__u, this.status, this.response); } catch (e) {}
    });
    return OSend.apply(this, arguments);
  };
})();
"""

PROBE_JS = r"""
JSON.stringify({
  url: location.href,
  onSignIn: /sign-in/.test(location.href),
  sso: document.cookie.indexOf('lithiumSSO') >= 0,
  token: (window.__pdc && window.__pdc.token) ? window.__pdc.token.length : 0,
  account: !!(window.__pdc && window.__pdc.accountToken),
  stations: (window.__pdc && typeof window.__pdc.stations === 'number') ? window.__pdc.stations : -1,
  source: (window.__pdc && window.__pdc.source) || ''
})
"""

# Runs in the page; leaves the assembled payload on window.__pd_payload and
# returns a summary (never the secret itself).
HARVEST_JS = r"""
(async () => {
  const P = window.__pdc || {};
  const stations = (typeof P.stations === 'number') ? P.stations : -1;
  let token = P.accountToken || '';
  let source = P.accountToken ? 'account-login' : '';
  if (!token && P.token && stations > 0) {
    token = P.token;
    source = P.source || 'page';
  }
  if (!token) {
    // Last resort: ask the server directly, then prove the account by its
    // station list. An anonymous listener answers with zero stations and is
    // rejected rather than stored.
    try {
      for (const m of ['POST', 'GET']) {
        const res = await fetch('/api/v1/auth/anonymousLogin', {
          method: m, credentials: 'include',
          headers: m === 'POST' ? { 'Content-Type': 'application/json' } : {}
        });
        if (res.status !== 200) continue;
        const j = await res.json().catch(() => null);
        if (!j || !j.authToken) continue;
        const csrf = ((document.cookie.match(/csrftoken=([^;]+)/) || [])[1]) || '';
        const st = await fetch('/api/v1/station/getStations', {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/json',
                     'X-AuthToken': j.authToken,
                     'X-CsrfToken': decodeURIComponent(csrf) },
          body: '{}'
        }).catch(() => null);
        let n = -1;
        if (st && st.status === 200) {
          const sj = await st.json().catch(() => null);
          if (sj) n = (typeof sj.totalStations === 'number') ? sj.totalStations
                  : (Array.isArray(sj.stations) ? sj.stations.length : -1);
        }
        if (n > 0) { token = j.authToken; source = 'direct-anonymousLogin'; break; }
      }
    } catch (e) {}
  }
  if (!token) {
    window.__pd_payload = '';
    return JSON.stringify({ ok: false, source: source, stations: stations });
  }
  const cookies = {};
  for (const part of document.cookie.split(/;\s*/)) {
    const i = part.indexOf('=');
    if (i > 0) {
      try { cookies[decodeURIComponent(part.slice(0, i))] = decodeURIComponent(part.slice(i + 1)); }
      catch (e) {}
    }
  }
  const csrf = ((document.cookie.match(/csrftoken=([^;]+)/) || [])[1]) || '';
  window.__pd_payload = JSON.stringify({
    auth_token: token, csrf_token: decodeURIComponent(csrf), cookies: cookies,
    source: source
  });
  return JSON.stringify({ ok: true, source: source, tokenLen: token.length,
                          sso: !!cookies['lithiumSSO:pandora.prod'],
                          jarSize: Object.keys(cookies).length });
})()
"""


def normalize_cookie_name(name: str) -> str:
    """Chrome's cookie store keeps some names percent-encoded (``lithiumSSO%3A…``);
    the decoded spelling is what the API expects."""
    if "%" in name:
        try:
            return urllib.parse.unquote(name)
        except Exception:
            return name
    return name


# ── CDP client (synchronous; no asyncio) ────────────────────────────────────

class CDPSession:
    """Minimal Chrome DevTools Protocol client over a websocket."""

    def __init__(self, ws_url: str):
        from websockets.sync.client import connect  # lazy: only needed at runtime

        self._ws = connect(ws_url, max_size=64 * 1024 * 1024, open_timeout=20)
        self._id = 0

    def call(self, method: str, params: Optional[dict[str, Any]] = None,
             timeout: float = 45.0) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(self._ws.recv(timeout=max(0.1, deadline - time.time())))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise ConnectError(f"CDP {method} failed: {str(msg['error'])[:200]}")
                return msg.get("result") or {}
        raise ConnectError(f"CDP {method} timed out")

    def evaluate(self, expression: str, *, await_promise: bool = False,
                 timeout: float = 45.0) -> Any:
        result = self.call("Runtime.evaluate",
                           {"expression": expression, "returnByValue": True,
                            "awaitPromise": await_promise}, timeout=timeout)
        return (result.get("result") or {}).get("value")

    def navigate(self, url: str) -> None:
        self.call("Page.navigate", {"url": url})

    def instrument(self) -> None:
        self.call("Page.enable")
        self.call("Page.addScriptToEvaluateOnNewDocument", {"source": INSTRUMENT_JS})

    def cookies(self) -> dict[str, str]:
        """Full jar including HttpOnly cookies (Storage domain)."""
        jar: dict[str, str] = {}
        try:
            data = self.call("Storage.getCookies", {})
        except ConnectError:
            return jar
        for c in data.get("cookies") or []:
            if "pandora.com" in (c.get("domain") or ""):
                jar[normalize_cookie_name(c.get("name", ""))] = c.get("value", "")
        return jar

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


# ── waiting logic (pure, unit-tested) ───────────────────────────────────────

def is_signed_in(state: dict[str, Any]) -> bool:
    """True only when the page is provably acting as the *account*.

    Cookie presence is not evidence: a stale ``lithiumSSO`` cookie still yields
    a perfectly usable anonymous listener with zero stations.
    """
    if state.get("account"):
        return True
    try:
        return int(state.get("stations", -1)) > 0
    except (TypeError, ValueError):
        return False


def wait_decision(state: dict[str, Any], *, elapsed: float, retries: int,
                  prompted: bool, wait: float) -> str:
    """Decide what to do next given one page probe result.

    Returns: "done" | "retry_nav" | "prompt_signin" | "wait" | "timeout".
    """
    if state.get("token") and is_signed_in(state):
        return "done"
    if elapsed >= wait:
        return "timeout"
    if (state.get("onSignIn") and state.get("sso") and not prompted
            and retries < NAV_RETRIES and elapsed >= 4.0):
        # SSO is present but the SPA rendered the sign-in route (it
        # occasionally needs a second document request) — re-navigate once.
        return "retry_nav"
    if not prompted and elapsed >= PROMPT_AFTER and not is_signed_in(state):
        return "prompt_signin"
    return "wait"


# ── real-world plumbing (thin, injectable at module level for tests) ────────

def _platform_name() -> str:
    if sys.platform.startswith("win"):
        return "Windows"
    if sys.platform == "darwin":
        return "Darwin"
    return "Linux"


def _hermes_browser_helpers():
    """Import the Hermes browser_connect helpers (the only Hermes dependency)."""
    try:
        from hermes_cli import browser_connect  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on install layout
        raise ConnectError(
            "run this through `hermes pandora connect` — the browser helpers "
            "live in the Hermes install") from exc
    return browser_connect


_BROWSER_SCAN_KEYS = ("chrome", "edge", "brave", "chromium")


def _installed_browser_keys(helpers) -> list[str]:
    """Chromium browsers installed on this machine, in preference order:
    the OS default first (when it is a supported Chromium build), then the
    rest of :data:`_BROWSER_SCAN_KEYS`."""
    default = ""
    try:
        detected = str(helpers.detect_default_chromium(_platform_name()) or "")
        if detected and detected != getattr(helpers, "UNSUPPORTED_CHANNEL", None):
            default = detected
    except Exception:
        default = ""
    keys: list[str] = []
    for key in (default, *_BROWSER_SCAN_KEYS):
        if not key or key in keys:
            continue
        try:
            if helpers.chromium_executable(key):
                keys.append(key)
        except Exception:
            continue
    return keys


def _browser_session_state(data_dir: str) -> dict[str, Any]:
    """Pandora session state in one browser profile's cookie store.

    Returns ``{}`` when the store can't be inspected (missing directory/DB,
    unreadable content).  Otherwise ``{"profile", "locked", "sso", "auth"}``:
    ``sso`` = a ``lithiumSSO`` cookie on pandora.com, ``auth`` = the ``at``
    auth-token cookie.  A *guest* SSO (issued to anonymous visitors) has the
    former without the latter, so only ``sso and auth`` marks a real account
    sign-in — cookie presence alone has burned this flow before.
    """
    if not data_dir or not os.path.isdir(data_dir):
        return {}
    profile = "Default"
    try:
        with open(os.path.join(data_dir, "Local State"), encoding="utf-8-sig") as fh:
            profile = (json.load(fh).get("profile") or {}).get("last_used") or "Default"
    except Exception:
        pass
    db = os.path.join(data_dir, profile, "Network", "Cookies")
    if not os.path.isfile(db):
        return {}
    if not _can_read(db):
        return {"profile": profile, "locked": True, "sso": False, "auth": False}
    import sqlite3  # stdlib; sqlite ships with every CPython we run on
    uri = "file:" + db.replace(os.sep, "/") + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "SELECT name FROM cookies WHERE host_key LIKE '%pandora.com'"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.OperationalError:
        return {"profile": profile, "locked": True, "sso": False, "auth": False}
    except Exception:
        return {}
    names = {normalize_cookie_name(row[0]) for row in rows}
    return {
        "profile": profile,
        "locked": False,
        "sso": any(n.startswith("lithiumSSO") for n in names),
        "auth": "at" in names,
    }


def find_browser(explicit: str = "") -> tuple[str, str]:
    """``(browser key, executable)`` — the browser to snapshot and launch.

    Preference order:

    1. an explicit ``--chrome`` path (classic behaviour — Chrome's profile);
    2. an installed browser whose profile carries a real pandora.com
       sign-in (SSO + ``at`` cookie), OS default first among those;
    3. the OS default browser, when it is a supported Chromium build;
    4. the first installed Chromium.

    A signed-in browser that is *running* has a locked cookie DB, so its
    session can't be seen and it is only used when nothing else applies —
    the guidance after a failed run then points at ``pandora capture`` in
    the browser that actually holds the session.
    """
    if explicit:
        if not os.path.exists(explicit):
            raise ConnectError(f"Chrome executable not found: {explicit}")
        return "chrome", explicit
    helpers = _hermes_browser_helpers()
    keys = _installed_browser_keys(helpers)
    if not keys:
        raise ConnectError(
            "no Chrome/Chromium found — install Chrome, or pass --chrome PATH, "
            "or use `hermes pandora login`")
    states: dict[str, dict[str, Any]] = {}
    for key in keys:
        try:
            states[key] = _browser_session_state(
                helpers.real_profile_data_dir(key) or "")
        except Exception:
            states[key] = {}
    signed_in = [k for k in keys
                 if states.get(k, {}).get("sso") and states.get(k, {}).get("auth")]
    for pool in (signed_in, keys):
        for key in pool:
            exe = helpers.chromium_executable(key)
            if exe:
                return key, str(exe)
    raise ConnectError(
        "no usable Chrome/Chromium browser found — pass --chrome PATH")


def find_chrome(explicit: str = "") -> str:
    """Executable path only (kept for compatibility — :func:`find_browser`
    also returns the browser key whose profile must be copied)."""
    return find_browser(explicit)[1]


def snapshot_profile(key: str = "chrome") -> str:
    helpers = _hermes_browser_helpers()
    dst, err = helpers.snapshot_real_profile(key)
    if not dst or err:
        msg = str(err or f"could not copy the {key} profile")
        if "close chrome" in msg.lower() or "unable to open database" in msg.lower():
            raise ConnectError(
                f"{key.title()} has this profile locked — close every {key.title()} "
                "window and run `hermes pandora connect` again.")
        raise ConnectError(f"could not copy the {key} profile: {msg[:200]}")
    return dst


def _can_read(path: str) -> bool:
    try:
        with open(path, "rb"):
            return True
    except PermissionError:
        return False
    except OSError:
        return True  # not a lock — let the snapshot path report it


def live_profile_locked(key: str = "chrome") -> bool:
    """True when a running ``key`` browser holds its cookie DB, so Hermes can
    only REUSE the last completed profile copy.

    Two consequences the caller must explain to the user: that copy's cookies
    are as old as the copy, and a copy taken while the browser was running can
    hold a torn cookie DB which the browser then discards at launch (a 2 MB
    DB with a handful of rows is that signature). Either way the launched
    window may show a signed-out pandora.com even though the user's own
    browser is signed in.
    """
    try:
        src = _hermes_browser_helpers().real_profile_data_dir(key)
    except Exception:
        return False
    if not src:
        return False
    candidates = [os.path.join(src, "Network", "Cookies")]
    try:
        candidates += [os.path.join(src, name, "Network", "Cookies")
                       for name in os.listdir(src)
                       if name == "Default" or name.startswith("Profile ")
                       or name == "Guest Profile"]
    except OSError:
        pass
    for path in candidates:
        if os.path.isfile(path) and not _can_read(path):
            return True
    return False


def snapshot_has_sso(dst: str) -> bool:
    """Did the profile copy we are about to launch contain a pandora.com SSO
    cookie?  Feeds the failure diagnosis: session in the copy but signed out
    on launch means the browser discarded the copied cookies (app-bound
    encryption on Chrome 137+), not that the user was never signed in."""
    try:
        return bool(_browser_session_state(dst).get("sso"))
    except Exception:
        return False


def browser_major_version(port: int) -> int:
    """Major version of the browser behind a debug port (0 when unknown)."""
    try:
        data = _http_json(port, "/json/version")
        match = re.search(r"/(\d+)[.\s]", str(data.get("Browser", "")))
        return int(match.group(1)) if match else 0
    except Exception:
        return 0


def failure_guidance(*, locked: bool, had_session: bool, major: int,
                     browser: str) -> list[str]:
    """What to tell the user when a run ends without the token — the advice
    must match what the machine can actually do, not what it used to.

    * ``major >= 137``: app-bound cookie encryption makes the copied-profile
      path structurally unable to carry a sign-in (measured on Chrome 157:
      fresh copy, browser fully closed, same binary — every copied cookie
      discarded).  Quitting the browser cannot help; the working paths are
      ``pandora capture`` in the user's own signed-in browser, or a one-time
      sign-in in the launched window.
    * ``major < 137`` with a session in the copy: the copy was stale/torn
      (browser running) — quitting it fully and re-running works.
    * no session anywhere in the copy: sign in once in the window (or use
      ``capture``/``import-session`` from another signed-in browser).
    """
    if major >= 137:
        lines = [
            "",
            f"Why this can't be fixed by restarting the browser (measured, not guessed):",
            f"  {browser.title()} {major} app-bound-encrypts profile cookies, so a copied",
            "  profile can never carry your sign-in — not even a fresh copy taken with",
            "  the browser fully closed. That is why the window opened signed out.",
            "",
            "  Two ways forward:",
            "    1. `hermes pandora capture` — prints a snippet you paste into the console",
            "       (F12) of a pandora.com tab in your own signed-in browser. Nothing is",
            "       stored, no password, works while the browser is running. Recommended —",
            "       use whichever browser you are signed into pandora.com on.",
            "    2. Sign in once in the window above — the capture finishes by itself.",
        ]
        if locked:
            lines.append("  (Closing the browser will not help on version 137+.)")
        return lines
    if had_session:
        lines = [
            "",
            "  Your sign-in lives in your own browser profile; the copy used here was",
        ]
        if locked:
            lines += [
                "  stale (the browser was running and holds its profile lock).",
                "  Quit it completely (including background/tray processes) and run",
                "  `hermes pandora connect` again — or sign in in the window above, which",
                "  needs no restart.",
            ]
        else:
            lines += [
                "  torn or incomplete. Re-run `hermes pandora connect` with the browser",
                "  closed, or sign in in the window above once.",
            ]
        return lines
    return [
        "",
        "  No saved pandora.com session was found in this browser profile.",
        "  Sign in once in the window above, or run `hermes pandora capture` in",
        "  another browser where you are signed in, or `hermes pandora import-session`",
    ]


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def launch_browser(dst: str, exe: str, port: int) -> subprocess.Popen:
    helpers = _hermes_browser_helpers()
    plat = _platform_name()
    kwargs = helpers._detach_kwargs(plat)
    log_path = os.path.join(tempfile.gettempdir(), "pandora-connect-stderr.log")
    fh = open(log_path, "w", encoding="utf-8", errors="replace")
    argv = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={dst}",
            "--no-first-run", "--no-default-browser-check"]
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=fh, **kwargs)
    finally:
        fh.close()
    return proc


def _http_json(port: int, path: str) -> Any:
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    return json.loads(op.open(req, timeout=3).read())


def wait_for_cdp(port: int, timeout: float = 90.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                _http_json(port, "/json/version")
                return
        except Exception:
            time.sleep(0.5)
    raise ConnectError("Chrome started but its debug port never came up")


def page_ws_url(port: int, timeout: float = 30.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            for t in _http_json(port, "/json"):
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(1)
    raise ConnectError("Chrome opened no page to drive")


def kill_browser(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if sys.platform.startswith("win"):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=20)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def verify_token(token: str, csrf: str, jar: dict[str, str],
                 *, timeout: float = 20.0) -> Optional[int]:
    """Station count seen by this exact token (None when it can't be checked).

    Direct REST call, deliberately *not* through PandoraClient: the client
    persists rotated cookies and self-heals on 401, and this check must not
    touch the stored session before the session is known to be the account.
    """
    try:
        import httpx
    except Exception:  # pragma: no cover - httpx is a hard dependency
        return None
    try:
        from .pandora_client import USER_AGENT
    except Exception:  # pragma: no cover
        USER_AGENT = "Mozilla/5.0"
    try:
        client = httpx.Client(timeout=timeout, follow_redirects=True)
        try:
            for name, value in jar.items():
                try:
                    client.cookies.set(name, value, domain=".pandora.com")
                except Exception:
                    pass
            resp = client.post(
                "https://www.pandora.com/api/v1/station/getStations",
                headers={"Content-Type": "application/json",
                         "Accept": "*/*",
                         "User-Agent": USER_AGENT,
                         "Origin": "https://www.pandora.com",
                         "Referer": "https://www.pandora.com/",
                         "X-AuthToken": token,
                         "X-CsrfToken": csrf},
                json={})
        finally:
            client.close()
        if resp.status_code != 200:
            return None
        payload = resp.json()
        total = payload.get("totalStations")
        if isinstance(total, int):
            return total
        stations = payload.get("stations")
        return len(stations) if isinstance(stations, list) else None
    except Exception:
        return None


# ── the flow ────────────────────────────────────────────────────────────────

def connect(*, wait: float = DEFAULT_WAIT, email: str = "", chrome_path: str = "",
            keep_open: bool = False, cdp_port: int = 0,
            log: Callable[[str], None] = print,
            store: Optional[Callable[..., Any]] = None,
            _cdp_factory: Optional[Callable[[str], Any]] = None,
            _verify: Optional[Callable[[str, str, dict], Optional[int]]] = None,
            ) -> ConnectResult:
    """Run the full automatic capture. Raises ConnectError on setup failures."""
    from . import pandora_auth

    t0 = time.time()
    store = store or pandora_auth.import_session
    verify = _verify or verify_token
    cdp_factory = _cdp_factory or CDPSession

    log("Pandora connect — locating your browser…")
    key, exe = find_browser(chrome_path)
    log(f"  browser: {key} — {exe}")
    locked = False
    try:
        locked = live_profile_locked(key)
    except Exception:
        locked = False
    if locked:
        log(f"  note: {key.title()} is running, so it holds its profile lock — the copy")
        log("  can only reuse the last snapshot and may not carry your sign-in.")
    log(f"Copying the {key} profile…")
    dst = snapshot_profile(key)
    try:
        had_session = snapshot_has_sso(dst)
    except Exception:
        had_session = False
    port = int(cdp_port) or _free_port()
    proc: Optional[subprocess.Popen] = None
    cdp: Optional[CDPSession] = None
    try:
        log("Opening a browser window — pandora.com will sign in by itself…")
        proc = launch_browser(dst, exe, port)
        wait_for_cdp(port)
        try:
            major = browser_major_version(port)
        except Exception:
            major = 0
        cdp = cdp_factory(page_ws_url(port))
        cdp.instrument()
        cdp.navigate(PANDORA_HOME)

        retries = 0
        prompted = False
        state: dict[str, Any] = {}
        while True:
            time.sleep(POLL_INTERVAL)
            raw = cdp.evaluate(PROBE_JS)
            try:
                state = json.loads(raw) if isinstance(raw, str) else {}
            except Exception:
                state = {}
            elapsed = time.time() - t0
            action = wait_decision(state, elapsed=elapsed, retries=retries,
                                   prompted=prompted, wait=float(wait))
            if action == "done":
                break
            if action == "timeout":
                break
            if action == "retry_nav":
                retries += 1
                cdp.navigate(PANDORA_HOME)
            elif action == "prompt_signin":
                prompted = True
                log("")
                if had_session and major >= 137:
                    log("This profile copy could not carry your sign-in — modern browsers")
                    log("app-bound-encrypt profile cookies, so the window is signed out")
                    log("even though your own browser is signed in.")
                    log("You can still sign in there once — or run `hermes pandora capture`")
                    log("in your own signed-in browser (the window is not needed).")
                    log("")
                elif had_session:
                    log("This profile copy could not carry your sign-in (stale or torn copy).")
                    log("Sign in with your Pandora account in the window that just opened —")
                    log(f"the capture finishes by itself (waiting up to {int(wait)} s).")
                    log("")
                else:
                    log("This browser profile has no active Pandora session.")
                    log("Sign in with your Pandora account in the window that just opened —")
                    log(f"the capture finishes by itself (waiting up to {int(wait)} s).")
                    log("")
                try:
                    cdp.navigate("https://www.pandora.com/account/sign-in")
                except Exception:
                    pass

        summary_raw = cdp.evaluate(HARVEST_JS, await_promise=True)
        try:
            summary = json.loads(summary_raw) if isinstance(summary_raw, str) else {}
        except Exception:
            summary = {}
        if not summary.get("ok"):
            if prompted:
                for line in failure_guidance(locked=locked, had_session=had_session,
                                             major=major, browser=key):
                    log(line)
                return ConnectResult(False, "signin_incomplete",
                                     elapsed=time.time() - t0)
            return ConnectResult(False, "no_token", elapsed=time.time() - t0)

        payload_raw = cdp.evaluate("window.__pd_payload || ''")
        try:
            payload = json.loads(payload_raw) if isinstance(payload_raw, str) else {}
        except Exception:
            payload = {}
        token = str(payload.get("auth_token") or "").strip()
        if not token:
            for line in failure_guidance(locked=locked, had_session=had_session,
                                         major=major, browser=key):
                log(line)
            return ConnectResult(False, "no_token", elapsed=time.time() - t0)
        jar = {str(k): str(v) for k, v in (payload.get("cookies") or {}).items()
               if isinstance(v, (str, int, float))}
        try:
            jar.update({normalize_cookie_name(k): v for k, v in cdp.cookies().items() if k and v})
        except Exception:
            pass
        csrf = str(payload.get("csrf_token") or jar.get("csrftoken") or "")
        stations = verify(token, csrf, jar)
        if stations == 0:
            # Pandora hands out a fully functional *anonymous* listener when the
            # profile is not signed in. Storing it would replace a real session
            # with an empty one — refuse instead.
            log("")
            log("Pandora returned an anonymous session (zero stations) — this")
            log("browser profile is not signed in to pandora.com.")
            for line in failure_guidance(locked=locked, had_session=had_session,
                                         major=major, browser=key):
                log(line)
            return ConnectResult(False, "anonymous_session",
                                 token_len=len(token),
                                 sso=bool(jar.get(pandora_auth.SSO_COOKIE_NAME)),
                                 jar_size=len(jar), stations=0,
                                 elapsed=time.time() - t0)
        if stations is None:
            log("  (could not confirm the station list — storing anyway)")
        username = (email or "").strip()
        store(token, csrf, username, cookies=jar)
        return ConnectResult(True, source=str(summary.get("source") or ""),
                             token_len=len(token),
                             sso=bool(jar.get(pandora_auth.SSO_COOKIE_NAME)),
                             jar_size=len(jar),
                             stations=-1 if stations is None else int(stations),
                             elapsed=time.time() - t0)
    finally:
        if cdp is not None and not keep_open:
            cdp.close()
        if not keep_open:
            kill_browser(proc)


def cleanup_copy(dst: str) -> None:
    """Remove a scratch profile copy (best-effort)."""
    shutil.rmtree(dst, ignore_errors=True)
