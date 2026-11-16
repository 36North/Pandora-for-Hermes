"""The chip's "Set up audio" door: POST /setup is the consent, GET /setup reports.

Catalog rule 3 asks for explicit consent before a downloaded executable runs.
These tests pin the HTTP surface that provides it: the route only fetches when
called, a second click does not start a second download, an already-present mpv
is a no-op, failures are reported rather than raised, and a successful install
invalidates the readiness/state caches so the chip stops showing the button.

The download itself is faked — no test touches the network. The route tests run
against the real FastAPI router, so a mis-wired path fails here.
"""
from __future__ import annotations

import threading
import time

import pytest


@pytest.fixture
def api():
    """The real module, with its setup globals reset and restored around a test."""
    from pandora.dashboard import plugin_api

    saved = (
        dict(plugin_api._setup_state, log=list(plugin_api._setup_state["log"])),
        dict(plugin_api._mpv_ready_cache),
        dict(plugin_api._state_cache),
    )
    plugin_api._setup_state.update(running=False, done=False, error="", log=[])
    plugin_api._mpv_ready_cache.update(at=0.0, value=False)
    plugin_api._state_cache.update(at=0.0, value=None)
    try:
        yield plugin_api
    finally:
        for target, original in zip(
            (plugin_api._setup_state, plugin_api._mpv_ready_cache, plugin_api._state_cache),
            saved,
        ):
            target.clear()
            target.update(original)


def _wait_for_done(api, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = api._setup_snapshot()
        if not snapshot["running"]:
            return snapshot
        time.sleep(0.01)
    raise AssertionError("setup worker never finished")


class _Ok:
    def __init__(self):
        self.calls = 0

    def download(self, log=None):
        self.calls += 1
        if log:
            log("downloading")
        return "C:/fake/mpv.exe"


def test_get_setup_reports_idle_when_nothing_is_running(monkeypatch, api):
    monkeypatch.setattr(api, "_mpv_ready", lambda: False)
    assert api.get_setup() == {
        "ok": True, "mpv_ready": False,
        "running": False, "done": False, "error": "", "log": [],
    }


def test_post_setup_is_a_noop_when_mpv_is_already_present(monkeypatch, api):
    module = _Ok()
    monkeypatch.setattr(api, "_mpv_module", lambda: module)
    monkeypatch.setattr(api, "_mpv_ready", lambda: True)

    out = api.post_setup()

    assert out["ok"] is True and out["already"] is True and out["mpv_ready"] is True
    assert module.calls == 0, "an installed mpv must not be re-downloaded"


def test_post_setup_starts_one_worker_and_a_second_click_joins_it(monkeypatch, api):
    entered, release = threading.Event(), threading.Event()
    module = _Ok()

    def _blocking_download(log=None):
        module.calls += 1
        if log:
            log("downloading")
        entered.set()
        release.wait(5)
        return "C:/fake/mpv.exe"

    module.download = _blocking_download
    monkeypatch.setattr(api, "_mpv_module", lambda: module)
    monkeypatch.setattr(api, "_mpv_ready", lambda: False)

    first = api.post_setup()
    assert first["started"] is True and first["mpv_ready"] is False
    assert entered.wait(5), "worker never started"

    second = api.post_setup()
    assert second["already"] is True and "started" not in second

    release.set()
    snapshot = _wait_for_done(api)
    assert snapshot["done"] is True and snapshot["error"] == ""
    assert module.calls == 1, "a second click must not start a second download"


def test_setup_success_invalidates_the_readiness_and_state_caches(api):
    api._mpv_ready_cache.update(at=9.9e9, value=True)
    api._state_cache.update(at=9.9e9, value={"ok": True, "track": "stale"})

    api._run_setup(_Ok())

    assert api._mpv_ready_cache["at"] == 0.0
    assert api._state_cache["value"] is None
    snapshot = api._setup_snapshot()
    assert snapshot["done"] is True and snapshot["running"] is False
    assert snapshot["log"][-1] == "Audio ready: C:/fake/mpv.exe"


def test_setup_failure_is_reported_not_raised(api):
    class _Broken:
        def download(self, log=None):
            raise RuntimeError("Checksum mismatch")

    api._run_setup(_Broken())

    snapshot = api._setup_snapshot()
    assert snapshot["running"] is False and snapshot["done"] is False
    assert snapshot["error"] == "Checksum mismatch"


def test_setup_log_is_capped_and_the_snapshot_returns_the_tail(api):
    class _Chatty:
        def download(self, log=None):
            for i in range(50):
                if log:
                    log(f"line {i}")
            return "C:/fake/mpv.exe"

    api._run_setup(_Chatty())

    assert len(api._setup_state["log"]) <= 40
    snapshot = api._setup_snapshot()
    assert len(snapshot["log"]) == 12
    assert snapshot["log"][-1].startswith("Audio ready:")


def test_post_setup_propagates_the_missing_backend_503(monkeypatch, api):
    from fastapi import HTTPException

    def _no_module():
        raise HTTPException(status_code=503, detail="plugin not loaded")

    monkeypatch.setattr(api, "_mpv_module", _no_module)
    with pytest.raises(HTTPException) as excinfo:
        api.post_setup()
    assert excinfo.value.status_code == 503


def test_post_setup_reports_a_module_error_without_raising(monkeypatch, api):
    def _broken():
        raise RuntimeError("no backend")

    monkeypatch.setattr(api, "_mpv_module", _broken)
    assert api.post_setup() == {"ok": False, "error": "no backend"}


def test_state_carries_mpv_ready(monkeypatch, api):
    class _Auth:
        def auth_status(self):
            return {"logged_in": False}

    monkeypatch.setattr(api, "_mpv_ready", lambda: True)
    monkeypatch.setattr(api, "_auth", lambda: _Auth())
    monkeypatch.setattr(api, "_signed_out_plan", lambda: "free")

    assert api._state_now(force=True)["mpv_ready"] is True


def test_setup_routes_are_wired_over_http(monkeypatch, api):
    """The real router, served by FastAPI — a mis-wired path fails here."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    module = _Ok()
    monkeypatch.setattr(api, "_mpv_module", lambda: module)
    monkeypatch.setattr(api, "_mpv_ready", lambda: False)

    app = FastAPI()
    app.include_router(api.router)
    with TestClient(app) as client:
        idle = client.get("/setup")
        assert idle.status_code == 200
        assert idle.json()["ok"] is True and idle.json()["mpv_ready"] is False

        started = client.post("/setup")
        assert started.status_code == 200
        assert started.json()["started"] is True

        body = {}
        for _ in range(500):
            body = client.get("/setup").json()
            if body["done"]:
                break
            time.sleep(0.01)
        assert body["done"] is True and body["error"] == ""
        assert module.calls == 1
