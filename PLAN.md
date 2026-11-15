# Pandora Plugin for Hermes Agent — Project Plan

Owner: Daniel Bow (danie). Built by Hermes Agent.
Status: Phases 1–3 complete.
Phase 1: login → search → station → real audio (verified 2026-11-06).
Phase 2: station/playlist/collection editing + tier gating (live-verified, Free-tier
collect asymmetry documented). Phase 3: cast to Nest/Chromecast — live-verified on
all three of the user's devices (Nest Audio "Living Room speaker", Nest Hub "Kitchen
display", Cast group "Speakers"): real audio heard, PLAYING state, live-advancing
position, auto-advance on track end, clean stops. 52 tests passing. Synced to both
the default and `rob` profiles. Remaining open items: on-demand/Premium verification
(needs a Premium account), playlist-edit mutations (Premium-gated), token lifetime
under extended real use.

## 1. Goal

A Hermes plugin that lets the agent control the user's Pandora (pandora.com) music:
playback, search, stations, feedback (love/ban), and collections — via Pandora's
official GraphQL API, using the user's own Pandora account (email+password login).

User requirements (from chat):
- Playback: option B — plugin plays audio on this PC (local player, mpv).
  Option D (later phase): cast/stream to a speaker (Nest/Chromecast) like
  Pandora on a Google Nest Hub.
- Must work on ANY subscription tier (user is on Free; Premium unlocks on-demand).
- All capabilities: now-playing + play/pause/next, search & play, love/ban,
  on-demand (when tier allows).
- First use: `hermes pandora login` prompts for sign-in; a "No account? Sign up"
  line with a hyperlink below the prompt, which opens the browser to Pandora's
  sign-up page.

## 2. API research findings (verified 2026-11-05)

- Official GraphQL API, endpoint (partner): `https://ce.pandora.com/api/v1/graphql/graphql`
  with `Authorization: Bearer <token>`. The web player uses the same
  `v1/graphql/graphql` path on `https://www.pandora.com/api/` with `X-AuthToken`
  (session) + `X-CsrfToken` (cookie) headers. Same service family, same schema.
- Legacy JSON v5 API (`api.pandora.com/json/5/...`) is DEAD (host no longer
  resolves) — pydora/Pandora.js-era clients are obsolete. Do not use.
- Official partner program (developer.pandora.com) is approval-gated; we do NOT
  need it: the plugin authenticates as a normal listener via the web login flow.
- Login (scriptable, verified): `POST https://www.pandora.com/api/v1/listener/emailPassword`
  with JSON `{"username": <email>, "password": <pw>, "redirectPath": "/"}`.
  Validates email format ("not a valid email"), then credentials. Response sets
  the session (csrftoken cookie) and returns the auth token used as X-AuthToken.
- GraphQL surface (all documented at developer.pandora.com, captured locally):
  - `search(types: [SF,ST,TR,AL,PL,PC,PE,ART], query, pagination{limit,offset}) { items { id ...on T } }`
  - `playback.setSource(deviceUuid, sourceId, forceNonExplicit?)` → {id,type,current}
    (current: TrackItem{trackToken,audioUrl,interactions,feedbackValue,track{...}} or AudioAdItem)
  - `playback.current(deviceUuid, sourceId?)` → current item; also re-issues expired audioUrls
  - `playback.peek(deviceUuid, sourceId)` → next item (preloading)
  - `playback.pause/setStarted/setProgress(deviceUuid, sourceId, index, elapsedTime)` → status
  - `playback.setEnded(deviceUuid, sourceId, index, elapsedTime, reason: NORMAL|SKIPPED|...)` → status + next current
  - `playback.skip(deviceUuid, sourceId, index, elapsedTime, checkOnly?, targetIndex?)` → status + next
  - `playback.previous(...)` (Premium on-demand), `playback.replay(..., trackToken)` (Plus+),
    `playback.repeat(deviceUuid, sourceId, repeatMode: REPEAT_ALL|REPEAT_ONE|OFF)` (album sources)
  - `playback.shuffle(deviceUuid, sourceId, enabled)`
  - `feedback.setFeedback(targetId: "TR:..", sourceContextId: "ST:..", value: UP|DOWN, trackToken, deviceUuid, elapsedTime)` → status + current
  - `feedback.removeFeedback(...)` → status
  - `feedbacks(filter: {targetTypes: [TR], sourceContextTypes: [ST], values: [UP|DOWN]}, pagination)` → items
  - `collection(types: [ST,PC,PL,AL,TR...], pagination)` → items (stations, playlists, ...)
  - `recentFavorites(pagination)` → items (up to 20)
  - `listenerTemplate` → allowed search/collection types per tier (use to gate on-demand)
  - `entities(ids: [...])` → metadata lookup
  - `podcast(id, episodes(pagination), episodeGroups)`
- Playback semantics: playback is scoped to a DEVICE UUID we choose (stable per
  install). Free tier: stations + podcasts only, skip-limited, audio ads in
  queue (AudioAdItem). Audio URLs are short-lived (1h stations, 5min on-demand)
  → re-fetch via `playback.current` when mpv gets a 4xx/EOF.
- Error model: `errors[].message` ends with a `(CODE)` token (e.g.
  `(SOURCE_NOT_SET)`, `(NOT_SUPPORTED)`, `(BAD_USER_INPUT)`); match on code.

## 3. Architecture

```
hermes pandora login   ──> emailPassword API ──> auth token + csrftoken cookie
                                      │ saved to auth.json (providers.pandora)
                                      ▼
pandora_client.py (httpx GraphQL, X-AuthToken/X-CsrfToken, 401 → re-login)
        │
pandora_tools.py ──> pandora_playback / search / stations / feedback / collection
        │
pandora_player.py (mpv via IPC pipe; tracks queue position; reports
                   setStarted/setProgress/setEnded to API; refreshes expired URLs)
```

