"""``hermes pandora login|status|logout|setup``.

``login`` is the sign-in: email + password against pandora.com's web login
endpoint. On success the password is stored in the OS keychain (Windows
Credential Manager on Windows, entry ``Hermes pandora`` / account email —
shared by every Hermes profile of the OS user) via the ``keyring`` package,
so 401s re-login transparently. The keychain is the ONLY store: when it is
unreachable the password is NOT stored and the CLI says so (the session
still works until the token lapses). The plugin never writes a plaintext
``.env`` password; a user who wants one sets ``PANDORA_PASSWORD`` themselves.
Below the email/password prompts the CLI shows a "No account? Sign up" line
with a clickable hyperlink (OSC 8, plus the bare URL as a fallback). The
browser is only opened when the caller asks for it (``--signup``), never on
a plain login.

The plugin signs in only with the user's own credentials. It does not bypass
Pandora's PerimeterX bot protection: when a scripted login is blocked (HTTP
403) the error tells the user to wait and retry, or use the official app.
"""

from __future__ import annotations

import logging
import sys
import webbrowser
from getpass import getpass
from typing import Optional

from . import pandora_auth
from .pandora_auth import PandoraAuthError, SIGNIN_URL, SIGNUP_URL

logger = logging.getLogger(__name__)


def _hyperlink(url: str, text: str) -> str:
    """OSC 8 terminal hyperlink (clickable in Windows Terminal, WezTerm, VS Code...)."""
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def _print_signup_line() -> None:
    marker = _hyperlink(SIGNUP_URL, "Sign up")
    print(f"  No account? {marker}: {SIGNUP_URL}")
    print(f"  (or open {SIGNIN_URL} to sign in with an existing account)\n")


def _open_signup() -> None:
    try:
        opened = webbrowser.open(SIGNUP_URL)
    except Exception:
        opened = False
    if opened:
        print(f"Opened the Pandora sign-up page in your browser: {SIGNUP_URL}\n")


def _verify_session() -> None:
    """Best-effort: hit the listener template to prove the session works, and
    report the tier's allowed search/collection types."""
    try:
        from .pandora_client import PandoraClient
        template = (PandoraClient().listener_template() or {}).get("listenerTemplate") or {}
        search_types = template.get("searchTypes") or []
        collection_types = template.get("collectionTypes") or []
        if search_types:
            premium = any(t in {"TR", "AL", "PL"} for t in search_types)
            print(f"  Tier access: search={', '.join(search_types)}"
                  f"{' (on-demand available)' if premium else ' (stations/podcasts only)'}")
        if collection_types:
            print(f"  Collection: {', '.join(collection_types)}")
    except Exception as exc:  # verification is best-effort
        print(f"  Warning: could not verify the session ({exc}).")
        print("  If playback tools fail with 401, run `hermes pandora login` again.")


# ── argparse wiring ─────────────────────────────────────────────────────────

def setup_parser(parser) -> None:  # noqa: ANN001 - argparse subparser
    sub = parser.add_subparsers(dest="pandora_command")

    login = sub.add_parser("login", help="Sign in to Pandora (email + password)")
    login.add_argument("--email", default="", help="Pandora account email (prompted if omitted)")
    login.add_argument("--password", default="", help=argparse_suppress(), metavar="PASSWORD")
    login.add_argument("--no-browser", action="store_true",
                       help="Never open a browser window during login")
    login.add_argument("--signup", action="store_true",
                       help="Open the Pandora sign-up page in your browser")

    sub.add_parser("status", help="Show Pandora login and player status")

    setup = sub.add_parser(
        "setup",
        help="Download the portable mpv used for local playback (checksum-verified)")
    setup.add_argument("--force", action="store_true", help="Re-download even if mpv is present")
    setup.add_argument("--url", default="",
                       help="Portable zip URL (https:// or file://); defaults to PANDORA_MPV_URL")

    logout = sub.add_parser("logout", help="Sign out of Pandora and clear saved credentials")
    logout.add_argument("--keep-credentials", action="store_true",
                        help="Remove the session but keep the saved email/password")


def argparse_suppress() -> str:
    """Sentinel help text for the password flag (kept out of shell history by the caller)."""
    return "Only for scripted use; prefer the interactive prompt"


# ── commands ────────────────────────────────────────────────────────────────

# The hint names the flag, not a resolved profile: this is a public plugin, so
# the reader's profile is not the one that built the message (and every machine
# names its profiles differently). Same `<profile>` form the README uses.
_TOOLS_ENABLE_HINT = "hermes -p <profile> tools enable pandora"


