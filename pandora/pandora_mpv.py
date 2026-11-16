"""Fetch the mpv binary used for local playback.

The plugin no longer ships mpv inside the package (a 120 MB executable in a
plugin is both a store-scan block and a slow clone). Instead:

* ``hermes pandora setup`` — or the desktop chip's "Set up audio" button —
  downloads a portable build into ``<launch home>/plugin-data/pandora/bin``,
  verifies it, and only then moves it into place, and
* nothing is fetched until the user asks. Catalog rule 3 wants explicit consent
  for a downloaded executable, so playback without mpv reports the setup step
  instead of downloading in the background.

``PANDORA_MPV_PATH`` still wins when set (a system mpv is never downloaded
over). ``PANDORA_MPV_URL`` points at the portable zip; ``PANDORA_MPV_SHA256``
pins its checksum. ``PANDORA_MPV_AUTO_DOWNLOAD=1`` re-enables fetch-on-playback
for unattended installs; ``PANDORA_MPV_ALLOW_UNVERIFIED=1`` accepts a custom
build that publishes no checksum.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

# Official upstream release (mpv-player/mpv, the builds linked from mpv.io),
# pinned by version and checksum. Resolved through the GitHub API by tag + asset
# name, so a re-uploaded asset (new id) keeps working.
DEFAULT_MPV_URL = (
    "github-release://mpv-player/mpv/v0.42.0/mpv-v0.42.0-x86_64-pc-windows-msvc.zip")
DEFAULT_MPV_SHA256 = "8dd69cbab079086765fa5d873c09513b2834b85d146c1301718a757e8c0595ef"

GITHUB_RELEASE_SCHEME = "github-release://"

# Only mpv.exe is mandatory; the official zip also carries mpv.com and
# vulkan-1.dll, which are copied when present.
MPV_BINARIES = ("mpv.exe",)
MPV_COPY_SUFFIXES = (".exe", ".com", ".dll")
MPV_DOCS = ("LICENSE-GPL-2.0.txt", "NOTICE-third-party.txt")


class MpvSetupError(RuntimeError):
    pass


def _launch_home() -> Path:
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        return Path.home() / ".hermes"


def bin_dir() -> Path:
    """Where the downloaded portable build lives (shared by every profile)."""
    return _launch_home() / "plugin-data" / "pandora" / "bin"


def mpv_path() -> Optional[Path]:
    """The downloaded mpv, if present."""
    exe = bin_dir() / "mpv.exe"
    return exe if exe.is_file() else None


def download_url() -> str:
    return str(os.environ.get("PANDORA_MPV_URL", "") or DEFAULT_MPV_URL).strip()


def auto_download_enabled() -> bool:
    """Opt-IN: an executable is never fetched unless the user asked for it.

    Catalog rule 3 wants explicit consent, so the default is off. The user asks
    with ``hermes pandora setup`` or the chip's "Set up audio" button (both call
    :func:`download` directly). Setting ``PANDORA_MPV_AUTO_DOWNLOAD=1`` restores
    the fetch-on-playback behaviour for unattended installs.
    """
    return os.environ.get("PANDORA_MPV_AUTO_DOWNLOAD", "0").strip().lower() not in {
        "0", "false", "no", "off"}


def allow_unverified() -> bool:
    """Explicit opt-in to run a build nobody published a checksum for.

    Only reachable with a custom ``PANDORA_MPV_URL``: the default release is
    pinned in code, so it is always verified. Off by default — an unverified
    executable is the user's own risk, taken deliberately.
    """
    return os.environ.get("PANDORA_MPV_ALLOW_UNVERIFIED", "").strip().lower() in {
        "1", "true", "yes", "on"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _github_get(url: str, *, binary: bool = False) -> bytes:
    accept = "application/octet-stream" if binary else "application/vnd.github+json"
    request = urllib.request.Request(
        url, headers={"Accept": accept, "User-Agent": "hermes-pandora"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _resolve_github_release(spec: str) -> tuple[str, str]:
    """``owner/repo/tag/asset`` → (asset API URL, checksum API URL or '')."""
    parts = spec[len(GITHUB_RELEASE_SCHEME):].strip("/").split("/", 3)
    if len(parts) != 4 or not all(parts):
        raise MpvSetupError(
            f"{GITHUB_RELEASE_SCHEME}<owner>/<repo>/<tag>/<asset> expected, got {spec!r}")
    owner, repo, tag, asset = parts
    api = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
    try:
        data = json.loads(_github_get(api).decode("utf-8"))
    except Exception as exc:
        raise MpvSetupError(f"Could not read release {tag} of {owner}/{repo}: {exc}") from exc
    assets = {str(a.get("name")): a.get("id") for a in data.get("assets") or []}
    if asset not in assets:
        raise MpvSetupError(f"Release {tag} of {owner}/{repo} has no asset {asset!r}")
    base = f"https://api.github.com/repos/{owner}/{repo}/releases/assets/{assets[asset]}"
    sha_name = asset + ".sha256"
    sha_url = (f"https://api.github.com/repos/{owner}/{repo}/releases/assets/{assets[sha_name]}"
               if sha_name in assets else "")
    return base, sha_url


def _remote_size(url: str) -> str:
    if url.startswith("file://"):
        try:
            from urllib.request import url2pathname
            from urllib.parse import urlparse
            path = Path(url2pathname(urlparse(url).path.lstrip("/")))
            return f"{path.stat().st_size / (1024 * 1024):.1f} MB"
        except Exception:
            return "unknown size"
    try:
        request = urllib.request.Request(
            url, method="HEAD",
            headers={"Accept": "application/octet-stream", "User-Agent": "hermes-pandora"})
        with urllib.request.urlopen(request, timeout=20) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > 0:
                return f"{int(length) / (1024 * 1024):.1f} MB"
    except Exception:
        pass
    return "unknown size"


def _expected_sha(url: str, sha_url: str = "", default_sha: str = "") -> str:
    """The checksum a download must match, strongest source first.

    ``PANDORA_MPV_SHA256`` (the user's pin) > the in-code pin for the default
    release > a remote ``.sha256`` sidecar. A sidecar is served by whoever serves
    the zip, so it must never override a pin we already trust; it is only a
    convenience for a custom ``PANDORA_MPV_URL``. The pinned mpv release
    publishes no sidecar at all, so the in-code pin is what verifies it.
    """
    env = str(os.environ.get("PANDORA_MPV_SHA256", "") or "").strip().lower()
    if env:
        return env
    if default_sha:
        return str(default_sha).strip().lower()
    try:
        if sha_url:
            text = _github_get(sha_url, binary=True).decode("utf-8", "replace").strip().split()
        else:
            with urllib.request.urlopen(url + ".sha256", timeout=20) as response:
                text = response.read().decode("utf-8", "replace").strip().split()
        if text and len(text[0]) == 64:
            return text[0].lower()
    except Exception:
        pass
    return ""


def _install_staged(staging: Path, target: Path, *,
                    log: Callable[[str], None] = print) -> None:
    """Move a verified build into place without a half-written bin directory.

    Staging sits in the same parent, so the rename is same-volume and atomic.
    An existing install is moved aside first and restored if the swap fails, so
    a failed ``--force`` (mpv.exe held by a running player on Windows) leaves the
    working build exactly as it was.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        os.replace(staging, target)
        return
    aside = target.parent / f"{target.name}.old-{os.getpid()}"
    shutil.rmtree(aside, ignore_errors=True)
    os.replace(target, aside)
    try:
        os.replace(staging, target)
    except OSError:
        os.replace(aside, target)  # roll back: the previous build still works
        raise
    try:
        shutil.rmtree(aside)
    except OSError:
        # A running mpv keeps its old files locked on Windows; the new build is
        # already in place, so leave the old tree for the next setup to clear.
        log(f"Previous build kept at {aside} (still in use); it is harmless.")


def download(*, url: Optional[str] = None, force: bool = False,
             log: Callable[[str], None] = print) -> Path:
    """Download + extract the portable build; return the mpv.exe path."""
    spec = (url or download_url()).strip()
    url = spec
    if not url:
        raise MpvSetupError(
            "No mpv download URL is configured. Set PANDORA_MPV_URL to the portable "
            "zip (or set PANDORA_MPV_PATH to an installed mpv).")
    sha_url = ""
    if url.startswith(GITHUB_RELEASE_SCHEME):
        url, sha_url = _resolve_github_release(url)
    target = bin_dir()
    if mpv_path() and not force:
        log(f"mpv already installed: {mpv_path()}")
        return mpv_path()  # type: ignore[return-value]

    expected = _expected_sha(
        url, sha_url, DEFAULT_MPV_SHA256 if spec == DEFAULT_MPV_URL else "")
    if not expected and not allow_unverified():
        raise MpvSetupError(
            "No SHA-256 is published for this mpv download, so it cannot be verified. "
            "Set PANDORA_MPV_SHA256 to the checksum you expect, or set "
            "PANDORA_MPV_ALLOW_UNVERIFIED=1 to accept an unverified build at your own risk.")

    target.mkdir(parents=True, exist_ok=True)
    log(f"Downloading mpv (~{_remote_size(url)}) from {url}")
    fd, tmp_name = tempfile.mkstemp(suffix=".zip", prefix="pandora-mpv-")
    os.close(fd)  # mkstemp leaves the descriptor open, which locks the file on Windows
    tmp_zip = Path(tmp_name)
    try:
        request = urllib.request.Request(
            url, headers={"Accept": "application/octet-stream",
                          "User-Agent": "hermes-pandora"})
        with urllib.request.urlopen(request, timeout=60) as response, tmp_zip.open("wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            last = -1
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total:
                    percent = int(done * 100 / total)
                    if percent >= last + 10:
                        last = percent
                        log(f"  {percent}% ({done / (1024 * 1024):.1f} MB)")
            if not total:
                log(f"  {done / (1024 * 1024):.1f} MB")

        actual = _sha256(tmp_zip)
        if expected and actual != expected:
            raise MpvSetupError(
                f"Checksum mismatch for {url}\n  expected {expected}\n  got      {actual}")
        if expected:
            log(f"SHA-256 verified: {actual}")
        else:
            log(f"SHA-256 (no published checksum to compare): {actual}")

        # Extract beside the target and move the finished build into place, so a
        # failed or interrupted install never leaves a half-written bin dir.
        staging = target.parent / f"{target.name}.staging-{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(tmp_zip) as archive:
                names = {Path(n).name for n in archive.namelist()}
                missing = [name for name in MPV_BINARIES if name not in names]
                if missing:
                    raise MpvSetupError(f"Archive is missing {', '.join(missing)}")
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    name = Path(info.filename).name
                    if not name:
                        continue
                    if name not in MPV_DOCS and Path(name).suffix.lower() not in MPV_COPY_SUFFIXES:
                        continue
                    with archive.open(info) as src, (staging / name).open("wb") as dst:
                        shutil.copyfileobj(src, dst)

            # The upstream zip carries no licence text; keep ours beside the binary.
            docs_source = Path(__file__).resolve().parent / "bin"
            for name in MPV_DOCS:
                if not (staging / name).is_file() and (docs_source / name).is_file():
                    shutil.copy2(docs_source / name, staging / name)
            _install_staged(staging, target, log=log)
        except PermissionError as exc:
            raise MpvSetupError(
                "mpv could not be replaced because a file is in use. Stop playback "
                "(or close Hermes) and run `hermes pandora setup --force` again."
            ) from exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    finally:
        tmp_zip.unlink(missing_ok=True)

    exe = target / "mpv.exe"
    if sys.platform != "win32":
        exe.chmod(0o755)
    if not exe.is_file():
        raise MpvSetupError("mpv.exe was not extracted")
    log(f"Installed mpv: {exe}")
    return exe


def ensure_mpv(*, log: Callable[[str], None] = print) -> Path:
    """Return the portable mpv, downloading it only if the user opted in."""
    found = mpv_path()
    if found:
        return found
    if not auto_download_enabled():
        raise MpvSetupError(
            "mpv is not installed. Click 'Set up audio' in the Pandora chip, run "
            "`hermes pandora setup`, or set PANDORA_MPV_PATH to an existing mpv.")
    return download(log=log)