- Local player: mpv (portable, downloaded into plugin's bin/), driven over its
  IPC (Windows named pipe `//./pipe/hermes_pandora`). Handles: play URL,
  pause/resume, seek, volume, track-end detection (watch-property change),
  audio ads (played by default on Free — keep the stream ad-supported as the
  account expects).
- Device identity: stable UUID derived from Hermes install_id, persisted in
  auth state.
- Tier gating: `listenerTemplate` query tells us allowed types; on-demand
  (TR/AL/PL) actions on Free return a clean "requires Premium" message
  (same UX as the Spotify plugin's tier handling).

## 4. Tools (toolset `pandora`, opt-in)

1. `pandora_playback` — actions:
   - `play` (source_id or auto: last source) — sets source on our device, starts mpv
   - `now_playing` — track name/artist/album/art, station, position, state
   - `pause` / `resume` / `stop`
   - `next` (skip; respects skip limits, reports remaining skips on error)
   - `previous` / `replay` / `set_shuffle` / `set_repeat` / `set_volume`
2. `pandora_search` — query, types (auto by default), limit → results list with ids
   (SF stations, ST, TR, AL, PL, PC, ART)
3. `pandora_stations` — `list` (collection ST), `play` (by station name or id),
   `recent` (recentFavorites), `thumbprint`/`shuffle` station shortcuts,
   `create` (station from seed ids), `add_seed`/`remove_seed`, `rename`
4. `pandora_feedback` — `love` / `ban` / `undo` (on current track or trackToken)
5. `pandora_collection` — `list` by type, `recent_favorites`,
   `favorite`/`unfavorite` (by id or name; Free tier can remove ST but only
   re-collect via SF factory ids)
6. `pandora_playlists` — `list`/`create`/`add`/`rename`/`set_items` (Premium
   feature; free accounts get a clear tier message via listenerTemplate gating)

All tools return a shaped "not signed in — run `hermes pandora login`" error
when auth is missing (Spotify pattern).

## 5. CLI (`hermes pandora ...`, via ctx.register_cli_command)

- `hermes pandora login` — prompts email + password (getpass). Prints below the
  prompt: "No account? Sign up: https://www.pandora.com/sign-up" (URL also
  printed as a hyperlink line; when a GUI is available the sign-up page is
  opened in the default browser). Stores credentials + session token + device
  UUID in auth.json (providers.pandora), like Spotify's PKCE state.
- `hermes pandora status` — signed in as X, tier, device id, last login,
  player state.
- `hermes pandora logout` — clears credentials + token (calls API logout best-effort).
- Re-auth: token expires / 401 → auto re-login from stored credentials;
  if that fails, tools/CLI say "run `hermes pandora login` again".

## 6. Files

```
pandora-plugin/
  PLAN.md                 (this file)
  pandora/
    __init__.py           register(ctx): tools + CLI command
    plugin.yaml           manifest (standalone, toolset pandora)
    pandora_auth.py       login/status/logout, token store, re-auth
    pandora_client.py     httpx GraphQL client + error mapping
    pandora_player.py     mpv lifecycle + IPC + track-end watcher
    pandora_tools.py      tool handlers + schemas
    pandora_cli.py        `hermes pandora` subcommands
    bin/                  mpv.exe (downloaded once)
  tests/
    test_client.py, test_auth.py, test_tools.py (mocked HTTP)
```

Install: copy `pandora/` into `~\AppData\Local\hermes\plugins\pandora`,
`hermes plugins install/enable` + `hermes tools enable pandora`.

## 7. Phases

- Phase 1 (this build): plugin skeleton, auth CLI with sign-up link, GraphQL
  client, local mpv player, tools 1–5 (core actions), tests.
- Phase 2: progress heartbeat (setProgress), expired-URL auto-refresh polish,
  on-demand (TR/AL/PL) when Premium, shuffle/repeat on albums, playlist edits.
  DONE 2026-11-06: playlist/station editing + tier gating (live-verified, see §9
  item 5). Remaining: on-demand verification (needs Premium), shuffle/repeat on
  album sources.
- Phase 3 (option D): speaker output — cast stream URL to Chromecast/Nest
  (python chromecast) or pipe to a Sonos via SoCo; `pandora_devices` tool.

## 8. Risks / open items

- RESOLVED: sign-up URL is https://www.pandora.com/account/register (the SPA's
  "Sign Up" nav link); /sign-up and /signup 404. Sign-in: /account/sign-in.
- RESOLVED: mpv 0.42 portable (shinchiro build) shipped in `pandora/bin/`
  (Windows x86-64); verified playing an https audio stream locally, with
  track-end detection reporting `setEnded` correctly.
- RESOLVED: Windows named pipes are synchronous handles — a blocking read locks
  out writes on the same handle (this hung the first build). The player opens the
  pipe with `os.open` + `os.set_blocking(fd, False)` and polls non-blocking.
- OPEN: live session not yet validated — needs `hermes pandora login` with the
  user's credentials. Biggest unknowns: the exact login response shape (handled
  leniently by `_find_token`), whether the web-session GraphQL accepts all the
  documented partner projections (mitigated by the optional-field retry), and
  the web session token's lifetime (mitigated by credential re-login).
- Tier-gated actions (previous/replay/repeat/shuffle; on-demand sources) return
  Pandora's own restriction errors, surfaced verbatim.
- Using the web API with a custom device is the same behavior as the web player
  (which is a custom client); the account is the user's own. ToS note in README.
- CORS-free direct HTTP is fine for the plugin; no browser is involved at runtime.

## 9. Session state (resume here)

Source tree: `C:\Users\danie\pandora-plugin` (`pandora/` package, `tests/`, `PLAN.md`).

Live installs (synced via `bash scripts/dev-sync.sh`, which copies
into BOTH):
- `C:\Users\danie\AppData\Local\hermes\plugins\pandora` (default profile)
- `C:\Users\danie\AppData\Local\hermes\profiles\rob\plugins\pandora` (rob profile)