def cmd_login(args) -> int:
    saved_email = pandora_auth._secret("PANDORA_EMAIL")
    saved_password = pandora_auth._secret("PANDORA_PASSWORD")

    if getattr(args, "signup", False) and not getattr(args, "no_browser", False):
        _open_signup()

    print("Pandora sign-in")
    print("---------------")
    _print_signup_line()

    email = (getattr(args, "email", "") or saved_email or "").strip()
    if not email:
        try:
            email = input("Pandora email: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
    if not email:
        print("An email address is required.")
        return 1

    password = getattr(args, "password", "") or ""
    if not password and saved_password and not sys.stdin.isatty():
        # Non-interactive (scripted) run: reuse the saved password.
        password = saved_password
    if not password:
        prompt = "Pandora password: "
        if saved_password and saved_password.strip() not in {"***", "REDACTED"}:
            prompt = "Pandora password [Enter to reuse the saved one]: "
        try:
            password = getpass(prompt)
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
        if not password and saved_password:
            password = saved_password
    if not password:
        print("A password is required.")
        return 1

    print("\nSigning in to Pandora...")
    try:
        state = pandora_auth.login(email, password)
    except PandoraAuthError as exc:
        print(f"\nLogin failed: {exc}")
        if "perimeterx" in str(exc).lower() or "blocked" in str(exc).lower():
            print("\nPandora's bot protection blocked this attempt. Wait a few minutes")
            print("and run `hermes pandora login` again, or use the official Pandora app.")
        return 1

    try:
        pandora_auth.save_credentials(email, password)
    except PandoraAuthError as exc:
        print(f"\nSigned in, but the password was NOT stored: {exc}")
        return 0
    print(f"Signed in as {state.get('username')}")
    print(f"  Password stored in the OS keychain ({pandora_auth.keychain_entry(email)}),")
    print("  so every Hermes profile of this OS user can renew without a password.")

    # Smoke-test the session and report the tier's allowed search/collection types.
    _verify_session()

    print("  Session stored in the plugin's data directory (session.json, mode 0600).")
    print("  Enable the toolset once: " + _TOOLS_ENABLE_HINT)
    return 0


def cmd_status(args) -> Optional[int]:
    status = pandora_auth.auth_status()
    if not status["logged_in"]:
        print("Pandora: not signed in.")
        print("  Run `hermes pandora login` (email + password — stored in the")
        print("  OS keychain: Windows Credential Manager / macOS Keychain / Secret Service)")
        return 1
    print("Pandora: signed in")
    print(f"  Account:  {status['username']}")
    print(f"  Auth:     {status.get('auth_type') or 'unknown'}")
    print("  Renew:    saved credentials (automatic re-login when the token lapses)")
    print(f"  Creds:    {pandora_auth.credential_source()}")
    print(f"  Device:   {status['device_uuid']}")
    print(f"  Login at: {status['last_login']}")
    try:
        from .pandora_player import player
        state = player.state()
        if state.get("kind"):
            print(f"  Playing:  {state.get('track')} — {state.get('artist')} "
                  f"({state.get('position_seconds')}s / {state.get('duration_seconds')}s)")
            print(f"  Source:   {state.get('source')} ({state.get('source_type')})")
        else:
            print("  Player:   idle")
    except Exception:
        pass
    return 0


def cmd_logout(args) -> int:
    try:
        from .pandora_player import player
        player.stop()
    except Exception:
        pass
    result = pandora_auth.logout(clear_credentials=not getattr(args, "keep_credentials", False))
    print("Signed out of Pandora.")
    if result.get("previous_username"):
        print(f"  Removed the session for {result['previous_username']}.")
    print("  Saved credentials were cleared." if not getattr(args, "keep_credentials", False)
          else "  Saved email/password kept for the next login.")
    return 0


def cmd_setup(args) -> int:
    """Download the portable mpv (verified) — the plugin no longer ships it."""
    from . import pandora_mpv

    url = getattr(args, "url", "") or None
    force = bool(getattr(args, "force", False))
    try:
        exe = pandora_mpv.download(url=url, force=force)
    except pandora_mpv.MpvSetupError as exc:
        print(f"mpv setup failed: {exc}")
        print("  Set PANDORA_MPV_URL to a portable zip, or PANDORA_MPV_PATH to an installed mpv.")
        return 1
    print(f"mpv: {exe}")
    try:
        import subprocess
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=15)
        first = next((line for line in (out.stdout or out.stderr).splitlines() if line.strip()), "")
        if first:
            print(f"     {first}")
    except Exception:
        pass
    print("Local playback is ready.")
    print("  → Restart the Hermes desktop app once (or Rescan in Capabilities → Plugins)")
    print("    so the Pandora chip is copied into the app and appears in the status bar.")
    return 0


_COMMANDS = {
    "login": cmd_login,
    "status": cmd_status,
    "logout": cmd_logout,
    "setup": cmd_setup,
}


def handle(args) -> int:
    command = getattr(args, "pandora_command", None)
    func = _COMMANDS.get(command)
    if func is None:
        print("Usage: hermes pandora {login|status|logout|setup}")
        return 1
    return func(args) or 0
