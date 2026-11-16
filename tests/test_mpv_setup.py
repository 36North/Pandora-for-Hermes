"""mpv setup is user-requested only, verified, and installed atomically.

Catalog rule 3 asks for explicit consent, a pinned source, an integrity check,
an atomic verified install and no shell interpolation. These tests pin the
behaviour that provides them: nothing downloads on plugin load or on playback,
the in-code pin wins over a remote sidecar, an unverified custom URL needs an
explicit opt-in, and a failed replace leaves the working build intact.

The archive is served over ``file://`` so no test touches the network.
"""
from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

import pytest

from pandora import pandora_mpv

ENV_KNOBS = (
    "PANDORA_MPV_PATH", "PANDORA_MPV_URL", "PANDORA_MPV_SHA256",
    "PANDORA_MPV_SHA256_URL", "PANDORA_MPV_AUTO_DOWNLOAD",
    "PANDORA_MPV_ALLOW_UNVERIFIED",
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolate bin_dir() and clear every env knob the downloader reads."""
    monkeypatch.setattr(pandora_mpv, "_launch_home", lambda: tmp_path)
    for name in ENV_KNOBS:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _fake_archive(path: Path) -> str:
    """A stand-in for the upstream zip; returns its SHA-256."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("mpv-v0.0.0-x86_64/mpv.exe", b"fake mpv executable")
        archive.writestr("mpv-v0.0.0-x86_64/mpv.com", b"fake console wrapper")
        archive.writestr("mpv-v0.0.0-x86_64/vulkan-1.dll", b"fake vulkan loader")
        archive.writestr("mpv-v0.0.0-x86_64/notes.txt", b"not an allowed suffix")
    path.write_bytes(buf.getvalue())
    return hashlib.sha256(buf.getvalue()).hexdigest()


def _no_network(monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("the downloader touched the network")
    monkeypatch.setattr(pandora_mpv.urllib.request, "urlopen", _boom)


# ── consent: nothing downloads unless the user asked ─────────────────────────

def test_auto_download_is_off_by_default(home):
    assert pandora_mpv.auto_download_enabled() is False


def test_auto_download_can_be_opted_into(home, monkeypatch):
    monkeypatch.setenv("PANDORA_MPV_AUTO_DOWNLOAD", "1")
    assert pandora_mpv.auto_download_enabled() is True


def test_allow_unverified_is_off_by_default(home):
    assert pandora_mpv.allow_unverified() is False


def test_allow_unverified_can_be_opted_into(home, monkeypatch):
    monkeypatch.setenv("PANDORA_MPV_ALLOW_UNVERIFIED", "1")
    assert pandora_mpv.allow_unverified() is True


def test_ensure_mpv_names_the_setup_button_instead_of_downloading(home, monkeypatch):
    _no_network(monkeypatch)
    with pytest.raises(pandora_mpv.MpvSetupError, match="Set up audio"):
        pandora_mpv.ensure_mpv()


def test_ensure_mpv_prefers_an_existing_binary(home, monkeypatch):
    exe = pandora_mpv.bin_dir() / "mpv.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"already here")
    monkeypatch.setattr(pandora_mpv, "download",
                        lambda **kw: pytest.fail("must not download"))
    assert pandora_mpv.ensure_mpv() == exe


def test_register_does_not_fetch_on_load(home, monkeypatch):
    import pandora as plugin

    monkeypatch.setattr(pandora_mpv, "mpv_path", lambda: None)
    monkeypatch.setattr(pandora_mpv, "download",
                        lambda **kw: pytest.fail("register() must not download"))
    assert not hasattr(plugin, "_prefetch_mpv")

    class Ctx:
        def register_tool(self, **kw):
            pass

        def register_cli_command(self, **kw):
            pass

        def register_skill(self, *a, **kw):
            pass

    plugin.register(Ctx())  # must not raise, must not start a download


# ── integrity: the pin wins, an unverified custom URL needs consent ──────────

def test_pin_wins_over_a_remote_sidecar(home, monkeypatch):
    _no_network(monkeypatch)  # a sidecar fetch would trip this
    assert pandora_mpv._expected_sha(
        pandora_mpv.DEFAULT_MPV_URL,
        pandora_mpv.DEFAULT_MPV_URL + ".sha256",
        pandora_mpv.DEFAULT_MPV_SHA256,
    ) == pandora_mpv.DEFAULT_MPV_SHA256


def test_env_checksum_wins_over_the_pin(home, monkeypatch):
    monkeypatch.setenv("PANDORA_MPV_SHA256", "AB" * 32)
    assert pandora_mpv._expected_sha(
        pandora_mpv.DEFAULT_MPV_URL, "", pandora_mpv.DEFAULT_MPV_SHA256,
    ) == "ab" * 32


def test_sidecar_is_still_used_for_a_custom_url(home, monkeypatch):
    served = "cd" * 32

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            return served.encode()

    monkeypatch.setattr(pandora_mpv.urllib.request, "urlopen",
                        lambda *a, **kw: _Response())
    # No sha_url: the plain <url>.sha256 sidecar branch, which is the only one
    # that applies to a non-GitHub custom URL.
    assert pandora_mpv._expected_sha(
        "https://example.invalid/mpv.zip", "", "") == served


def test_unverified_custom_url_is_refused_before_downloading(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    _fake_archive(archive)
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    _no_network(monkeypatch)
    with pytest.raises(pandora_mpv.MpvSetupError, match="PANDORA_MPV_ALLOW_UNVERIFIED"):
        pandora_mpv.download()
    assert not pandora_mpv.bin_dir().exists()


def test_opt_in_allows_an_unverified_custom_url(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    _fake_archive(archive)
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    monkeypatch.setenv("PANDORA_MPV_ALLOW_UNVERIFIED", "1")
    lines: list[str] = []
    exe = pandora_mpv.download(log=lines.append)
    assert exe.is_file()
    assert any("no published checksum" in line for line in lines)


# ── install: verified, staged, and rolled back on failure ────────────────────

def test_verified_custom_url_installs_only_the_allowed_files(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    digest = _fake_archive(archive)
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    monkeypatch.setenv("PANDORA_MPV_SHA256", digest)
    lines: list[str] = []
    exe = pandora_mpv.download(log=lines.append)
    target = pandora_mpv.bin_dir()
    assert exe == target / "mpv.exe"
    assert exe.read_bytes() == b"fake mpv executable"
    assert (target / "mpv.com").is_file()
    assert (target / "vulkan-1.dll").is_file()
    assert not (target / "notes.txt").exists()
    assert any("SHA-256 verified" in line for line in lines)
    # No staging or move-aside leftovers beside the finished build.
    assert [p.name for p in target.parent.iterdir()] == ["bin"]


def test_checksum_mismatch_keeps_the_previous_install(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    digest = _fake_archive(archive)
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    monkeypatch.setenv("PANDORA_MPV_SHA256", digest)
    pandora_mpv.download(log=lambda msg: None)
    before = (pandora_mpv.bin_dir() / "mpv.exe").read_bytes()

    monkeypatch.setenv("PANDORA_MPV_SHA256", "00" * 32)
    with pytest.raises(pandora_mpv.MpvSetupError, match="[Cc]hecksum mismatch"):
        pandora_mpv.download(force=True, log=lambda msg: None)
    assert (pandora_mpv.bin_dir() / "mpv.exe").read_bytes() == before


def test_a_failed_replace_rolls_back_to_the_working_build(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    digest = _fake_archive(archive)
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    monkeypatch.setenv("PANDORA_MPV_SHA256", digest)
    pandora_mpv.download(log=lambda msg: None)
    target = pandora_mpv.bin_dir()
    before = (target / "mpv.exe").read_bytes()

    real_replace = os.replace

    def flaky_replace(src, dst):
        # Fail only on the final staging -> target move, as a locked file would.
        if Path(src).name.startswith("bin.staging") and Path(dst).name == "bin":
            raise OSError("simulated file lock")
        return real_replace(src, dst)

    monkeypatch.setattr(pandora_mpv.os, "replace", flaky_replace)
    with pytest.raises(OSError, match="simulated file lock"):
        pandora_mpv.download(force=True, log=lambda msg: None)
    assert (target / "mpv.exe").read_bytes() == before
    assert [p.name for p in target.parent.iterdir()] == ["bin"]


def test_missing_binary_in_the_archive_is_rejected(home, monkeypatch, tmp_path):
    archive = tmp_path / "mpv.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        # mpv.exe is the one mandatory member; the console wrapper alone is not
        # a usable build.
        z.writestr("mpv/mpv.com", b"only the console wrapper")
    archive.write_bytes(buf.getvalue())
    monkeypatch.setenv("PANDORA_MPV_URL", archive.as_uri())
    monkeypatch.setenv("PANDORA_MPV_SHA256", hashlib.sha256(buf.getvalue()).hexdigest())
    with pytest.raises(pandora_mpv.MpvSetupError, match="Archive is missing mpv.exe"):
        pandora_mpv.download(log=lambda msg: None)
    assert not (pandora_mpv.bin_dir() / "mpv.exe").exists()


# ── the in-app door: POST /setup is the consent, GET /setup is the progress ──

@pytest.fixture
def api(monkeypatch):
    from pandora.dashboard import plugin_api

    plugin_api._setup_state.update(running=False, done=False, error="", log=[])
    plugin_api._mpv_ready_cache.update(at=0.0, value=False)
    plugin_api._state_cache.update(at=0.0, value=None)
    return plugin_api


class _FakeMpv:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    def mpv_path(self):
        return None

    def download(self, log=print):
        self.calls += 1
        log("Downloading mpv (~27 MB) from https://example.invalid/mpv.zip")
        if self.error:
            raise self.error
        log("sha256 verified")
        return Path("C:/fake/bin/mpv.exe")


def test_setup_route_runs_the_verified_downloader(api, monkeypatch):
    fake = _FakeMpv()
    monkeypatch.setattr(api, "_mpv_module", lambda: fake)
    monkeypatch.setattr(api, "_mpv_ready", lambda: False)

    class _SyncThread:
        def __init__(self, target=None, args=(), name=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(api.threading, "Thread", _SyncThread)
    result = api.post_setup()
    assert result["ok"] is True and result["started"] is True
    assert fake.calls == 1
    status = api.get_setup()
    assert status["done"] is True and status["running"] is False
    assert any("sha256 verified" in line for line in status["log"])


def test_setup_route_does_nothing_when_mpv_is_present(api, monkeypatch):
    fake = _FakeMpv()
    monkeypatch.setattr(api, "_mpv_module", lambda: fake)
    monkeypatch.setattr(api, "_mpv_ready", lambda: True)
    result = api.post_setup()
    assert result["already"] is True and result["mpv_ready"] is True
    assert fake.calls == 0


def test_setup_route_reports_a_failure_without_raising(api, monkeypatch):
    fake = _FakeMpv(error=pandora_mpv.MpvSetupError("checksum mismatch"))
    monkeypatch.setattr(api, "_mpv_module", lambda: fake)
    api._run_setup(fake)
    status = api.get_setup()
    assert status["done"] is False and status["running"] is False
    assert "checksum mismatch" in status["error"]


def test_setup_route_propagates_the_missing_backend_503(api, monkeypatch):
    from fastapi import HTTPException

    def _no_module():
        raise HTTPException(status_code=503, detail="plugin not loaded")

    monkeypatch.setattr(api, "_mpv_module", _no_module)
    with pytest.raises(HTTPException) as excinfo:
        api.post_setup()
    assert excinfo.value.status_code == 503


def test_state_envelope_reports_mpv_readiness(api, monkeypatch):
    monkeypatch.setattr(api, "_mpv_ready", lambda: False)
    monkeypatch.setattr(api, "_warm_device_cache", lambda: None)
    monkeypatch.setattr(api, "_auth", lambda: type("A", (), {
        "auth_status": staticmethod(lambda: {"logged_in": False})})())
    value = api._state_now(force=True)
    assert value["mpv_ready"] is False


def test_mpv_readiness_is_true_when_a_binary_is_present(api, monkeypatch):
    monkeypatch.setattr(api, "_mpv_module",
                        lambda: type("M", (), {"mpv_path": staticmethod(
                            lambda: Path("C:/fake/bin/mpv.exe"))})())
    api._mpv_ready_cache.update(at=0.0, value=False)
    assert api._mpv_ready() is True
