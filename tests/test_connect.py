"""Tests for the automated browser connect flow (``hermes pandora connect``).

Everything is hermetic: the CDP session, browser launch, profile snapshot, the
token verifier and the store call are faked; the clock is simulated so the wait
loop is instant.
"""

from __future__ import annotations

import json
import threading
import http.client

import pytest

from pandora import pandora_browser_connect as bc
from pandora import pandora_cli


# ── fakes ───────────────────────────────────────────────────────────────────

class FakeTime:
    """Deterministic clock: every time() call advances 2 s; sleep is free."""

    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        self.now += 2.0
        return self.now

    def sleep(self, _seconds: float) -> None:  # pragma: no cover - trivial
        pass


class FakeProc:
    pid = 4242


class FakeCDP:
    """Stands in for CDPSession; replays probe states and harvest payloads."""

    def __init__(self, ws_url: str, states, summary, payload, jar=None) -> None:
        self.ws_url = ws_url
        self.states = list(states)
        self.last_state = self.states[-1] if self.states else {}
        self.summary = summary
        self.payload = payload
        self.jar = jar or {}
        self.navigations = 0
        self.instrumented = False
        self.closed = False

    def instrument(self) -> None:
        self.instrumented = True

    def navigate(self, url: str) -> None:
        self.navigations += 1

    def evaluate(self, expression: str, *, await_promise: bool = False,
                 timeout: float = 45.0):
        if expression is bc.PROBE_JS:
            state = self.states.pop(0) if self.states else self.last_state
            return json.dumps(state)
        if expression is bc.HARVEST_JS:
            return json.dumps(self.summary)
        if "window.__pd_payload" in expression:
            return json.dumps(self.payload)
        return ""

    def cookies(self):
        return dict(self.jar)

    def close(self) -> None:
        self.closed = True


TOKEN = "T" * 58
SSO = "lithiumSSO:pandora.prod"

# A signed-in page: the SPA's own station list came back non-empty.
SIGNED_IN = {"token": 58, "onSignIn": False, "sso": True, "stations": 12,
             "source": "page-/api/v1/auth/anonymousLogin"}
# Signed out: Pandora still hands out an anonymous listener with no stations.
ANON = {"token": 58, "onSignIn": False, "sso": True, "stations": 0,
        "source": "page-/api/v1/auth/anonymousLogin"}


def _wire(monkeypatch, *, states, summary, payload, jar=None,
          verify=None, launch_recorder=None, copy_has_sso=False, major=157,
          locked=False, browser_key="chrome"):
    """Patch every side-effecting seam in bc.connect."""
    fakes: dict[str, object] = {}
    monkeypatch.setattr(bc, "time", FakeTime())
    monkeypatch.setattr(bc, "POLL_INTERVAL", 0)
    monkeypatch.setattr(bc, "find_browser",
                        lambda explicit="": (browser_key, "C:/fake/chrome.exe"))
    monkeypatch.setattr(bc, "snapshot_profile",
                        lambda key="chrome": "C:/fake/profile-copy")
    monkeypatch.setattr(bc, "live_profile_locked", lambda key="chrome": locked)
    monkeypatch.setattr(bc, "snapshot_has_sso", lambda dst: copy_has_sso)
    monkeypatch.setattr(bc, "browser_major_version", lambda port: major)
    monkeypatch.setattr(bc, "_free_port", lambda: 9444)
    monkeypatch.setattr(bc, "wait_for_cdp", lambda port, timeout=90.0: None)
    monkeypatch.setattr(bc, "page_ws_url", lambda port, timeout=30.0: "ws://fake")

    def _launch(dst, exe, port):
        fakes["launch"] = (dst, exe, port)
        if launch_recorder is not None:
            launch_recorder.append((dst, exe, port))
        return FakeProc()

    monkeypatch.setattr(bc, "launch_browser", _launch)
    killed: list = []
    monkeypatch.setattr(bc, "kill_browser", lambda proc: killed.append(proc))
    fakes["killed"] = killed

    made: list[FakeCDP] = []

    def _factory(ws):
        cdp = FakeCDP(ws, states, summary, payload, jar)
        made.append(cdp)
        fakes["cdp"] = cdp
        return cdp

    fakes["made"] = made
    fakes["verify_calls"] = []

    def _verify(token, csrf, jar):
        fakes["verify_calls"].append((token, csrf, dict(jar)))
        return verify

    return fakes, _factory, _verify


