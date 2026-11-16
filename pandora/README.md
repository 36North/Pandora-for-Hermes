# Pandora for Hermes

![Pandora in the Hermes status bar](../assets/hero.jpg)

Your music. Your desktop. Your agents. All connected.

Pandora for Hermes brings your Pandora experience directly into Hermes Desktop. Fire up a favorite station, discover something new, and keep the music flowing while you work.

Everything is right where you need it. See the current song and artist in your status bar, then click the chip to control playback, skip tracks, rate songs, adjust volume, switch stations, browse recent stations, or change audio outputs. Search for an artist or song and instantly spin up a new station. If you have a Premium account, enjoy on demand playback and access to your playlists. You can even cast your music to compatible media devices on your network.

But this plugin goes beyond desktop playback. Its seven built-in agent tools let Hermes interact with Pandora directly through the CLI, making it just as useful for autonomous agents and headless environments as it is for everyday desktop listening.

Supports Pandora Free, Plus and Premium.

Powered by mpv for local playback. mpv is **not bundled**: set it up once with the chip's **Set up audio** button (or `hermes pandora setup`) and the plugin downloads a checksum-verified portable build (~27 MB) from the official mpv release. Nothing is downloaded until you ask for it.

> This plugin is unofficial and community-maintained. It is not affiliated with,
> endorsed by, or supported by Pandora. It talks to Pandora through the same web
> API the pandora.com player uses, with your own account — no API key, no OAuth
> app, no third-party server — and Pandora's private API can change at any time,
> which is why a Pandora-side change can break it. Issues and fixes are welcome.

> **Terms of Use.** This plugin uses automated access to pandora.com that may
> violate Pandora's Terms of Use; use at your own account risk.