IMPORTANT profile fact (discovered 2026-11-06): the desktop agent session runs with
`HERMES_HOME=C:\Users\danie\AppData\Local\hermes\profiles\rob` — plugin discovery,
`hermes pandora` CLI, `hermes tools enable`, auth.json/.env are ALL per-profile.
The plugin was originally installed only in the default profile, invisible to the
agent. Fixed: plugin copied into the rob profile's plugins dir, `hermes plugins
enable pandora` + `hermes tools enable pandora` run in the rob profile (both ✓;
`hermes plugins validate` passes — warnings only: bundled mpv binaries, and
catalog-rule-9 notes for the `hermes_cli.auth` private-import seam, same convention
as the Spotify plugin). Credentials/session state therefore live in
`profiles\rob\.env` + `profiles\rob\auth.json` for the agent's tools. If the user
logs in from a plain terminal (default profile) instead, mirror the `PANDORA_*`
lines into the rob `.env` afterwards.

Tests (2026-11-06): `cd ~/pandora-plugin && PYTHONPATH="<path-to-hermes-agent>" python3 -m pytest tests -q`
→ **41 passed** (31 before Phase 2 editing; 10 new tool tests). Notes: use python3
(3.13, WindowsApps) + hermes-agent SOURCE on PYTHONPATH — the hermes venv python
lacks pytest; `ruamel.yaml` was pip-installed to python3.13's user site for the
hermes_cli.auth import chain. `python` (hermes venv) has httpx but not pytest.

Rewrite completed 2026-11-06 (auth is current with Pandora's v1/auth API):
- `pandora_auth.py`: login via `POST /api/v1/auth/anonymousLogin` (gets
  authToken/csrftoken over plain HTTP) → `POST /api/v1/auth/login` (JSON
  {email,password,csrfToken}). PerimeterX detection: 403 `1215` → raise with
  guidance to use `hermes pandora capture` (form-POST fallback + browser capture).
  Placeholder `***` password is rejected with a clear message instead of a real
  call. New: `login_url()`, `import_session(token, csrf, username)`, `login()`
  takes `password=None` → CLI getpass path. `relogin()` uses stored credentials.
- `pandora_cli.py`: subcommands `login` (getpass, sign-up link printed),
  `capture` (loopback server 127.0.0.1:18642 with a pre-bind check so a stale
  server is detected and reported), `import-session`, `status`, `logout`.
- `tests/test_auth.py`: rewritten to match (FakeClient fixture with a
  ClientFactory callable; covers anonymousLogin→login, PerimeterX 403,
  placeholder password, import_session, login_url, request shapes).

Pending (next actions, in order):
1. ~~USER ACTION: run `hermes pandora login`~~ DONE 2026-11-06 — user logged in via
   the in-app terminal (rob profile); session stored in profiles/rob auth.json.
2. ~~Headless validation~~ DONE 2026-11-06 — all PASS via the plugin's own client
   methods (scratch `pandora_validate.py`): listenerTemplate, search("Adele"),
   collection(ST), playback_set_source, playback_current returned a real streaming
   audioUrl. Live schema fixes applied to `pandora_client.py`:
   - `listenerTemplate` requires `template: DEFAULT` (only enum value).
   - search/collection `types` args are ENUM lists → bare tokens `[SF, ST, ...]`,
     not quoted strings (new `_enums()` helper).
   - Artist search type is `AR` in the live schema (not `ART`; `ART` kept as alias).
   - `setSource` returns `IPlaybackSource` (id/type/current) — item fragments can't
     be spread on it; first item is projected via `current { TRACK_SELECTION }`.
   - Account tier: FREE (search/collection = PC,PE,SF,ST / PC,PE,ST).
   `hermes pandora status` now reports clean signed-in state, no warnings.
3. ~~Play actual audio through the plugin player~~ DONE 2026-11-06 — `pandora_listen2.py`
   drove `PandoraPlayer.play_source("SF:17231:21727")` (Adele station factory):
   resolved to ST:0:98645986368314920, played "Make You Feel My Love" (Adele,
   212s), mpv `position_seconds` advanced 0→30 in real time, clean stop+shutdown.
   **Phase 1 complete end-to-end: login → search → station → real audio.**
   Remaining: Phase 2 (on-demand for Premium, playlist edits, progress polish)
   and Phase 3 (cast to Nest/Chromecast — option D). Note: pandora tools are
   enabled for the agent but only load in a NEW session (gateway tool registry
   is fixed at session start); until then, drive playback via
   `pandora.pandora_player.PandoraPlayer` directly.
4. Watch token lifetime in real use (open item): on 401 → relogin from stored
   credentials; if credentials also fail, surface the capture flow
   (`hermes pandora capture`).
5. Phase 2 open items — DONE 2026-11-06 (all live-verified on the Free account):
   - Token lifetime: re-login from stored credentials verified live in the rob
     profile (listenerTemplate succeeds after relogin); extended-use watching
     continues as item 4.
   - Progress heartbeat: `pandora_player.py` now adjusts `started_at` on resume
     so paused time is excluded from setProgress/setEnded reports.
   - Station editing (new client methods + `pandora_stations` actions
     create/add_seed/remove_seed/rename): full cycle verified LIVE —
     createStationFromSeeds([AR:269367]) → ST:0:117990793947406761,
     addStationSeed(AL:145677) OK, removeStationSeed OK, setStationDetails
     rename OK, uncollect(delete) OK. Test station deleted; account net-zero.
   - `pandora_collection` favorite/unfavorite: collect()/uncollect() verified.
     DISCOVERED Free-tier asymmetry: uncollect accepts ST ids but collect only
     accepts SF/AL/AR/TR/PC/PE/PL (server error: "Only the following types can
     be collected: ..."). Incident during test: "60s French Pop Radio"
     (ST:0:3421411669827148090) was uncollected and could not be re-collected
     by ST id — restored via its factory collect(SF:18245:802), verified back in
     the collection (50 stations). The tool docs tell the model to prefer SF ids.
   - `pandora_playlists` (new tool, list/create/add/rename/set_items):
     createPlaylist/addToPlaylist on Free fail server-side with a generic
     "An error occurred." (no useful code). Tool layer detects the missing PL in
     listenerTemplate.collectionTypes and returns a clear
     "Playlists require a Premium Pandora account" message instead.
     Premium-path behavior (real playlist CRUD) remains unverified on this
     account.
   - Tests: 31 → 41 (10 new tool tests: station editing, favorites, playlist
     tier gating + premium-path fakes). `PYTHONPATH=.../hermes-agent python3 -m
     pytest tests -q` → 41 passed. Synced to both profile installs.
6. Phase 3 (next): cast to Nest/Chromecast. Needs: device discovery on the
   user's network (which Cast devices exist), chromecast pip package choice
   (castv2/pychromecast), URL-handoff design (short-lived Pandora URLs vs
   Cast's 24h limit; re-cast on expiry), and a `pandora_devices` tool
   (list/switch output). Also verify on-demand (TR) playback behavior on Free
   when the user next plays a specific song.
7. Phase 3 DONE 2026-11-06: cast to Nest/Chromecast, live-verified on all three
   of the user's devices.
   - Stack: pychromecast 14.1.1 (runtime venv), `pandora/pandora_cast.py`
     (discovery + case/whitespace-insensitive name matching + media control +
     status), `pandora_devices` tool (list/set/status), player `output` state
     routing controls through the cast path.
   - Verified LIVE (real audio heard by user on each): Nest Audio "Living Room
     speaker" (192.168.0.173), Nest Hub "Kitchen display", Cast group "Speakers"
     (group, 192.168.0.232:32071). Each: connected, PLAYING, position advancing
     linearly, auto-advance on track end (media_session_id steps one-per-track,
     no runaway), clean stop.
   - Runaway auto-advance fix: the pre-load IDLE the device pushes before a new
     media load "starts" was being treated as a track end, so each end re-loaded
     before the device finished buffering — a self-sustaining spin (player raced
     to index 121+ while the device stayed IDLE). Fixed with a `_cast_was_active`
     flag: IDLE is treated as track end ONLY after the device has reported
     PLAYING/BUFFERING since the last load.
   - pychromecast v14 quirks (all handled in `pandora_cast.py`):
     * `wait()` returns None → poll `socket_client.is_connected` on a deadline.
     * `Chromecast.close()` renamed `disconnect()` → `_cc_close()` helper.
     * `is_connected` moved to `socket_client` → `_cc_connected()` helper.
     * browser stores zeroconf as `.zc` (not `.zeroconf`).
     * `CastInfo` requires `cast_type` and `manufacturer` (pass None).
     * media controller: `play_media(...)` (not `load()`), and
       `media_controller.status` is NOT refreshed on each push — pushed statuses
       only reach registered listeners. Status listener protocol is OBJECT-based:
       v14 calls `listener.new_media_status(status)`, so the capture must be an
       object (registering a bare function → AttributeError).
     * Devices push MediaStatus only on state TRANSITIONS (no periodic
       heartbeats) and v14's MediaStatus omits `play_duration`/`metadata` on many
       pushes. So live `current_time` is computed by local extrapolation: baseline
       on each push, advance the clock while PLAYING, clamp to the loaded
       duration, re-sync on the next push. Volume read-back is unreliable on
       Nest Audio, so `status()` falls back to the last volume we commanded.
   - Tests: 41 → 52 (cast discovery/matching/controls + player cast routing +
     pre-load-IDLE guard + object-listener). Synced to both profile installs.
8. Bundled usage instructions shipped 2026-11-06 (so any installer's AI gets
    them, not just danie's personal skill):
    - NEW `pandora/skills/pandora-usage/SKILL.md` — a plugin-bundled skill
      (registered as `pandora:pandora-usage` for every installer) carrying the
      playback policy: on-demand (TR/AL/PL) is Premium-only; below Premium, a
      song/artist request falls back to an existing artist station (list/play)
      else create from the artist's `AR:` seed (search ART → create → play) and
      tell the user; NEVER auto-skip in a loop — leave the station playing and
      ask before skipping (Free/Plus skip quota); sign-in via `hermes pandora
      login` only; output routing via `pandora_devices`.
    - Short tier reminders added to the `pandora_playback`, `pandora_search` and
      `pandora_stations` tool descriptions (visible at tool-selection time).
    - `plugin.yaml` provides_tools: added `pandora_playlists` (fixes the doctor
      WARN "registration adds tool 'pandora_playlists' not listed in
      provides_tools").
    - `scripts/dev-sync.sh` now also copies `README.md` and `skills/` to both live installs;
      README gained a "Playback policy" section.
    - PITFALL (cost ~20 min): plugin-bundled skill frontmatter validation
      (`_valid_skill_frontmatter` / diagnostics in `hermes_cli/agent_plugins.py`)
      requires `metadata` to be a FLAT string→string map — nested
      `metadata.hermes.tags: [...]` produces `metadata must map string keys to
      string values` and the skill is dropped from registration. On-disk profile
      skills accept rich metadata; plugin skills do not. Use `metadata: {tags:
      "a, b, c"}`.
    - Verify skill discovery from a scratch process: import
      `hermes_cli.agent_plugins._discover_skills(Path(plugin_root), diags)` —
      both live installs report `pandora-usage` with no diagnostics.
    - Tests: 53 passing (Plus/replay pass). Synced to both profile installs.
9. Session notes 2026-11-06 (live playback debugging, also in the rob profile
    skill `pandora-plugin` → "Player / IPC debugging"):
    - `_write_bytes` in `pandora_player.py` retries `BlockingIOError` forever
      (no deadline) — a wedged mpv IPC pipe hangs a driver silently (no log
      after mpv launch). Diagnose: open the pipe yourself, `get_property
      idle-active` (true = loadfile never arrived).
    - The named pipe is SINGLE-CLIENT and per-name: stale client handles from
      killed processes wedge the shared `hermes_pandora` name — scratch drivers
      must use a fresh pipe name (monkeypatch
      `pandora_player.IPC_PIPE_NAME`; read at call time) and kill BOTH the
      driver python and its mpv on restart.
    - A last-resort minimal player works around a wedged plugin player: bundled
      `bin/mpv.exe` + `--input-ipc-server=<fresh pipe>`, deadline-capped IPC
      writes, reader thread, `loadfile <audioUrl>` per item, advance via
      `playback_ended` + `playback_current`, command-file protocol
      (NEXT/PAUSE/RESUME/STOP) — proven live (Adele Radio played this way).
    - Scratch-process gotchas: run ad-hoc pipe scripts with `python3` (3.13) —
      the hermes venv `python.exe` is a degraded shim missing `os.set_blocking`;
      a bare scratch process that may re-login must first call
      `set_secret_scope(build_profile_secret_scope(<profile home>))`.
    - Selection-set GraphQL validation errors (`Cannot query field "X" on type
      "YResponse"`, seen on `skip`/`setEnded`) are schema-projection bugs —
      introspect first; a clean scratch client can behave differently from the
      long-lived tool process (stale in-process state). OPEN: `SkipResponse`
      projection fix not yet applied to `pandora_client.py` (see scratch probes
      in the rob profile cache).
10. Release hygiene + chip diagnostics 2026-11-12 (pre-publication pass):
    - No profile coupling anywhere in the package: greps for a profile name,
      `C:\Users`, `AppData` and `/profiles` path building return nothing under
      `pandora/**`; home resolution stays on `get_hermes_home()`,
      `get_default_hermes_root()` and `get_provider_auth_state()` (whose store
      already falls back from the profile to the global root). The only
      personal strings left in the tree were documentation.
    - README (repo root and the shipped `pandora/README.md`) 404 explanation
      now says "when the app runs a named profile" instead of one person's
      profile name; PLAN.md's test command uses
      `PYTHONPATH="<path-to-hermes-agent>"`.
    - `sync.sh` → `scripts/dev-sync.sh`: DEV-HELPER header (not for end users),
      repo root derived from `${BASH_SOURCE[0]}`, `SRC`/`ROOT` from
      `PANDORA_DEV_TREE` / `HERMES_ROOT` with Windows-then-`~/.hermes`
      autodetect (exit 2 with a message when neither exists), skips
      dot/tombstone profile dirs, and warns before overwriting a target that
      carries `.hermes-origin.json` / `.hermes-catalog.json` provenance.
      `bash -n` clean; guards exercised with a bogus `PANDORA_DEV_TREE`
      (exit 2, nothing written) and with `HERMES_ROOT` overridden.
    - Desktop half: the 404 banner now names the profile the request was
      scoped to and prints the exact fix. `host.state.profile` ("profile the
      live gateway is routed to" — the scope `ctx.rest` carries) feeds
      `notInstalledMessage(profile)`, kept pure between
      `BEGIN/END not-installed-message` markers so it tests without the app.
      List rows reworded to `Not available in profile "<name>"`. Empty
      profile → no `-p` flag (asserted, not assumed). Verified with a node
      harness over 5 profile cases plus an ESM `node --check`; the renderer
      loads the file with no load failure in `logs/desktop.log`.
    - PITFALL (the release trap): a user plugin's dashboard API is mounted per
      profile while the desktop chip is app-level, so
      `hermes plugins install` without `-p` lands in the launch (default) home
      and the chip answers 404 in the profile the app actually runs. Store
      installs target the active profile and are unaffected; CLI users must
      pass `-p <their profile>`. Proven route state after a correct install:
      `GET /api/plugins/pandora/state` → 200 with `logged_in: true`, `volume:
      70`, real stations — verified by mounting `dashboard/plugin_api.py`
      under a throwaway dashboard with `HERMES_DASHBOARD_SESSION_TOKEN`
      (gateway tickets are purpose-bound and not mintable from the CLI).
    - PITFALL: `hermes plugins validate <dir>` is NOT read-only in this
      install — it ran a source-update dependency pass, stopped the running
      desktop app to free the build output and rebuilt it. Don't run it
      mid-session; a rebuild restarts the app under you.
11. Kill-on-close across app exit 2026-11-12:
    - The full uninstall exposed the gap: mpv's kill-on-close job is owned by
      the GATEWAY process, which outlives the Desktop window, so closing the
      app left an idle `mpv.exe` alive and a full wipe stranded on its locked
      files. Closing the app must kill the player; shipped:
      a) Desktop half: `register()` listens for `pagehide`/`beforeunload` and
         fires a fire-and-forget `POST /shutdown` (never awaited — the
         renderer dies right after; Chromium's network service still hands
         the request to the gateway, a separate process).
      b) Backend: new `POST /api/plugins/pandora/shutdown` calls
         `player.shutdown()` — `stop()` alone only silences mpv and leaves
         the process running — and invalidates the state cache. The 503 for a
         process without the plugin propagates unchanged; a teardown error
         is reported as `{"ok": false}` instead of raised.
      c) Wipe script: stops the plugin's own mpv (matched by exe path under
         `plugin-data\pandora\bin`) before deleting, so it can never strand
         the three locked files again.
    - Tests: 4 new in `tests/test_dashboard_shutdown.py` (teardown called,
      cache invalidated, 503 propagated, failure reported).
    - Full wipe run 2026-11-12 while the desktop app was open: the mpv kill
      worked (stopped pid 11712, `plugin-data\pandora` + `desktop-plugins`
      deleted), but the running app re-provisioned within minutes (desktop
      half re-copied at +4 s from the still-locked plugin tree, mpv build
      re-downloaded at +2 min by the still-running backend), and the
      leftover root-home gateway + its plugin host locked
      `plugins\pandora`. Added a pre-flight warning when Hermes.exe is
      still running; deterministic finish = close app → `hermes gateway stop`
      → re-run.
    - 2026-11-13 — wipe script moved to the repo root `scripts/`: the catalog
      playbook forbids a full-wipe utility inside `subdir` (a packaged copy is
      deleted by the uninstall it exists for, which a tester hit). Docs now
      download the raw file from `main`; the script is location-independent.
12. 2026-11-15 — ROLLBACK to password-based auth (v0.5.0): see §13. The
    year-long SSO-token design (§11–§12, v0.4.0) is abandoned by user
    decision — `connect`/`remint` removed, `login` (keychain-first password
    storage, Windows Credential Manager) is primary again, `keyring>=25`
    became a declared dependency (no user install needed). 129 tests
    green. tinker's flat install updated in place; pending user step:
    `hermes -p tinker pandora login` (getpass) so the password lands in
    Credential Manager and 401s self-heal.

## 10. Keychain credential storage (IMPLEMENTED 2026-11-15 — PRIMARY password store as of §13; see the implementation record at the end of this section)

Goal: stop persisting PANDORA_PASSWORD in plaintext in profile `.env`
(spotted in the 2026-11-13 audit: 6 plaintext copies incl. 5 stale `.bak`
files, plus a `CodexSandboxUsers` read ACE on the profile dirs) while keeping
the UX identical: `hermes pandora login` getpass flow, automatic re-login on
401, `status` provenance line.

### Why the password must exist at all
Pandora has no listener OAuth: login is always email+password
(`/api/v1/auth/login`), sessions expire on ~4 h inactivity, and PerimeterX
intermittently blocks scripted logins → credentials must resolve
non-interactively at any time. Spotify's PKCE model is NOT available here;
the goal is "password out of plaintext files", not "no password anywhere".

### What Hermes core already provides (verified in source, Nov 2026)
- `agent/secret_sources/` — pluggable external secret sources; builtins:
  OnePassword (`op`), Bitwarden Secrets Manager (`bws`), `command` helper
  (POSIX-only — resolves nothing on Windows). Config: `secrets:` in
  config.yaml (mapped: `env: {PANDORA_PASSWORD: "op://..."}` or bulk
  KEY=VALUE blob). Values merge into the per-profile scope in
  `build_profile_secret_scope()` → `get_secret()`; provenance via
  `secret_source_label()` — `pandora_auth.credential_source()` ALREADY
  prints `(from <source>)`, and plugin.yaml already advertises "or your
  secret source". **Zero-code option: a user with 1P/BW maps the var and
  deletes the `.env` lines.**
- `agent/vault_keychain.py` — OS keychain wrapper over the `keyring` package
  (Windows Credential Manager / macOS Keychain / KWallet). Refuses
  non-keychain backends (`keyring.backends.fail|null`, `keyrings.alt`) and
  raises `KeychainUnavailable`; `keyring` is the optional `keychain` extra
  (NOT installed in the agent venv on this machine).
- `PluginContext.register_secret_source()` — catalog plugins register their
  own `SecretSource` (name/shape/config_schema/fetch; never raises, never
  prompts; wall-clock timeout enforced) with NO core change.
- Vault (`agent/vault_store.py`): encrypted local vault, key in file
  (default; same boundary as `.env`) or OS keychain (`vault.key_storage:
  keychain`) — workable but a bespoke read path; the keychain SOURCE is the
  cleaner seam.

### History (do not regress)
710135a originally stored the password in a Windows DPAPI blob → removed by
4de1548 in the secret-scope unification ("credentials resolve ONLY through
Hermes's secret scope"). Below is the cross-platform successor (keyring,
not a raw DPAPI blob) and keeps the single-resolution-path principle.

### Recommended design: plugin-registered OS-keychain secret source
1. New `pandora/pandora_keychain_source.py`: `SecretSource` subclass,
   `name="keychain"`, `shape="mapped"`
   (`secrets: keychain: {enabled: true, env: {PANDORA_PASSWORD: <account>}}`).
   `fetch()`: `keyring.get_password(service, account)` per mapped var;
   guards copied from `agent/vault_keychain.py` (ImportError / non-OS
   backend / no answer → shaped `FetchResult` failure, never raise/prompt).
   Entry coordinates: service `"Hermes pandora"`, account = email → ONE
   entry shared by all profiles of the same OS user (one login covers all
   profiles, like the managed layer did; keychain is per-OS-user).
   Registered via `ctx.register_secret_source()` in the plugin entrypoint.
2. `save_credentials()`: keychain reachable → store there and
   `remove_env_value` the `.env` lines; else current `.env` behavior.
   `hermes pandora login` gains `--save-to keychain|env|auto` (default
   auto). `credential_source()` reports `keychain` / `env (...)` / `none`.
3. `relogin()`: unchanged — `get_secret()` resolves the keychain value
   through the hydrated scope; no in-process keyring reads.
4. Migration: first `status`/`login` after upgrade notices `.env`-stored
   creds + available keychain → one-liner; `hermes pandora migrate` (or y
   at the prompt) writes the keychain entry and deletes the `.env` lines.
5. `logout --clear-credentials` and the wipe script also delete the keychain
   entry (suppress `PasswordDeleteError`).
6. Deps: prefer LAZY `import keyring` on the keychain path only (core's
   pattern; no new hard dependency for catalog installers) — document
   `hermes pm install --extra keychain` in the README keychain section.
   Headless Linux (no Secret Service) → `.env` fallback, as today.
7. Tests: fake keyring backend (mapped shape, read/write/delete), guard
   cases (no keyring package, fail backend, login-time fallback to .env),
   migration, wipe cleanup, end-to-end scope hydration
   (`build_profile_secret_scope` with the source applied).

### Security properties (calibrated, for the docs)
- No plaintext password on disk: closes sync/backup/copy/stale-`.bak`
  leaks and file-read paths by other local principals (e.g. the
  `CodexSandboxUsers` ACE found 2026-11-13). At rest on Windows the entry
  is DPAPI-protected inside Credential Manager.
- Code running as the SAME OS user can still read it via the keyring API —
  the process-level boundary is unchanged (same as `.env` today); the store
  raises the bar for file-level leaks, and the OS-keychain variant adds
  per-OS-user isolation for multi-user boxes.
- Escape hatch stays documented: capture-only (`hermes pandora capture`,
  no stored password at all) costs a manual re-capture per ~4 h inactivity.

### Open questions (resolve before implementation)
1. Scoped source registration from a CATALOG plugin: how the config section
   name interacts with `secrets:` when the source is plugin-scoped —
   scratch-test in a dev profile before writing the source class.
2. Lazy import vs hard `keyring` dep (see item 6) — check what
   `plugins install --yes-deps` does with optional deps.
3. Fetch is once per process per home: a password rotated in the keychain
   mid-session applies after the next gateway restart (acceptable; document).
4. (Moot as primary: ToS constraint below rules out third-party PMs. The
   keychain design itself remains the fallback if token-only UX is
   rejected.)

### IMPLEMENTATION RECORD (2026-11-15) — shipped, with three design deltas

User decision: fall back to the OS keychain password store rather than
re-fight Chrome's app-bound encryption (the capture path stays primary;
the keychain makes 401s self-heal even if the SSO re-mint fails).

Shipped in commit `8063ee8`:

| Piece | Where |
|---|---|
| Storage ops (`store/fetch/delete`, entry `Hermes pandora` / email) | `pandora/pandora_keychain.py` |
| Secret source (`name=pandora_keychain`, bulk) | `pandora/pandora_keychain_source.py` |
| Registration (`ctx.register_secret_source`, guarded) | `pandora/__init__.py` |
| `--save-to auto\|keychain\|env` (default `auto`) | `pandora/pandora_cli.py` `cmd_login` |
| Keychain-first `save_credentials`; entry removed by `logout` | `pandora/pandora_auth.py` |
| 17 tests | `tests/test_keychain.py` (+ hermetic keychain block in `tests/test_credentials.py`) |

Deltas from the original plan (all deliberate):

1. **Bulk shape, not mapped.** The plan assumed the user would write
   `secrets: pandora_keychain: {env: {PANDORA_PASSWORD: <account>}}`.
   That is pointless for a fixed one-entry store the plugin itself writes:
   the binding is not a user choice. The source is bulk-shaped, always
   enabled (`is_enabled` → True with no config section), and yields nothing
   until an entry exists for the profile's email — zero user configuration,
   capture-only installs unaffected.
2. **Entry account = the email** (`default` when unknown); the email comes
   from `PANDORA_EMAIL` or the provider state's `username`, both already
   resolved by `pandora_auth._secret`. One entry shared by all profiles of
   the OS user, same coverage the managed env layer gave.
3. **Explicit Windows-backend fallback.** Measured on this machine: a stray
   `PYTHONPATH` (an Odoo install venv) shadows `cffi`, so keyring's
   Windows dependency import raises and auto-selection lands on
   `keyring.backends.fail.Keyring`. Core's `os_keyring()` correctly refuses
   it; the plugin then probes `WinVaultKeyring` explicitly with a
   write/read/delete and only uses it once proven (and calls
   `keyring.core.set_keyring` so the rest of the process agrees).
   Verified for real: clean env → `Windows WinVaultKeyring`, store/fetch/
   delete round trip OK; polluted env → safe degradation to `.env` with
   `available()` naming the `fail` backend.

Hard requirements kept from the plan: getpass UX unchanged; non-interactive
re-login unchanged (relogin resolves the password through the scope, so the
keychain and `.env` paths are indistinguishable downstream); `logout` +
wipe delete the entry; `status` reports `Credentials: keychain`; the
fetch-once-per-process caveat stands (a rotated password applies on the
next gateway start).

## 11. ToS constraint + token-only design + 48h token-lifetime experiment (2026-11-13/14) — SUPERSEDED by §13 (kept as the history of the abandoned year-long-token design)

### Constraint (user-stated, 2026-11-13)
Pandora ToS: credentials must NOT be stored with a third party.
- Rules out the `op`/`bws` secret-source options entirely.
- OS keychain (§10) is LOCAL/first-party (Windows Credential Manager,
  DPAPI-protected) — still ToS-compliant, but no longer the preferred shape.
- Strongest position: **store no password at all** — session token only.
  A session token is the same class of material the official web app keeps
  in localStorage; it is revocable (sign out on pandora.com) and is not an
  account credential (email/password) under any reasonable ToS reading.

### Primary design: token-only (no password stored anywhere)
1. Primary auth = `hermes pandora capture` (existing flow): user signs in
   in their own browser; plugin copies `loginAuthToken` + `csrftoken`
   (Lithium SSO cookies) from localStorage/cookies. Password is typed into
   pandora.com only — never seen or stored by any tool.
2. Keep-alive: scheduled lightweight API ping (e.g. listenerTemplate)
   ~every 3h while the gateway/machine is ON — resets Pandora's
   inactivityTimeout (14400 s per the plugin docstring from an earlier
   probe) so the session stays alive indefinitely while the machine is up.
   (Web app equivalent: an open tab polls the API continuously.)
3. Failure mode: machine off/idle > ~4h → stored token stale (401) → next
   action prompts ONE re-capture (~2 min in the user's own browser). This
   is the honest cost of token-only; it mirrors the web app, whose own
   sessions also expire and ask for re-login after long absences.
4. `logout`/wipe deletes the stored token; signing out on pandora.com
   revokes it server-side.

### Evidence gathered 2026-11-13/14 (calibrated)
- tinker log: 5 password re-logins in one day (00:30, 01:26, 09:43, 11:57,
  13:46 local) — API password-flow tokens demonstrably do not survive
  multi-hour inactivity on this box.
- Baseline probe 00:19 UTC: token obtained 21:46 UTC (2.7 h old) →
  listenerTemplate HTTP 200 (token alive at 2.7 h).
- Fresh (no-login) browser probe of pandora.com: auth via SESSION cookies
  (`lithiumSSO:pandora.prod`, csrftoken = session cookie) + PerimeterX
  device cookies (`_px3`, `pxcts`, `_pxvid`); NO long-lived persisted auth
  cookie — so the web app's "stays signed in" also relies on live
  sessions/localStorage, and long absence there means re-login too.
  (User's real Chrome profile was locked/running — could not read their
  actual localStorage token age; the +26 h probe below covers the
  equivalent question on the API side.)
- RESOLVED by the 48 h experiment (see below): inactivityTimeout
  invalidates the AUTH TOKEN itself — a frozen token 401'd on
  listenerTemplate (no device state involved) after a 7 h idle gap past
  the 14400 s timeout. Raw tokens die; the SSO-cookie re-mint is the
  design answer.

### DISCOVERY 2026-11-14: how the web app actually stays signed in (answers the token question)
Read from the user's real Chrome profile on disk (Cookies DB + localStorage
LevelDB; browser was closed) + the public SPA bundles (web-app, d_listener):
- Chrome holds `lithiumSSO:pandora.prod` cookie valid to **2027-12-19**
  (~13 months; re-stamped on every visit — user's sign-in check today
  refreshed it at 01:03 UTC), plus `at` (1 month), `wrt`/`_pxhd` (1 yr).
- Chrome's localStorage `loginAuthToken` was **GONE** (only XTAB player-state
  keys remain) — and the user is STILL signed in on the web. The derived
  API token dies (as our API probes show, ~4 h inactivity); the SSO cookie
  is the long-lived credential and silently re-mints a fresh token.
- SPA `authenticateListener()` (d_listener chunk) login ladder:
  accessToken → deviceLogin → anonymous → registered `v1/auth/login` call
  where `isReauth` = RE_AUTH or `!password && authToken` = **CACHED_LOGIN**
  (PASSWORDLESS re-mint from the stored authToken, validated server-side
  against the SSO session in the request cookies) else MANUAL_LOGIN.
- The plugin's capture flow copies `loginAuthToken` + `csrftoken`/`at`/`wrt`/
  `_pxhd` but **NOT `lithiumSSO:pandora.prod`** — that omission is exactly
  why the plugin dies in hours while the web app doesn't.

### REVISED primary design: SSO-cookie token-only (no password anywhere)
1. `hermes pandora capture` additionally stores the
   `lithiumSSO:pandora.prod` cookie (name contains ':' — check the cookie
   filter doesn't drop it) alongside the existing cookies + authToken.
2. `relogin()` on 401: FIRST try the CACHED_LOGIN re-mint — a passwordless
   `v1/auth/login` (or the exact SPA `R` call shape) sending the stored
   authToken in X-AuthToken + the SSO cookie. Success = new authToken,
   saved, zero user interaction — parity with the web app.
3. Re-mint fails (SSO cookie expired/revoked) → prompt ONE manual capture
   (~2 min in the user's browser). SSO lifetime ≈ 1 yr from last use,
   refreshed on use → for active users this is effectively never.
4. Keep-alive pings are now OPTIONAL (the SSO-backed re-mint covers token
   expiry); the ~4 h inactivity figure only bounds how stale the token may
   get between re-mints.
5. ToS position: strongest possible — no account credentials stored; only
   first-party session artifacts (SSO cookie + token), both revocable by
   signing out on pandora.com; identical to what the official web app stores.

### IMPLEMENTED 2026-11-14 (green-lit: "Do tests, then implement if it works")
Tests first: baseline suite 109/109 green; after implementation 119/119
green (10 new: re-mint request shape / state update / skip / rejection,
relogin ordering — token-only re-mint, re-mint→password fallback,
re-mint→capture prompt —, import-session cookies, snippet cookie
collection, status SSO flag).
- `pandora_auth.remint_session()`: mirrors the SPA's CACHED_LOGIN —
  POST /api/v1/auth/login, body {username, redirectPath} (NO password),
  X-AuthToken = stored token, X-CsrfToken from the stored jar, full stored
  cookie jar (incl. `lithiumSSO:pandora.prod`) seeded on the httpx
  client. Verified httpx 0.28.1 round-trips ':'-named cookies (set /
  Cookie header / Set-Cookie extraction). Success → state updated
  (fresh token, merged rotated jar, timestamps) and saved; failure codes
  pandora_remint_http_* / _network / _no_token / _skipped.
- `relogin()` order is now: (1) passwordless re-mint (token + SSO cookie
  present in state) → (2) stored email/password from the secret scope →
  (3) RequiredError pointing at `hermes pandora login` / `capture`.
  Legacy states (no SSO cookie) behave exactly as before.
- Capture snippet now collects every JS-readable cookie (the SSO cookie is
  NOT HttpOnly — verified is_httponly=0 in the user's Chrome Cookies DB)
  and POSTs them; `import-session` gained repeatable `--cookie NAME=VALUE`
  for manual copies; `status` prints a Renew line (passwordless vs saved
  credentials).
- CLI verified on the live profile: `hermes -p tinker pandora status`
  reports "Renew: saved credentials (no SSO cookie captured)" for the
  existing pre-SSO state — unchanged behavior until the user captures
  with the new snippet; `import-session --help` shows `--cookie`.

### Live verification still owed (at the user's next capture)
One real 401 → re-mint round trip (tinker) to confirm pandora.com accepts
the exact payload (username + X-AuthToken + SSO cookie, no password) and
re-stamps token/cookie state; watch for a PerimeterX 403 on the scripted
re-mint (the fallback chain handles it, but the frequency is unknown).
The 48 h frozen-token probes still measure the RAW token lifetime
(informs how often re-mints would be needed if SSO is absent).

### 48h token-lifetime experiment (COMPLETED 2026-11-14 — conclusion recorded)
- Setup 2026-11-13 16:19 PT (00:19 UTC): `token_lifetest/` — `snapshot.json`
  (tinker token frozen, chmod 600; token obtained 13:46 PT / 21:46 UTC via
  password login), `probe.py` (READ-ONLY listenerTemplate with the frozen
  token — never re-logs in), `results.log`. Cron one-shots (rob profile,
  no_agent, catch_up, deliver=origin): +7h and +26h.
- Baseline probe 00:19 UTC (token 2.6 h old): **200 OK** — alive.
- +7h probe 07:20 UTC / 23:20 PT (token 9.6 h old; 7 h since last
  successful request; machine ON): **401 `Auth Token is Expired`
  (errorCode 1001)** — dead.
- Conclusion: the probe was `listenerTemplate` — a plain read involving no
  playback-device state. A 401 on it means the server rejected the **auth
  token itself**: Pandora's inactivityTimeout (14400 s = 4 h) invalidates
  the token, not merely the device binding. Raw password-flow tokens are
  ephemeral; any >4 h gap without API use → 401.
- Design consequence: that 401 is exactly the trigger the SSO-cookie
  re-mint (IMPLEMENTED 2026-11-14) handles — the token lapses, relogin
  re-mints silently from the long-lived SSO cookie, no stored password.
  Keep-alive pings and the keychain fallback (§10) remain demoted.
- Wrapped up 2026-11-14: +26h probe cancelled before it fired (guaranteed
  401 — no new information); `token_lifetest/` deleted.

---

## 12. `hermes pandora connect` — automatic browser capture (IMPLEMENTED 2026-11-14; REMOVED by §13 — kept as history)

Goal (user): a new user who already has a Pandora account should get a working,
password-free session from the normal install path with one obvious command —
no console snippets, no credential prompts. `pandora connect` replaces
`pandora login` in the setup flow (login stays as the headless fallback).

### What the browser experiments established (2026-11-14, windowed real Chrome)

- **Headless is rejected.** Hermes' managed local browser runs HeadlessChrome
  with `navigator.webdriver = true`; pandora.com renders the sign-in page and
  PerimeterX 403s `/api/v1/auth/login` from it. Every automated path must use a
  real *windowed* Chrome (CDP flags on the command line), never headless.
- **The SSO cookie signs the tab in by itself.** With the profile copied from
  the user's real Chrome, pandora.com's SPA bootstraps from
  `lithiumSSO:pandora.prod` alone — no password, no `at`/`_pxhd` cookies
  (those only appear after a password login), no token in localStorage, and
  the IDB entry `reduxPersist:login` is CryptoJS-encrypted (unusable).
- **The token comes from the SPA's own `anonymousLogin` call.** The page calls
  `GET /api/v1/auth/anonymousLogin` with cookies; the server resolves the SSO
  cookie and answers 200 with `authToken` (58 chars) + the listener profile.
  This is the web app's own bootstrap; it is not PerimeterX-challenged.
  Harvesting that response is superior to calling `auth/login` (PX 403s that
  even from a real windowed browser).
- **Auto sign-in is occasionally flaky**: 2 of 3 windowed runs rendered the
  home route on first load, 1 rendered `/account/sign-in` with the SSO cookie
  already present. One extra `Page.navigate` recovers it — hence
  `NAV_RETRIES = 2` in `wait_decision()`.
- **Chrome ≥136 blocks CDP attach to the running default profile** — so the
  flow snapshots the profile (`hermes_cli.browser_connect.snapshot_real_profile`)
  and launches a separate windowed instance on the copy. Side benefit: the
  user's real profile is never touched. A running Chrome does *not* block the
  snapshot of the user's profile (it does block Hermes' own browser-profile
  copy if a managed instance is alive).
- **Private Network Access**: an in-page fetch from HTTPS pandora.com to
  `http://127.0.0.1:18642` is blocked by Chrome ≥136 unless the loopback
  reply carries `Access-Control-Allow-Private-Network: true` on the preflight.
  Fixed in `_CaptureHandler._cors()`; the connect flow itself avoids the issue
  entirely by relaying the payload over CDP instead of an in-page POST.

### Delivery shape (`pandora/pandora_browser_connect.py`)

`connect()` = find Chrome → snapshot profile → launch windowed Chrome with a
free CDP port → instrument the page (`addScriptToEvaluateOnNewDocument`
wrapping fetch/XHR and lifting `authToken` from any 200 API response) →
navigate pandora.com → poll the pure `wait_decision()` state machine
(done / retry_nav / prompt_signin / wait / timeout) → harvest the payload
(token, CSRF, `document.cookie` jar merged with CDP `Storage.getCookies` so
HttpOnly cookies are included; percent-encoded CDP names are normalized) →
`pandora_auth.import_session()` → always tear the browser down in `finally`.

- A profile with no saved Pandora session gets a one-time sign-in: the window
  stays open, the user signs in there, the SPA's login response carries the
  token and the flow completes unattended.
- No listener is used by `connect`; nothing but the session token is stored.
  `hermes pandora status` then shows `Renew: passwordless (SSO cookie)` and
  `Creds: none`.

### Verification

- Tests: 119 → **135** (`tests/test_connect.py`: decision matrix, retry,
  prompt, timeout, locked profile, missing Chrome, keep-open, CLI surface,
  PNA preflight header). Later +1 cookie-name normalization test → 136.
- Live: `hermes -p tinker pandora connect` ran end-to-end on 2026-11-14
  (user's real Chrome profile): captured `page-/api/v1/auth/anonymousLogin`,
  stored `auth_type = browser`, SSO cookie present, **no password anywhere**,
  tier verified as Plus (`search=PC, PE, SF, ST`).

### Live failure and fix (2026-11-14, same day)

First live run: the window flashed for ~1 s and the dashboard showed
*"Nothing playing / No stations found"*. Diagnosis via a full-traffic probe
(`probe7.py`, every pandora.com API call with request headers and bodies):

- The page rendered the signed-out home page ("View Plans / Sign Up / Log In")
  while still carrying a `lithiumSSO` cookie — the cookie was present but
  **stale/revoked**. Cookie presence is not evidence of a session.
- The SPA called `POST /api/v1/auth/anonymousLogin`, got **200 with a 58-char
  `authToken` and a listener id**, then `POST /api/v1/station/getStations`
  → `totalStations: 0`. So the anonymous token is byte-for-byte the same shape
  as the account token, and the old instrumentation ("first 200 with
  authToken") accepted it. `listenerTemplate.searchTypes` (PC/PE/SF/ST) is
  identical for anonymous listeners, so it was never a Plus signal either.

Fix, in `pandora_browser_connect.py`:

- Instrumentation records token provenance (`accountToken` only from
  `auth/login`/`deviceLogin`) and the SPA's own `getStations` count.
- `is_signed_in()` gate + `wait_decision()`: a token alone is never "done";
  the page must show stations, or a real credential login must have happened.
  With neither, the flow prompts at 15 s, navigates the window to
  `/account/sign-in`, and keeps waiting until `--wait`.
- Harvest: prefer the `auth/login` token; accept the page token only with
  `stations > 0`; the direct `anonymousLogin` fallback calls `getStations` with
  that token and is rejected at zero.
- `verify_token()` (direct REST `station/getStations`, deliberately NOT through
  `PandoraClient`, which persists cookies and self-heals on 401) runs
  **before** storing: `0` stations → `anonymous_session`, nothing stored, so a
  real session is never clobbered by an empty one.
- `status`/connect output now prints the station count as the account proof.

Lesson worth keeping: on Pandora, *an anonymous listener is a fully functional
session*. Every "is the user signed in?" check must be a data question
(`getStations > 0`) or a credential-login event, never a cookie or a token.
The user's Chrome was simply not signed in to pandora.com — the flow now says
so and asks for a one-time sign-in in the window it opened.

### Why the copy can be signed out although Chrome is signed in (2026-11-14)

User report: "in the Chrome setup with my profile, it is signed in", but every
connect window came up signed out. Measured, not guessed:

- `Chrome/User Data/Default/Network/Cookies` cannot even be opened read-only
  while Chrome runs (`PermissionError`), so `snapshot_real_profile()` takes its
  documented reuse path: *"reusing the last snapshot (logins as of that copy)"*.
  No fresh cookie mirror happens at all.
- The reused copy's cookie DB was 2 MB but held **10 cookies, every one created
  that same minute** — google, onetrust and pandora guests, i.e. what the
  launched window minted itself. Chrome had discarded everything it inherited.
  A hot/torn SQLite copy does that: Chrome resets a cookie DB it cannot read.
- `os_crypt.encrypted_key` in the copy's `Local State` is identical to the live
  one, so DPAPI is not the blocker — torn copy / stale copy is.
- The `lithiumSSO` cookie we kept "finding" is Pandora's **guest** SSO: it is
  issued to anonymous visitors, which is why an SSO cookie never proved a
  session and why `anonymousLogin` answered 200 with a real-looking token.

Product response:

- `live_profile_locked()` (probes the real cookie DB for `PermissionError`)
  makes connect state the situation up front, and the anonymous-session refusal
  now explains that a running Chrome is why the copy lacks the user's sign-in —
  instead of telling a signed-in user they are signed out.
- The supported automatic path is therefore: **fully quit Chrome** (including
  background/tray processes) so the snapshot can mirror the cookie DB, then run
  connect. Signing in inside the window remains the one-time alternative and is
  the only path that also works with Chrome left open.

### DISCOVERY 2026-11-15: Chrome ≥137 app-bound-encrypts profile cookies — the copy path is structurally dead on modern Chrome (measured on Chrome 157)

The "fully quit Chrome" path above was assumed to work once the lock was gone.
It does not, on modern Chrome. Measured live on this machine (2026-11-15):

- Chrome **157** fully quit (no `chrome.exe` process at all). Fresh
  `snapshot_real_profile("chrome")` taken by the plugin: the pre-launch copy
  held the **complete real profile — 3,406 cookies**, including the live
  pandora.com set (`lithiumSSO%3Apandora.prod` vlen=426 created the same
  morning, `at`, `wrt`, `visid_incap_2389555`, Optanon*, `_pxhd`, `_dd_s`).
  `os_crypt.encrypted_key` in the copy's `Local State` is byte-identical to
  the live one (DPAPI still not the blocker).
- Launched the **same** `chrome.exe` binary (same install path, same Windows
  user) on the copy with `--user-data-dir=<copy>` + CDP port. The window
  opened **signed out**, Pandora minted a guest session, and the post-run
  cookie DB contained **only the ~9 cookies that window minted itself** —
  zero of the 3,406 copied cookies survived (checked pre- vs post-launch).
- Conclusion: Chrome ≥137's app-bound cookie encryption (introduced M137)
  wraps the cookie keys in a way that is not satisfied by a copied profile,
  even with the identical binary. Chrome silently discards every cookie it
  cannot decrypt, which is also why the earlier "2 MB DB with a handful of
  rows" signature appeared: it was not (only) a torn copy — on ≥137 it is the
  *normal* outcome of launching any copy.

Product response (implemented 2026-11-15):

- `find_browser()` now picks the browser the user is actually signed into
  pandora.com on — it scans the installed Chromium browsers' cookie DBs
  (readable while the browser is not running) for a real account session
  (`lithiumSSO` SSO cookie **plus** the `at` auth cookie; a guest SSO never
  qualifies) and prefers it over the OS default. This also fixes a latent
  bug: the detected OS default is a browser *key* (e.g. `edge`), which the
  old code passed to `os.path.exists()`, so it always fell back to the first
  installed Chromium (Chrome) regardless of the user's default browser.
- `connect()` records whether the launched copy contained an SSO cookie
  (`snapshot_has_sso`) and the browser's major version
  (`browser_major_version`, from CDP `/json/version`). On a failed run:
  version ≥ 137 → the message explains the app-bound-encryption wall and
  points at `hermes pandora capture` (snippet in the user's own signed-in
  browser — no copy, no CDP, no password, works while the browser is
  running) or a one-time sign-in in the window; it no longer advises
  pointless browser restarts. Version < 137 → the classic
  "quit the browser and re-run" advice remains (copies really do work there).
- Ranked paths on a Chrome ≥137 machine: **(1) `pandora capture`** in the
  user's real, signed-in browser; (2) one-time sign-in in connect's window;
  (3) connect's automatic copy path — only on browsers < 137.
- Tests: 158 green (was 143) covering selection (default vs signed-in vs
  guest-SSO vs locked vs explicit vs no-browsers), session-state scanning,
  version parsing, and the three guidance branches.

---

## 13. ROLLBACK to password-based auth — the year-long-token design is abandoned (user decision 2026-11-15, v0.5.0)

Decision (user, 2026-11-15): the attempt at a long-lived (≈1-year) token —
the SSO-cookie / passwordless re-mint design of §11–§12 (`pandora connect`,
`remint_session()`, CACHED_LOGIN parity) — did not succeed in live use.
Abandon it. Go back to the classic design: store the account password and
re-login with it on 401, with storage Windows-native and requiring **no
extra install for the user**:

- Primary: `hermes pandora login` (getpass). The password is stored in the
  OS keychain = **Windows Credential Manager** (keyring's WinVault backend;
  entry `Hermes pandora` / account email, shared by all profiles of the OS
  user). `keyring>=25` is now a DECLARED dependency of the plugin
  (pyproject), so a public install (`--yes-deps`) provides it automatically:
  on Windows keyring pulls in pywin32-ctypes (`sys_platform == "win32"`
  marker), on Linux SecretStorage/jeepney, on macOS it is native — nothing
  the user installs by hand.
- Fallback: the profile `.env` (or the managed env layer / an external
  secret source) when the keychain is unreachable — `--save-to auto`
  (default) chooses keychain-first and removes the `.env` lines on a
  successful keychain write, `--save-to env` forces the file,
  `--save-to keychain` refuses to degrade.
- `relogin()` = stored password only (the v0.3.x shape, with
  keychain-aware error messages). No more passwordless re-mint: when the
  token lapses (≈4 h idle), the plugin re-logs in with the stored
  password.

What was removed (this change, v0.5.0):

- `pandora_browser_connect.py` + the `hermes pandora connect` command +
  `tests/test_connect.py` — connect's reason for existing was capturing the
  SSO cookie for the passwordless design; on Chrome ≥137 its copy path is
  structurally dead anyway (§12 DISCOVERY).
- `pandora_auth.remint_session()`, the SSO-cookie-first order in
  `relogin()` (be37be3), the `SSO_COOKIE_NAME` constant, the `sso_cookie`
  status field, and every user-visible "passwordless / ~1 yr / SSO cookie"
  claim (CLI prints, both READMEs, the bundled pandora-usage skill,
  plugin.yaml env descriptions, STORE.md). The root README was re-synced
  from the package copy; the two differ only in the hero-image path line,
  as before.

What was kept:

- `capture` + `import-session` (v0.3.x lineage) as the PerimeterX-403
  escape hatch, including b687352's server-minted `anonymousLogin` fallback
  and the guest-session guard. A captured session works until its token
  lapses; renewal then needs a stored password — a profile that only ever
  imported a session must run one `hermes pandora login` first.
- The 8063ee8 keychain machinery (pandora_keychain.py,
  pandora_keychain_source.py, `--save-to`, logout deleting the entry,
  hermetic keychain tests) — promoted from fallback to the DEFAULT store.
- §10's keyring landmine handling (explicit WinVault probe +
  `set_keyring`): a polluted PYTHONPATH still degrades safely to `.env`,
  and `pandora_keychain.available()` names the backend for diagnosis.

State after this change:

- Version 0.5.0 (pyproject + plugin.yaml). Committed locally; origin still
  points at 54564ee (v0.4.0) — the rollback lands on the next push (user
  approval required per the standing rule), and the store catalog entry
  (pinned at 77bf647, which predates both designs) must be re-pinned to the
  pushed v0.5.0 SHA before any store update can carry it.
- Tests: 129 green (was 176: test_connect.py deleted; the remint/SSO tests
  in test_auth.py deleted; relogin tests pinned to the password shape,
  including a user-facing-message check pointing at `pandora login`).
- Live: tinker (the only home with an install — a FLAT copy, no provenance
  markers) was updated in place. Its pandora session is already of the
  classic shape (`auth_type: password`, no SSO cookie), so nothing about its
  session changes — but no password is stored for it anywhere yet
  (`Creds: none`): the user runs `hermes -p tinker pandora login` once
  (getpass in the user's own terminal; never in chat), which stores the
  password in Credential Manager, after which 401s self-heal and
  `status` reports `Creds: keychain`.
- Credential Manager hygiene: a leaked test entry (`Hermes pandora` /
  `me@example.com` — the test email from test_auth.py, written during
  pre-fixture test runs) was deleted from the store.

### §13 addendum (2026-11-15, after the live keychain login): the `secrets:` gate + the direct-read fallback

Hermes only APPLIES plugin-registered secret sources for a profile whose
config.yaml declares a `secrets:` section — `env_loader._apply_external_secret_sources`
(line-level: `if not cfg: ... return`) and the routed hydrate path both bail
on an empty block. So on a zero-config profile the registered
PandoraKeychainSource was inert: `status` reported `Creds: none` while the
password was verifiably in Credential Manager (probe: build_profile_secret_scope
lacked PANDORA_PASSWORD; with `secrets:` monkeypatched in, the same source
applied and the scope carried it — "OS keychain (Hermes pandora entry):
applied 1 secret").

Fix (v0.5.0, still unpushed): `pandora_auth._secret()` falls back to a
direct `pandora_keychain.fetch_password(email)` read for PANDORA_PASSWORD
after the scope misses — the scope still wins, so `.env` / external /
managed env behave exactly as before; the email still resolves from the
scope or the state's username. `credential_source()` labels the direct path
`keychain`, and the scope path now matches the source *label* (" (from OS
keychain (Hermes pandora entry))"), which the old `pandora_keychain`
substring check missed. A store plugin must work with zero user config, so
the fallback is the supported path, not a workaround. Tests 131 green
(+2: fallback, scope-precedence).

Live proof on tinker (installed copy, gateway-shaped scope):
`Creds: keychain` in both default and clean shells; a forced re-login minted
a NEW token (20:02:12Z vs 18:54:18Z) from the Credential Manager password and
the live API call succeeded — keychain → password → token → API.
Note for future debugging: this shell's PYTHONPATH (a hermes installs venv)
breaks keyring auto-detection, but it is shell-local (not in HKCU/HKLM
Environment), so the desktop gateway is unaffected; `pandora_keychain`
falls through to the explicit WinVault probe where auto-detection fails.

### §13 addendum 2 (2026-11-15, v0.5.1): no silent plaintext fallback

User policy: "I don't want to store a user's password [in .env]".
`save_credentials(auto)` previously degraded to a plaintext `.env` write when
the keychain was unreachable — silently. Now `auto` == `keychain`: the
keychain write is attempted and, when it fails, PandoraAuthError
(`pandora_keychain_unavailable`) refuses — nothing is stored, the message
says so, and it points at the explicit `--save-to env` opt-in.
`--save-to env` is the only plaintext path and now prints a PLAINTEXT
warning. Empty values store nothing (auto) / skip empty entries (env).
READS are unchanged: a user's own `PANDORA_*` lines in `.env`, the managed
env layer, or an external secret source still resolve as before — the change
only governs where `login` WRITES. Tests 132 (+1: the refusal asserts no
.env write happened), docs updated (both READMEs, shipped pandora-usage
skill, STORE.md, plugin.yaml env description), CLI help rewritten.
Version 0.5.1.