# ── wait_decision matrix ────────────────────────────────────────────────────

def test_wait_decision_signed_in_means_done():
    assert bc.wait_decision({"token": 58, "stations": 12}, elapsed=1, retries=0,
                            prompted=False, wait=180) == "done"
    assert bc.wait_decision({"token": 58, "account": True, "stations": 0},
                            elapsed=1, retries=0, prompted=False,
                            wait=180) == "done"


def test_wait_decision_anonymous_token_is_not_done():
    # The bug this guards: an anonymous listener has a perfectly good token.
    assert bc.wait_decision({"token": 58, "stations": 0}, elapsed=1,
                            retries=0, prompted=False, wait=180) == "wait"
    assert bc.wait_decision({"token": 58, "stations": -1}, elapsed=1,
                            retries=0, prompted=False, wait=180) == "wait"
    assert bc.wait_decision({"token": 58, "stations": 0},
                            elapsed=bc.PROMPT_AFTER, retries=0,
                            prompted=False, wait=180) == "prompt_signin"


def test_is_signed_in():
    assert bc.is_signed_in({"account": True}) is True
    assert bc.is_signed_in({"stations": 3}) is True
    assert bc.is_signed_in({"stations": 0}) is False
    assert bc.is_signed_in({}) is False
    assert bc.is_signed_in({"stations": "nope"}) is False


def test_wait_decision_timeout():
    assert bc.wait_decision({"token": 0}, elapsed=180, retries=0,
                            prompted=False, wait=180) == "timeout"


def test_wait_decision_retries_signin_page_with_sso():
    state = {"token": 0, "onSignIn": True, "sso": True}
    assert bc.wait_decision(state, elapsed=5, retries=0,
                            prompted=False, wait=180) == "retry_nav"
    assert bc.wait_decision(state, elapsed=5, retries=bc.NAV_RETRIES,
                            prompted=False, wait=180) == "wait"


def test_wait_decision_prompts_manual_signin_without_sso():
    state = {"token": 0, "onSignIn": True, "sso": False}
    assert bc.wait_decision(state, elapsed=bc.PROMPT_AFTER - 1, retries=0,
                            prompted=False, wait=180) == "wait"
    assert bc.wait_decision(state, elapsed=bc.PROMPT_AFTER, retries=0,
                            prompted=False, wait=180) == "prompt_signin"
    assert bc.wait_decision(state, elapsed=bc.PROMPT_AFTER, retries=0,
                            prompted=True, wait=180) == "wait"


def test_wait_decision_home_without_token_keeps_waiting():
    assert bc.wait_decision({"token": 0, "onSignIn": False, "sso": True},
                            elapsed=10, retries=1,
                            prompted=False, wait=180) == "wait"


# ── connect() flow ──────────────────────────────────────────────────────────