MIT licensed — see [LICENSE](LICENSE) and [Legal](#legal).

---

## Setup

Plugins install **per profile**: the agent tools and the chip's backend exist only in a profile where the plugin is enabled.

> **Specify the profile explicitly.** Add `-p <profile>` to every command
> below — `<profile>` is the one your desktop app runs (shown in the app, and
> in the chip's "backend not installed in profile '<profile>'" message if you
> ever see it). On first launch the app auto-detects a profile and sticks
> with it, so a bare install — which lands in the *default* profile — often
> ends up in the wrong place. Running the default profile? The `-p` flag is
> optional there.

### 1. Store

Install **Pandora** from **Capabilities → Plugins** in Hermes Desktop. The app installs the plugin into the profile it is running and adds the status-bar chip immediately.

**Then set up audio — this step is required for local playback.** Open the Pandora chip and click **Set up audio**. That downloads mpv, the audio engine the plugin streams music through: a checksum-verified portable build (~27 MB download, ~64 MB on disk) from the official `mpv-player/mpv` release, installed once for this PC and shared by every profile. Nothing is downloaded until you click it. Cast-only use does not need it.

No terminal is needed for that. The equivalent commands, if you prefer them:

```bash
hermes -p <profile> pandora setup     # required for local playback: the same verified mpv download the chip's "Set up audio" button runs
hermes -p <profile> pandora login     # sign in — the password goes to the OS keychain (Windows Credential Manager); nothing is written to .env
```

### 2. CLI only

```bash
hermes -p <profile> plugins install 36North/Pandora-for-Hermes#pandora --yes-deps --enable
hermes gateway restart               # if the installer says the gateway needs it
hermes -p <profile> pandora setup
hermes -p <profile> pandora login     # sign in (email + password)
hermes -p <profile> tools enable pandora
```

Install the plugin (with its dependencies, including the `keyring` package that
backs the password store), fetch mpv, sign in, then enable the toolset once. Restart the gateway only if the installer says
so — until it happens the plugin's tools stay unloaded, and the seven agent
tools then work from the terminal and with the agent, no desktop app required
(see [CLI-only use](#cli-only-use-no-desktop-app)).

### 3. Full Plugin

```bash
hermes -p <profile> plugins install 36North/Pandora-for-Hermes#pandora --yes-deps --enable
hermes gateway restart               # if the installer says the gateway needs it
hermes -p <profile> pandora setup
hermes -p <profile> pandora login     # sign in (email + password)
hermes -p <profile> tools enable pandora
```

The same five commands, run for the profile the desktop app runs (see the
note above). Then restart Hermes Desktop (which reloads that profile's
gateway) or **Rescan** in Capabilities → Plugins, and enable the **Pandora**
toggle in that panel — the chip appears in the status bar.

### 4. Uninstall

Uninstalling means removing everything the plugin left behind, not just the
plugin itself. Close Hermes Desktop, stop the background gateway
(`hermes gateway stop`; closing the window leaves it and its plugin host
running), and run the full-wipe script shipped
inside the plugin (`<profile>\plugins\pandora\scripts\full-wipe-pandora-plugin.ps1`):
it uninstalls the plugin from every profile and deletes the saved session,
the `PANDORA_*` credentials (including the managed env layer), the mpv build,
diagnostics, the desktop half and the plugin's config registrations. Add
`-DryRun` to preview. The Desktop trash icon and `hermes plugins remove`
still exist but only remove part of it (they keep the login and mpv build) —
if you use either, follow up with the script to finish. Details:
[Uninstall](#uninstall).

---

## Prerequisites

- A Pandora account (free signup is fine).
- Hermes Agent **0.21.6 or newer**.
- **mpv** for local playback. It is **not bundled** — a bundled executable trips
  the installer's binary scan, and nothing is downloaded behind your back. Get it
  one of three ways:
  - the chip's **Set up audio** button, or `hermes pandora setup` — downloads the
    **official** mpv build from `mpv-player/mpv` (release `v0.42.0`, Windows
    x86_64), verifies the SHA-256 pinned in the code, and installs it into the
    plugin's data directory (recommended; ~27 MB download, ~64 MB on disk, once
    per PC);
  - point `PANDORA_MPV_PATH` at an mpv you already installed (or install
    `shinchiro.mpv` with winget and leave the path unset — it is found on PATH);
  - set `PANDORA_MPV_AUTO_DOWNLOAD=1` to let playback fetch it on demand. Off by
    default: an unattended download is not consent.
- For casting: a Cast device on the **same LAN** — Nest Audio, Nest Hub, a Cast
  group, or anything the Google Home app can see.

---

## Commands

| Command | What it does |
|---|---|
| `hermes pandora status` | Login state, account, credential source, device id, player state, output |
| `hermes pandora login` | **Sign in** with email + password. The password is stored in the OS keychain (Windows Credential Manager on Windows, entry `Hermes pandora` / your account email — shared by every Hermes profile of the OS user). There is no silent plaintext fallback: if the keychain is unreachable the password is NOT stored (the sign-in still works until the token lapses), unless you explicitly opt in with `--save-to env` (plaintext `.env`) |
| `hermes pandora logout` | Remove the session and the stored password (`--keep-credentials` keeps the email/password) |
| `hermes pandora setup` | Download/verify the portable mpv (`--force`, `--url`) |
| `hermes pandora capture` | PerimeterX fallback: listen for a session from your signed-in browser (`--port`, `--wait`, `--no-browser`) |
| `hermes pandora import-session` | Store a session token copied from devtools (`--token`, `--csrf`, `--username`, `--cookie NAME=VALUE`) |

---

## The desktop status bar

The chip is injected by the desktop plugin half and polls the backend every 5 s.

- **Idle / playing:** `Artist — Track` (just `Pandora` when nothing is playing).
  The dot turns live while playing.
- **Left-click** opens the menu:
  - play / pause, restart the current track, skip
  - thumbs up / down / undo, with the active thumb filled
  - volume
  - **Stations** — your recent stations first, then the full station collection;
    the list scrolls. Click one to start it.
  - **Search** — type an artist or song (2+ characters) to get results and start
    a station from any of them.
  - **Output** — `This PC` plus every Cast device found; the one in use is bold.
    Switching output keeps the current song and its position (see below).
  - **Closing the app stops the music** — on exit the chip fires the backend's
    `/shutdown`, which kills the mpv child process (and its kill-on-close job).
    The job is owned by the gateway process, which can outlive the window;
    without this hook, closing the app would leave a player running with
    nothing to drive it.

The menu no longer shows which plan the account is on; it only shows a capability
note when a Premium-only row is unavailable.

![The Pandora chip in the Hermes status bar, menu open](https://raw.githubusercontent.com/36North/Pandora-for-Hermes/main/assets/chip.jpg)

---

## CLI-only use (no desktop app)

Everything functional works from a terminal: the agent tools, the `hermes pandora`
commands, local playback and Cast. The status-bar chip is the only desktop-only
piece, and the plugin does not need it.

Install it per [CLI only, above](#2-cli-only). Then talk to the agent (`hermes`),
or query state directly:

```bash
hermes pandora status
```

What you ask for is what runs — "play Vance Joy", "what's playing", "skip this",
"thumbs down", "cast to the living room speaker". The seven tools and their
arguments are in [Tool reference](#tool-reference).

Two behaviours to know before relying on it:

- **Local playback is tied to the Hermes process.** mpv runs as a child in a
  kill-on-close job object, so quitting or killing the CLI stops the audio — a
  deliberate guard against orphaned players. For playback that outlives a
  terminal session, keep a bare `hermes gateway` running headless: the desktop
  app keeps playback alive only while it is open, because its exit hook stops
  it (see [The desktop status bar](#the-desktop-status-bar)). A Cast session is
  different: the device fetches and plays the stream itself, so it can keep
  playing after Hermes exits, with nothing left to control it.
- **Audio plays on the machine running Hermes**, not the machine you type on.
  Over SSH that means the sound comes out of the remote host.

Windows remains the supported platform for local playback (mpv over a named pipe).

---

## Casting

- Devices are found over mDNS. One live `CastBrowser` is started on first use and
  closed after ten minutes without a listing, so an idle Hermes holds no
  multicast socket.
- Connecting is direct: the device's `host`/`port`/`uuid` is already known, so no
  discovery scan runs on the dial (measured ~30 ms). A discovery fallback remains
  for the rare case the direct dial fails.
- Exactly one output plays at a time. Switching devices stops the previous
  device's media first; switching back to `This PC` stops the device and resumes
  locally at the position the device reported.
- Playback uses the **Default Media Receiver**: artwork, title and artist show on
  the device, and pause/play work there. Skip, thumbs and volume are driven by
  the plugin. A custom receiver (Pandora-branded UI, on-device transport) is
  possible but not shipped; it needs a registered Cast receiver app and an
  HTTPS-hosted page.

---

## Tool reference

The agent gets seven tools. You talk naturally ("play some Vance Joy", "what's
playing", "thumbs down this", "cast to the kitchen display") and it picks the
action.

**You rarely need ids.** `pandora_stations action=play` accepts a station *name*
(exact match first, then substring) and searches the whole account, not just the
first page. "Play Adele" becomes: look for an existing station → play it; if
there is none, create one from the artist's search seed and play that. Ids from
`pandora_search` are only needed when you want a specific source.


### `pandora_playback`

| Action | Purpose |
|---|---|
| `play` | Start a source (`source_id`, e.g. `ST:0:123`, `SF:16722:1360`); for a name, use `pandora_stations play` |
| `now_playing` | Current track, artist, position, output |
| `pause` / `resume` | Pause/resume the active output |
| `next` | Skip (Pandora's skip limits apply) |
| `previous` | Restart the current track (Pandora radio has no back-navigation) |
| `replay` | Play the current track from 0:00 |
| `set_volume` | `volume` 0–100 |
| `seek` | `position_seconds` |
| `stop` | Stop playback and clear the output |

On-demand sources (`TR:`/`AL:`/`PL:`) require Premium; on Free/Plus, play a
station instead or create one with `pandora_stations`.

### `pandora_search`

`query` (required), `types` (`SF`/`ST` stations, `TR` track, `AL` album, `PL`
playlist, `PC` podcast, `ART` artist), `limit` (default 10, max 50). Returns ids
usable with `pandora_playback play` and seeds for station creation.

### `pandora_stations`

| Action | Purpose |
|---|---|
| `list` | Every station on the account (paginated, up to 200) |
| `recent` | Pandora's recency list |
| `play` | Play by `station` name/id or `source_id` |
| `create` | New station from `seed_id`/`seed_ids` (from search), optional `name` |
| `add_seed` / `remove_seed` | Change a station's seeds |
| `rename` | Rename (`new_name`) |
| `shuffle` / `thumbprint` | Start Pandora's Shuffle / Thumbprint stations |

This is the fallback for on-demand requests on Free/Plus: "play me Adele" →
`list` (existing artist station?) → `play`, else `create` from the artist's
`AR:` seed → `play`.

### `pandora_feedback`

`love` (thumbs up), `ban` (thumbs down), `undo` — on the current track.

### `pandora_collection`

`list` (types, default `["ST"]`), `recent_favorites`, `favorite`, `unfavorite`
(by `id` or `name`).

### `pandora_playlists` (Premium)

`list`, `create` (`name`, optional `description`), `add` (`item_ids`),
`rename`, `set_items` (replaces the full list). Free accounts get a clear tier
message.

### `pandora_devices`

`list` (Cast devices), `set` (`device` name, or `local`), `status` (current
output). After `set`, all `pandora_playback` actions apply to that output.

---

## Free / Plus vs Premium

| Works on Free and Plus | Premium only |
|---|---|
| Stations: play, skip, thumbs, create, rename, seeds | On-demand tracks/albums/playlists (`TR:`/`AL:`/`PL:`) |
| Search (all types; playable ids are stations) | `pandora_playlists` (all actions) |
| Podcasts, collection, recent favorites | |
| Local and Cast playback, volume, seek, restart | |

The plugin never hides a control the account cannot use: the backend reports
capabilities and the menu disables what needs Premium.

---

## Scheduling: Pandora + cron

Pandora tools are ordinary Hermes tools, so cron can drive playback:

```bash
hermes cron add \
  --name "morning" \
  "0 7 * * 1-5" \
  "Cast Pandora to the kitchen display and play my 'Morning' station. Volume 40."
```

The cron session needs the `pandora` toolset enabled, and the Cast device must be
reachable when it fires. Crons run with `skip_memory=True`.

---

## Uninstall

Uninstalling means removing everything the plugin left behind — the plugin
from every profile, the saved session (`providers.pandora` in `auth.json`),
the `PANDORA_*` values in `.env` and in the managed env layer,
`plugin-data\pandora` (the mpv build, ~64 MB, plus diagnostics), the
desktop half, and the plugin's registrations in each home's `config.yaml`.
Close Hermes Desktop, stop the background gateway (`hermes gateway stop`, and
`hermes -p <profile> gateway stop` for each profile with Pandora — closing the
window leaves the gateway and its plugin host running), and run the full-wipe
script shipped inside the plugin (the same relative path under any launch
home):

```powershell
powershell -ExecutionPolicy Bypass -File <profile>\plugins\pandora\scripts\full-wipe-pandora-plugin.ps1
```

Add `-DryRun` to see exactly what it would remove without changing anything.
It asks for confirmation, backs up every file it edits (`.bak-<timestamp>`),
uninstalls the plugin from every profile on the machine, and stops the
plugin's own mpv first (closing the Desktop window does not always stop the
gateway, whose kill-on-close job keeps mpv alive) — if `PANDORA_MPV_PATH`
points at a different mpv, stop that player first. The script re-launches
itself from a `%TEMP%` copy, so it stays runnable even after deleting the tree
that shipped it. Anything still locked is parked in
`<home>\cache\plugin-pending-delete` and deleted at the next gateway start; if
it cannot even park the tree, it names the leftovers, keeps the `%TEMP%` copy
and exits non-zero — close Hermes and re-run that copy.

**Removed the plugin with the trash icon or `hermes plugins remove` instead?**
Those remove the plugin, its install record and the status-bar half (the
on/off switch beside the plugin only disables it — the files stay), but keep
the saved login and the mpv build, and they delete the shipped script copy.
Download a fresh one from this repository first, then run it to finish the
job:

```powershell
curl.exe -fsSL -o full-wipe-pandora-plugin.ps1 https://raw.githubusercontent.com/36North/Pandora-for-Hermes/main/pandora/scripts/full-wipe-pandora-plugin.ps1
powershell -ExecutionPolicy Bypass -File .\full-wipe-pandora-plugin.ps1
```

To do it by hand instead: delete
`%LOCALAPPDATA%\hermes\plugin-data\pandora` (stop a stray `mpv.exe` under
`bin\` first if a file is locked) and
`%LOCALAPPDATA%\hermes\desktop-plugins\pandora`, remove the `pandora` entries
from `known_plugin_toolsets` / `plugins` / `tools` in each home's
`config.yaml`, and strip `providers.pandora` from `auth.json` and the
`PANDORA_*` lines from `.env` and the managed env layer.

Two things no uninstall removes: the `HERMES_MANAGED_DIR` user variable, if
you created it (shared infrastructure — harmless with an empty managed
folder), and the shared install workspace under
`%LOCALAPPDATA%\hermes\installs`, which Hermes reclaims when the environment
is rebuilt (core behavior, the same for every plugin).

## Configuration

| Variable | Purpose |
|---|---|
| `PANDORA_EMAIL` / `PANDORA_PASSWORD` | Only relevant if you keep them in a file: by default `pandora login` stores the password in the **OS keychain** (Windows Credential Manager) and writes nothing to disk. The plugin never falls back to a file on its own — a plaintext `.env` entry appears only if you opt in with `--save-to env`, or you configure an external secret source; either way the values land in the **active profile's** secret scope. Put them in the managed env layer instead and every profile shares one login |
| `PANDORA_API_BASE_URL` | Override the Pandora web API base (default `https://www.pandora.com`) |
| `PANDORA_MPV_PATH` | Use this mpv; wins over the downloaded build |
| `PANDORA_MPV_URL` | Portable mpv zip for `pandora setup` / the chip's **Set up audio** button (default: the official `mpv-player/mpv` v0.42.0 Windows build, SHA-256 pinned in code) |
| `PANDORA_MPV_SHA256` | Expected zip hash. Wins over the in-code pin; for a custom URL with no pin, a sibling `.sha256` is used when unset |
| `PANDORA_MPV_AUTO_DOWNLOAD` | `1` lets playback fetch mpv on demand. **Off by default** — use the chip's **Set up audio** button or `pandora setup` |
| `PANDORA_MPV_ALLOW_UNVERIFIED` | `1` accepts a custom `PANDORA_MPV_URL` that publishes no checksum, at your own risk. Off by default: such a download is refused unless you set this or `PANDORA_MPV_SHA256` |

---

## Where things live

| Path | Contents |
|---|---|
| `<active profile>/auth.json` → `providers.pandora` | session token, device id, account — per profile (Spotify convention) |
| OS keychain (Windows Credential Manager / macOS Keychain) | the `pandora login` password, entry `Hermes pandora` / your account email (default) — shared by every profile of the OS user, never written to disk |
| `<active profile>/.env` | `PANDORA_EMAIL` + `PANDORA_PASSWORD` — only with the explicit `--save-to env` opt-in (the default refuses instead of writing plaintext) |
| `$HERMES_MANAGED_DIR/.env` | **optional** — the same two values here serve every profile, so one login covers all of them |
| `<launch home>/plugin-data/pandora/bin/` | downloaded mpv + its licenses (shared across profiles) |
| `<launch home>/plugin-data/pandora/diag.log` | cast/audio diagnostics (JSON lines, rotated) |
| `<launch home>/desktop-plugins/pandora/plugin.js` | the status-bar half, copied by the app |
| `<launch home>/plugins/pandora/` | the installed plugin (and `dashboard/` backend) |
| `<launch home>/plugins/pandora/scripts/full-wipe-pandora-plugin.ps1` | full-uninstall script — shipped in the package; `plugins remove` deletes it, so re-download from the repository if already uninstalled (see Uninstall) |

Credentials resolve per profile through Hermes's secret scope (`.env`, any
external secret source, and the managed env layer), with the OS keychain
entry as the password's built-in source — read directly by the plugin when
the scope has nothing, so a keychain login works with zero profile config.
A profile without a saved session re-logs in automatically on first use
when the credentials are resolvable — so with the managed env set once (or
one keychain login for the OS user), there is no per-profile login and no
shared session file. Each profile gets its own Pandora "device" id.

---

## Troubleshooting

**`hermes pandora` is not a command** — the plugin is installed but disabled.
`hermes plugins enable pandora` (and `hermes tools enable pandora`).

**The `pandora` toolset is missing from an older profile** — current Hermes adds
the toolset during install/enable. On a profile created before the plugin existed,
run `hermes tools enable pandora` once.

**`404 {"detail":"Plugin not found"}` in the chip** — the app is running a
profile whose `plugins.enabled` does not include `pandora`. Hermes executes a
user plugin's backend only in a profile that enabled it. Install/enable it in the
profile the app runs (`hermes -p <profile> plugins install … --enable`), or set
`plugins.isolation: host` if you deliberately run several profiles.

**The Plugins page says Pandora is installed, but the chip 404s** — that page
reflects the package (and the app-level desktop half), not whether the active
profile's backend loaded it. Check
`profiles/<profile>/plugins/pandora/plugin.yaml` and the profile's
`plugins.enabled`; a missing package or enable flag is the cause.

**The chip does not appear after installing** — two things can be missing.
The app copies `desktop/plugin.js` into `desktop-plugins/pandora/` at startup or
on **Rescan** (a store install does the copy itself) — but the desktop half is
an opt-in toggle, so the chip shows only once the **Pandora** entry is enabled
in **Capabilities → Plugins** for the profile the app is running. Flip that
switch and the chip appears live; no further restart needed.

**`503 The Pandora agent plugin is not loaded in this process`** — the dashboard
backend runs in the gateway, which v0.23+ isolates from plugin code. The plugin
self-loads its package for this case; if you still see it, restart the gateway.

**"No stations found" / the dashboard is empty right after capturing a
session** — the capture got Pandora's *anonymous* (guest) session, which
happens when the browser you ran the snippet in is not signed in to
pandora.com. The snippet detects this and refuses to send; sign in to
pandora.com in that browser, wait for the home page, and run it again.

**Login is blocked (PerimeterX / 403)** — Pandora occasionally refuses
scripted logins. Run `hermes pandora capture` and paste the printed snippet
into the console (F12) of your signed-in pandora.com tab — the browser POSTs
the session token straight to the plugin — or store the token by hand with
`hermes pandora import-session --token <token> --csrf <csrftoken cookie>`.

**"Session expired" / frequent re-sign-in** — Pandora invalidates idle
tokens after about 4 hours. As long as `hermes pandora login` was run (so
the password sits in the OS keychain, or in `.env`/the managed env layer
when the keychain is unavailable), the plugin re-logs in automatically on
the next 401 and you never notice. If `hermes pandora status` shows
`Creds: none`, no password is stored anywhere this profile can see — run
`hermes pandora login` once and every later expiry is handled on its own.

**"mpv is required for local playback"** — click **Set up audio** in the chip, run
`hermes pandora setup`, or set `PANDORA_MPV_PATH`. A failed download prints the URL
and expected hash; override with `PANDORA_MPV_URL` / `PANDORA_MPV_SHA256`. A custom
URL with no published checksum is refused until you set `PANDORA_MPV_SHA256` or opt
in with `PANDORA_MPV_ALLOW_UNVERIFIED=1`. If a replace fails because mpv is running,
the previous build is left intact — stop playback and set up again.

**No Cast devices listed** — the devices must be on the same LAN and reachable
over mDNS; make sure the speaker is awake and on the same Wi-Fi/VLAN. The list is
live: a device added after the browser started appears within a couple of seconds.

**Cast playback has no skip/thumbs on the device** — that is the Default Media
Receiver. The plugin controls playback from the chip; a custom receiver would add
on-device transport but is not shipped.

**Brief gap between tracks** — mpv runs with `--gapless-audio=yes`. A small gap
can remain because the next track's URL is only known after Pandora accepts the
end of the previous one.

**File logs stop on Windows** — Hermes' `concurrent-log-handler` needs `pywin32`;
without it the gateway's file logging can go quiet. The plugin writes
`plugin-data/pandora/diag.log` independently, and that is the file to check for
`dial` / `local_audio` / `cast_state_before` events.

---

## Security and privacy

- Credentials live only on your machine. By default `hermes pandora login`
  never writes the password to a file: it stores it in the OS keychain
  (Windows Credential Manager, entry `Hermes pandora` / your account email),
  which Windows encrypts with your own login, and reads it back from that
  same entry — through the Hermes secret source the plugin registers, and
  directly when the profile has no `secrets:` block configured (Hermes only
  pulls plugin secret sources for profiles that declare one). The session
  token lives in the profile's `auth.json`; `PANDORA_EMAIL`/`PANDORA_PASSWORD`
  are still honoured as optional env vars from the profile's `.env` or an
  external secret source, resolved via `agent.secret_scope.get_secret`.
  There is no silent plaintext
  fallback: when the keychain is unreachable the default `--save-to auto`
  refuses to store the password at all (the session still works until the
  token lapses); only the explicit `pandora login --save-to env` opts into
  the plaintext `.env` file. The plugin keeps no other credential
  store of its own and never touches another profile's files. `hermes pandora
  status` reports `Creds: keychain` (or `env`, with a `(from <source>)`
  suffix naming an external secret source). `hermes pandora logout` removes
  the session, the keychain entry and any stored `.env` lines. If you prefer
  a third-party-managed secret, use an external secret source (e.g. a
  Bitwarden-backed source); the value is then never written to a file at all.
- The plugin talks to pandora.com directly. No telemetry, no analytics, no
  third-party service.
- mpv is GPLv2+ and downloaded from the official `mpv-player/mpv` release; its
  license and third-party notices ship beside the binary and in `pandora/bin/`.
- PANDORA and related marks belong to Pandora Media, LLC. This project is
  unaffiliated.

---

## Legal

**License.** MIT — see [LICENSE](LICENSE). Use, modify, redistribute and sell it;
keep the copyright and permission notice with copies of the software. If you plan
to sell or relicense the project, note what MIT already permits: anyone who
receives the code may also use it commercially. A sale transfers the copyright
(and the right to relicense future versions); it does not withdraw MIT rights
already granted to anyone else.

**Trademarks.** PANDORA and related marks are trademarks or registered trademarks
of Pandora Media, LLC. All other trademarks are the property of their respective
owners.

**Not affiliated.** This is an independent client and is not affiliated with,
endorsed by, sponsored by, or supported by Pandora. The name and the word
"Pandora" are used only to say what the software interoperates with (nominative
use); no Pandora logo, artwork or audio is bundled or redistributed. Audio is
streamed from Pandora directly by your own player and is not stored by the
plugin.

**How it talks to Pandora.** The plugin signs in with your own account and calls
the same private web GraphQL endpoint that pandora.com's player uses. There is no
API key and no official partner access. Pandora's Terms of Use may not permit
third-party clients, so using this plugin is at your own risk — including the risk
that an account is rate-limited or actioned. The plugin does not bypass DRM or
plan limits: on-demand playback works only when your account's plan allows it,
and the ad items Pandora serves on ad-supported accounts are played, not stripped.

**"Fair use".** Fair use is a defence in US copyright law, not a permission a
notice can grant. What this project actually relies on is narrower and concrete:
it does not copy or redistribute Pandora's copyrighted content, it uses the name
only to identify compatibility, and it runs with the user's own credentials on
their own machine. That describes the design; it is not legal advice.

**mpv.** Local playback uses mpv, which is GPLv2+. The portable build is
downloaded from the official `mpv-player/mpv` release (`v0.42.0`, Windows
x86_64) and verified against the SHA-256 pinned in the code before it is
installed; the plugin never re-hosts the binary. Its license and third-party
notices ship beside the binary and in `pandora/bin/`. The MIT license above
covers this plugin, not mpv; mpv's source is available from its upstream
project.

**No warranty.** The software is provided "as is", without warranty of any kind,
as set out in the MIT license.