def test_connect_happy_path(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "csrf123",
               "cookies": {SSO: "sso-value", "csrftoken": "csrf123"}}
    fakes, factory, verify = _wire(
        monkeypatch,
        states=[dict(SIGNED_IN)],
        summary={"ok": True, "source": "page-/api/v1/auth/anonymousLogin",
                 "tokenLen": 58, "sso": True, "jarSize": 2},
        payload=payload,
        jar={"at": "httponly-token", "lithiumSSO%3Apandora.prod": "sso-value"},
        verify=12,
    )
    stored: list = []

    def _store(token, csrf, username, cookies=None):
        stored.append({"token": token, "csrf": csrf, "username": username,
                       "cookies": dict(cookies or {})})

    result = bc.connect(wait=60, email="me@example.com", store=_store,
                        _cdp_factory=factory, _verify=verify)

    assert result.ok and result.reason == ""
    assert result.source == "page-/api/v1/auth/anonymousLogin"
    assert result.token_len == 58
    assert result.sso is True
    assert result.stations == 12
    # jar merged document.cookie + CDP Storage cookies (HttpOnly included);
    # the percent-encoded CDP spelling folds onto the decoded SSO name
    assert result.jar_size == 3
    assert stored == [{"token": TOKEN, "csrf": "csrf123",
                       "username": "me@example.com",
                       "cookies": {SSO: "sso-value", "csrftoken": "csrf123",
                                   "at": "httponly-token"}}]
    # the verifier saw exactly the harvested token and jar
    assert fakes["verify_calls"][0][0] == TOKEN
    assert fakes["verify_calls"][0][2][SSO] == "sso-value"
    cdp = fakes["cdp"]
    assert cdp.instrumented and cdp.navigations == 1 and cdp.closed
    assert fakes["killed"] and fakes["killed"][0].pid == 4242


def test_connect_refuses_anonymous_session(monkeypatch):
    """The live failure: an unsigned profile yields a working anonymous
    listener. It must never be stored over the real session."""
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(
        monkeypatch,
        states=[dict(ANON)] * 40,      # never becomes signed in
        summary={"ok": True, "source": "page-/api/v1/auth/anonymousLogin",
                 "tokenLen": 58, "sso": True, "jarSize": 1},
        payload=payload, verify=0,
    )
    stored: list = []
    lines: list[str] = []
    result = bc.connect(wait=20, store=lambda *a, **k: stored.append(a),
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert not result.ok and result.reason == "anonymous_session"
    assert stored == [], "an anonymous listener must not be stored"
    assert any("not signed in" in line for line in lines)
    assert fakes["killed"], "the browser is still torn down"


def test_connect_retries_when_page_lands_on_signin(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    states = [
        {"token": 0, "onSignIn": True, "sso": True},   # SSO present, sign-in route
        {"token": 0, "onSignIn": True, "sso": True},   # retry #1
        {"token": 0, "onSignIn": True, "sso": True},   # retry #2
        dict(SIGNED_IN),                               # recovered
    ]
    fakes, factory, verify = _wire(monkeypatch, states=states,
                                   summary={"ok": True, "source": "page-x",
                                            "tokenLen": 58, "sso": True, "jarSize": 1},
                                   payload=payload, verify=12)
    result = bc.connect(wait=60, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify)
    assert result.ok
    # initial navigation + two retries
    assert fakes["cdp"].navigations == 3


def test_connect_prompts_for_signin_without_sso_cookie(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    states = [
        # no saved session for long enough that the prompt fires (>= PROMPT_AFTER)
        *[{"token": 0, "onSignIn": True, "sso": False}] * 8,
        dict(SIGNED_IN),
    ]
    lines: list[str] = []
    fakes, factory, verify = _wire(monkeypatch, states=states,
                                   summary={"ok": True, "source": "page-login",
                                            "tokenLen": 58, "sso": True, "jarSize": 1},
                                   payload=payload, verify=7)
    result = bc.connect(wait=60, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert result.ok
    assert any("Sign in with your Pandora account" in line for line in lines)
    # the prompt points the window at the sign-in form
    assert fakes["cdp"].navigations >= 2


def test_connect_timeout_still_cleans_up(monkeypatch):
    # A stale SSO cookie renders the normal home page: no token, no stations.
    # The prompt fires, sign-in never completes, and the window is still torn down.
    states = [{"token": 0, "onSignIn": False, "sso": True, "stations": -1}]
    fakes, factory, verify = _wire(monkeypatch, states=states,
                                   summary={"ok": False, "source": ""},
                                   payload={}, verify=None)
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify)
    assert not result.ok and result.reason == "signin_incomplete"
    assert fakes["cdp"].closed
    assert fakes["killed"]


def test_connect_signin_incomplete_reason(monkeypatch):
    states = [{"token": 0, "onSignIn": True, "sso": False}]
    fakes, factory, verify = _wire(monkeypatch, states=states,
                                   summary={"ok": False, "source": ""},
                                   payload={}, verify=None)
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify)
    assert not result.ok and result.reason == "signin_incomplete"
    assert fakes["killed"]


def test_connect_stores_when_verification_is_unavailable(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    _, factory, verify = _wire(monkeypatch, states=[dict(SIGNED_IN)],
                               summary={"ok": True, "source": "s", "tokenLen": 58,
                                        "sso": True, "jarSize": 1},
                               payload=payload, verify=None)
    stored: list = []
    lines: list[str] = []
    result = bc.connect(wait=60, store=lambda *a, **k: stored.append(a),
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert result.ok and result.stations == -1
    assert stored, "an unverifiable session is still stored"
    assert any("could not confirm" in line for line in lines)


def test_connect_locked_profile_never_launches(monkeypatch):
    def _snap(key="chrome"):
        raise bc.ConnectError("Chrome has this profile locked — close every "
                              "Chrome window and run `hermes pandora connect` again.")
    monkeypatch.setattr(bc, "find_browser", lambda explicit="": ("chrome", "C:/fake/chrome.exe"))
    monkeypatch.setattr(bc, "snapshot_profile", _snap)
    monkeypatch.setattr(bc, "launch_browser",
                        lambda *a, **k: pytest.fail("launch must not be attempted"))
    with pytest.raises(bc.ConnectError) as exc:
        bc.connect(wait=5)
    assert "close every chrome window" in str(exc.value).lower()


def test_connect_missing_chrome(monkeypatch):
    def _find(explicit=""):
        raise bc.ConnectError("no Chrome/Chromium found — install Chrome, or pass --chrome PATH")
    monkeypatch.setattr(bc, "find_browser", _find)
    with pytest.raises(bc.ConnectError):
        bc.connect(wait=5)


def test_connect_keep_open_skips_teardown(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(monkeypatch, states=[dict(SIGNED_IN)],
                                   summary={"ok": True, "source": "s", "tokenLen": 58,
                                            "sso": True, "jarSize": 1},
                                   payload=payload, verify=5)
    result = bc.connect(wait=60, store=lambda *a, **k: None, keep_open=True,
                        _cdp_factory=factory, _verify=verify)
    assert result.ok
    assert not fakes["cdp"].closed
    assert fakes["killed"] == []


def test_normalize_cookie_name():
    assert bc.normalize_cookie_name("lithiumSSO%3Apandora.prod") == "lithiumSSO:pandora.prod"
    assert bc.normalize_cookie_name("csrftoken") == "csrftoken"
    assert bc.normalize_cookie_name("a%20b") == "a b"


def test_connect_explains_a_locked_profile(monkeypatch):
    """Modern Chrome (>=137) + running profile: the honest diagnosis is
    app-bound cookie encryption — a copy can NEVER carry the sign-in, so the
    advice must point at `pandora capture`, not at pointless restarts."""
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(monkeypatch, states=[dict(ANON)] * 40,
                                   summary={"ok": True, "source": "s", "tokenLen": 58,
                                            "sso": True, "jarSize": 1},
                                   payload=payload, verify=0,
                                   copy_has_sso=True, major=157, locked=True)
    lines: list[str] = []
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert not result.ok and result.reason == "anonymous_session"
    text = "\n".join(lines)
    assert "holds its profile lock" in text
    assert "app-bound-encrypts" in text
    assert "hermes pandora capture" in text
    assert "will not help on version 137+" in text
    assert "Quit" not in text and "background/tray" not in text


def test_live_profile_locked_reads_the_real_cookie_db(monkeypatch, tmp_path):
    user_data = tmp_path / "User Data"
    (user_data / "Default" / "Network").mkdir(parents=True)
    cookies = user_data / "Default" / "Network" / "Cookies"
    cookies.write_bytes(b"x")

    class FakeHelpers:
        @staticmethod
        def real_profile_data_dir(browser):
            assert browser == "chrome"
            return str(user_data)

    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: FakeHelpers)
    monkeypatch.setattr(bc, "_can_read", lambda path: True)
    assert bc.live_profile_locked() is False

    monkeypatch.setattr(bc, "_can_read", lambda path: False)   # a running Chrome
    assert bc.live_profile_locked() is True

    monkeypatch.setattr(bc, "_can_read", lambda path: True)
    cookies.unlink()
    assert bc.live_profile_locked() is False


def test_live_profile_locked_is_false_when_helpers_fail(monkeypatch):
    def boom():
        raise RuntimeError("no hermes")
    monkeypatch.setattr(bc, "_hermes_browser_helpers", boom)
    assert bc.live_profile_locked() is False


# ── CLI surface ─────────────────────────────────────────────────────────────

def test_connect_registered_in_cli():
    import argparse
    parser = argparse.ArgumentParser()
    pandora_cli.setup_parser(parser)
    args = parser.parse_args(["connect", "--wait", "5", "--email", "a@b.c"])
    assert args.pandora_command == "connect"
    assert args.wait == 5 and args.email == "a@b.c"
    assert args.keep_open is False


def test_connect_is_the_first_subcommand():
    import argparse
    parser = argparse.ArgumentParser()
    pandora_cli.setup_parser(parser)
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert subs, "subparsers missing"
    assert list(subs[0].choices)[0] == "connect"


# ── capture listener: Private Network Access header ────────────────────────

def test_capture_listener_answers_pna_preflight():
    import queue
    import socketserver

    from pandora.pandora_cli import _CaptureHandler

    inbox: "queue.Queue[dict]" = queue.Queue()
    handler = type("TmpHandler", (_CaptureHandler,), {"inbox": inbox})
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("OPTIONS", "/capture", headers={
            "Origin": "https://www.pandora.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        })
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        body = resp.read()
        conn.close()
        assert resp.status == 204
        assert headers.get("access-control-allow-private-network") == "true"
        assert headers.get("access-control-allow-origin") == "*"
        assert body == b""
    finally:
        server.shutdown()
        server.server_close()


# ── browser selection: use the browser that IS signed in ────────────────────

class FakeBrowserHelpers:
    """Stands in for hermes_cli.browser_connect in the selection tests."""

    UNSUPPORTED_CHANNEL = "UNSUPPORTED_CHANNEL"

    def __init__(self, default="edge", installed=(), session_dirs=None):
        self.default = default
        self.installed = set(installed)
        self.session_dirs = session_dirs or {}

    def detect_default_chromium(self, system=None):
        return self.default

    def chromium_executable(self, key, system=None):
        return f"C:/fake/{key}.exe" if key in self.installed else None

    def real_profile_data_dir(self, key, system=None):
        return self.session_dirs.get(key, "")


def _cookie_db(path, names, host=".pandora.com"):
    """A minimal Chromium cookie DB: just the names we assert on."""
    import sqlite3
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE cookies (name TEXT, host_key TEXT)")
    for name in names:
        db.execute("INSERT INTO cookies (name, host_key) VALUES (?, ?)", (name, host))
    db.commit()
    db.close()


def test_find_browser_prefers_os_default_when_no_sessions(monkeypatch, tmp_path):
    """The key-vs-path bug: the detected default is a *key* ('edge'), not a path;
    it must resolve to the Edge executable, not fall back to Chrome."""
    helpers = FakeBrowserHelpers(default="edge", installed=("chrome", "edge"))
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    assert bc.find_browser() == ("edge", "C:/fake/edge.exe")
    assert bc.find_chrome() == "C:/fake/edge.exe"


def test_find_browser_prefers_signed_in_browser_over_default(monkeypatch, tmp_path):
    """The user's session lives in Chrome but Edge is the OS default — connect
    must launch Chrome (the browser that is signed in), not the default."""
    chrome_dir = tmp_path / "chrome-ud"
    edge_dir = tmp_path / "edge-ud"
    _cookie_db(chrome_dir / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "at"])
    (edge_dir / "Default" / "Network").mkdir(parents=True)  # no cookie DB
    helpers = FakeBrowserHelpers(default="edge", installed=("chrome", "edge"),
                                 session_dirs={"chrome": str(chrome_dir),
                                               "edge": str(edge_dir)})
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    assert bc.find_browser() == ("chrome", "C:/fake/chrome.exe")


def test_find_browser_ignores_guest_sso(monkeypatch, tmp_path):
    """A guest lithiumSSO (anonymous visitor) without the `at` auth cookie is
    NOT a sign-in — it must not win browser selection."""
    chrome_dir = tmp_path / "chrome-ud"
    _cookie_db(chrome_dir / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "csrftoken"])
    helpers = FakeBrowserHelpers(default="edge", installed=("chrome", "edge"),
                                 session_dirs={"chrome": str(chrome_dir)})
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    assert bc.find_browser() == ("edge", "C:/fake/edge.exe")


def test_find_browser_skips_locked_browser(monkeypatch, tmp_path):
    """A running browser has an unreadable cookie DB, so its session can't be
    seen — selection falls back to the default and the post-failure guidance
    points at capture in the browser that actually holds the session."""
    chrome_dir = tmp_path / "chrome-ud"
    _cookie_db(chrome_dir / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "at"])
    helpers = FakeBrowserHelpers(default="edge", installed=("chrome", "edge"),
                                 session_dirs={"chrome": str(chrome_dir)})
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    monkeypatch.setattr(bc, "_can_read", lambda path: False)
    assert bc.find_browser() == ("edge", "C:/fake/edge.exe")


def test_find_browser_explicit_path_keeps_chrome_profile(monkeypatch, tmp_path):
    exe = tmp_path / "chrome.exe"
    exe.write_bytes(b"x")
    helpers = FakeBrowserHelpers(default="edge", installed=("chrome", "edge"))
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    assert bc.find_browser(str(exe)) == ("chrome", str(exe))
    with pytest.raises(bc.ConnectError):
        bc.find_browser(str(tmp_path / "missing.exe"))


def test_find_browser_no_browsers_raises(monkeypatch):
    monkeypatch.setattr(bc, "_hermes_browser_helpers",
                        lambda: FakeBrowserHelpers(installed=()))
    with pytest.raises(bc.ConnectError, match="no Chrome/Chromium found"):
        bc.find_browser()


def test_find_browser_ignores_unsupported_channel_default(monkeypatch):
    """A Chrome Beta/Dev/Canary OS default is a sentinel, not a key."""
    helpers = FakeBrowserHelpers(default=FakeBrowserHelpers.UNSUPPORTED_CHANNEL,
                                 installed=("edge",))
    monkeypatch.setattr(bc, "_hermes_browser_helpers", lambda: helpers)
    assert bc.find_browser() == ("edge", "C:/fake/edge.exe")


def test_browser_session_state_account_session(monkeypatch, tmp_path):
    data = tmp_path / "ud"
    _cookie_db(data / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "at", "wrt"])
    state = bc._browser_session_state(str(data))
    assert state == {"profile": "Default", "locked": False,
                     "sso": True, "auth": True}


def test_browser_session_state_guest_or_missing(monkeypatch, tmp_path):
    data = tmp_path / "ud"
    _cookie_db(data / "Default" / "Network" / "Cookies", ["lithiumSSO%3Apandora.prod"])
    assert bc._browser_session_state(str(data))["sso"] is True
    assert bc._browser_session_state(str(data))["auth"] is False
    assert bc._browser_session_state(str(tmp_path / "nope")) == {}


def test_browser_session_state_locked(monkeypatch, tmp_path):
    data = tmp_path / "ud"
    _cookie_db(data / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "at"])
    monkeypatch.setattr(bc, "_can_read", lambda path: False)
    state = bc._browser_session_state(str(data))
    assert state["locked"] is True and state["sso"] is False
    # a locked store must never be mistaken for signed-in (selection skips it)
    assert not (state.get("sso") and state.get("auth"))


def test_snapshot_has_sso(monkeypatch, tmp_path):
    data = tmp_path / "copy"
    _cookie_db(data / "Default" / "Network" / "Cookies",
               ["lithiumSSO%3Apandora.prod", "at"])
    assert bc.snapshot_has_sso(str(data)) is True
    assert bc.snapshot_has_sso(str(tmp_path / "empty")) is False


def test_browser_major_version(monkeypatch):
    def _fake_json(port, path):
        assert path == "/json/version"
        return version_payload
    for version_payload, expected in (
        ({"Browser": "Chrome/157.0.8103.51"}, 157),
        ({"Browser": "Edg/140.0.2584.84"}, 140),
        ({"Browser": "Chrome/136.0.7103.92"}, 136),
        ({"Browser": "???"}, 0),
    ):
        monkeypatch.setattr(bc, "_http_json", _fake_json)
        assert bc.browser_major_version(9) == expected
    def _dead(port, path):
        raise OSError("no port")
    monkeypatch.setattr(bc, "_http_json", _dead)
    assert bc.browser_major_version(9) == 0


# ── failure guidance: the advice must match what the machine can do ────────

def test_connect_discarded_cookies_points_to_capture(monkeypatch):
    """Chrome >=137 measured behaviour: the copy carried the SSO cookie but the
    browser discarded every copied cookie (app-bound encryption) — the page
    stays signed out. The advice must be `pandora capture`, not 'quit Chrome'."""
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(
        monkeypatch, states=[dict(ANON)] * 40,
        summary={"ok": True, "source": "s", "tokenLen": 58, "sso": True, "jarSize": 1},
        payload=payload, verify=0, copy_has_sso=True, major=157)
    lines: list[str] = []
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert not result.ok and result.reason == "anonymous_session"
    text = "\n".join(lines)
    assert "app-bound-encrypts" in text
    assert "hermes pandora capture" in text
    assert "Quit" not in text and "background/tray" not in text


def test_connect_old_chrome_still_advises_quit(monkeypatch):
    """Pre-137 browsers can decrypt copied cookies — there, quitting the
    browser and re-copying genuinely works, so the old advice stays."""
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(
        monkeypatch, states=[dict(ANON)] * 40,
        summary={"ok": True, "source": "s", "tokenLen": 58, "sso": True, "jarSize": 1},
        payload=payload, verify=0, copy_has_sso=True, major=120, locked=True)
    lines: list[str] = []
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert not result.ok and result.reason == "anonymous_session"
    text = "\n".join(lines)
    assert "Quit" in text
    assert "background/tray" in text
    assert "hermes pandora capture" not in text


def test_connect_no_session_anywhere_advises_window_signin(monkeypatch):
    payload = {"auth_token": TOKEN, "csrf_token": "", "cookies": {SSO: "v"}}
    fakes, factory, verify = _wire(
        monkeypatch, states=[dict(ANON)] * 40,
        summary={"ok": True, "source": "s", "tokenLen": 58, "sso": True, "jarSize": 1},
        payload=payload, verify=0, copy_has_sso=False, major=100)
    lines: list[str] = []
    result = bc.connect(wait=20, store=lambda *a, **k: None,
                        _cdp_factory=factory, _verify=verify, log=lines.append)
    assert not result.ok and result.reason == "anonymous_session"
    text = "\n".join(lines)
    assert "No saved pandora.com session" in text
    assert "Sign in once in the window" in text
