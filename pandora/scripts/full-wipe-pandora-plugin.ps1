<#
.SYNOPSIS
  Full wipe for Pandora for Hermes: uninstall the plugin and remove every
  trace it left behind on this computer.

.DESCRIPTION
  The Desktop trash button (or `hermes plugins remove pandora`) uninstalls the
  plugin but intentionally keeps:

    - providers.pandora   in each Hermes home's auth.json (the saved session)
    - PANDORA_* values    in each home's .env and in the managed env layer
    - plugin-data\pandora (the downloaded mpv build, ~27 MB download / ~64 MB
      on disk, plus diag.log)
    - desktop-plugins\pandora (the status-bar half; app level)
    - pandora entries   in each home's config.yaml (toolset/enable flags)

  Those leftovers are what make a reinstall start signed in and skip the mpv
  download. Run this script only when you want them gone too: switching Pandora
  accounts, reclaiming disk space, troubleshooting, or leaving no trace.

  It then uninstalls the plugin from every profile it finds. Every file it
  edits is backed up beside the original as <file>.bak-<timestamp> for the
  duration of the run, and those backups are pruned on success: an auth.json
  backup still holds the Pandora session (auth_token, cookies, csrf_token) in
  plaintext, so keeping it would defeat the wipe. A failed run keeps its
  backups so the edits can be undone.

.PARAMETER Yes
  Skip the confirmation prompt.

.PARAMETER DryRun
  Report what would be removed, then exit without touching anything: no backup
  files, no stopped player, no deletions. Use it to see whether a wipe is even
  needed, or to smoke-test the script after moving it.

.NOTES
  Requires Windows PowerShell 5.1+. The script ships inside the plugin package
  (pandora\scripts\full-wipe-pandora-plugin.ps1), so an installed plugin carries
  its own uninstaller. `hermes plugins remove` deletes that copy with the
  plugin; in that case download it again from the repository (the README's
  Uninstall section has the URL) and run that copy. Because the shipped copy
  lives inside the tree it deletes, the script first re-launches itself from a
  copy under %TEMP%; that copy is kept when the wipe cannot finish, so the
  "close Hermes and re-run" advice always points at a script that exists.
  Close Hermes Desktop before running AND stop the background gateway
  (`hermes gateway stop`, plus `hermes -p <profile> gateway stop` for each
  profile with Pandora): closing the window leaves the gateway and its plugin
  host running, and they keep plugin files open. The script names any such
  process in its pre-flight warning. Anything still locked is parked in
  <home>\cache\plugin-pending-delete so a reinstall does not trip over a
  leftover `plugins\pandora` directory. The script sweeps those parks itself:
  core's startup sweep reads only the gateway's own home, so on a multiplexed
  root-home gateway the per-profile parks would otherwise accumulate. It
  also stops the plugin's own mpv (by its path under
  plugin-data\pandora\bin) before deleting; if PANDORA_MPV_PATH points at a
  different mpv, stop that player first. The script is safe to re-run.
#>
param([switch]$Yes, [switch]$DryRun)

# Any terminating error is shown and the window waits, so a failure can never
# look like "nothing happened". ($home is a read-only automatic variable in
# PowerShell: never name a loop variable $home.)
trap {
  Write-Host ''
  Write-Host ("ERROR: " + $_.Exception.Message) -ForegroundColor Red
  Write-Host ("At: " + $_.InvocationInfo.PositionMessage) -ForegroundColor DarkYellow
  Write-Host 'The run stopped at this error; anything reported above was changed.' -ForegroundColor Red
  if ($Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' }
  exit 1
}

$ErrorActionPreference = 'Stop'

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$root  = Join-Path $env:LOCALAPPDATA 'hermes'
if (-not (Test-Path -LiteralPath $root)) { throw "Hermes home not found: $root" }

# A Hermes-spawned terminal points HERMES_HOME at one profile; clear it so the
# bare `hermes` calls below mean the global profile, as they should here.
Remove-Item Env:HERMES_HOME -ErrorAction SilentlyContinue

# Which home does the running gateway actually sweep? Core's
# sweep_pending_plugin_deletes() reads get_hermes_home()/cache/plugin-pending-delete
# once at gateway startup. When one multiplexed gateway serves every profile
# from the ROOT home, parks under profiles\<p>\cache are never collected, so
# "deleted at the next gateway start" is only true for the gateway's own home.
$gatewayHome = $null
$gatewayPidFile = Join-Path $root 'gateway.pid'
if (Test-Path -LiteralPath $gatewayPidFile) {
  try {
    $gpid = Get-Content -LiteralPath $gatewayPidFile -Raw | ConvertFrom-Json
    if ($gpid.PSObject.Properties['hermes_home'] -and $gpid.hermes_home) {
      $gatewayHome = [string]$gpid.hermes_home
    }
  } catch { }
}

# ---------------------------------------------------------------------------
# Copy-out bootstrap.
#
# The shipped copy lives inside plugins\pandora - the very tree this script
# deletes. Windows lets the running .ps1 be deleted, so a run that cannot
# finish would leave no script to re-run (observed 2026-11-13: the tree was
# locked, the script deleted itself, and the "close Hermes and re-run" advice
# was impossible to follow). Relaunch a copy from %TEMP% - outside every tree
# this script removes - and let that copy do the work. The copy survives a
# failed run and its path is printed there, so the advice stays executable.
# ---------------------------------------------------------------------------
$selfInsideTree = $PSCommandPath -and ($PSCommandPath -match '[\\/]plugins[\\/]pandora[\\/]')
if ($selfInsideTree -and -not $DryRun -and -not $env:PANDORA_WIPE_RELAUNCHED) {
  $launchCwd = (Get-Location).Path
  $copyDir = Join-Path ([System.IO.Path]::GetTempPath()) ("pandora-wipe-" + $stamp)
  New-Item -ItemType Directory -Path $copyDir -Force | Out-Null
  $copyPath = Join-Path $copyDir 'full-wipe-pandora-plugin.ps1'
  Copy-Item -LiteralPath $PSCommandPath $copyPath -Force
  Write-Host "Running from a copy outside the plugin tree: $copyPath"
  # The parent process waits for the child, so its own working directory must
  # not sit in a tree the child is about to delete (a process CWD is a handle
  # on the directory: Windows then refuses the delete with "it is in use").
  Set-Location $root
  $env:PANDORA_WIPE_RELAUNCHED = '1'
  $env:PANDORA_WIPE_COPYDIR = $copyDir
  $env:PANDORA_WIPE_COPY = $copyPath
  $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $copyPath)
  if ($Yes) { $childArgs += '-Yes' }
  if ($DryRun) { $childArgs += '-DryRun' }
  # Relaunch the same PowerShell engine the user started (Windows PowerShell
  # 5.1 or pwsh 7), not a hard-coded powershell.exe.
  $psExe = 'powershell.exe'
  try { $psExe = (Get-Process -Id $PID).Path } catch { }
  & $psExe @childArgs
  $code = $LASTEXITCODE
  Remove-Item Env:PANDORA_WIPE_RELAUNCHED, Env:PANDORA_WIPE_COPYDIR, Env:PANDORA_WIPE_COPY -ErrorAction SilentlyContinue
  if ((Test-Path -LiteralPath $launchCwd) -and ($launchCwd -notmatch '[\\/]plugins[\\/]pandora([\\/]|$)')) {
    Set-Location $launchCwd
  }
  exit $code
}

# Never delete a tree while this process sits inside it. A CWD inside the tree
# blocks both the CLI's rename and this script's delete ("it is in use").
Set-Location $root

if (-not $Yes -and -not $DryRun) {
  Write-Host "This uninstalls Pandora from Hermes and deletes its saved login," -ForegroundColor Yellow
  Write-Host "credentials, downloaded mpv build and diagnostics under $root." -ForegroundColor Yellow
  $answer = Read-Host 'Type WIPE to continue'
  if ($answer -ne 'WIPE') { Write-Host 'Aborted. Nothing was changed.'; return }
}

# Two kinds of process keep this wipe from finishing: the Desktop app itself
# (it re-copies the desktop half and the backend re-downloads the mpv build -
# observed 2026-11-12) and the background gateway + plugin host, which survive
# closing the window and keep plugin files open (observed 2026-11-13: the app
# was closed, the gateway held the tree, and the delete left a half-deleted
# plugin directory). Name both, with pids, so a failed run is diagnosable; the
# fallback below parks whatever stays locked for the next gateway start.
$holders = @()
$holders += @(Get-Process -Name 'Hermes' -ErrorAction SilentlyContinue |
  ForEach-Object { [pscustomobject]@{ Id = $_.Id; Label = 'Hermes Desktop' } })
$holders += @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -and ($_.CommandLine -match 'hermes_cli\.main\s+gateway\s+run' -or $_.CommandLine -match 'hermes_cli\.plugin_host_child') } |
  ForEach-Object {
    $what = if ($_.CommandLine -match 'plugin_host_child') { 'plugin host' } else { 'gateway' }
    [pscustomobject]@{ Id = $_.ProcessId; Label = "Hermes $what" }
  })
if ($holders.Count -gt 0) {
  Write-Host ("WARNING: Hermes is still running ({0} process(es)):" -f $holders.Count) -ForegroundColor Yellow
  foreach ($holder in $holders) { Write-Host ("         pid {0}  {1}" -f $holder.Id, $holder.Label) -ForegroundColor Yellow }
  Write-Host '         The app restores what this wipe deletes; the gateway and its' -ForegroundColor Yellow
  Write-Host '         plugin host keep plugin files locked. For a deterministic wipe,' -ForegroundColor Yellow
  Write-Host '         close the app and stop the background gateway:' -ForegroundColor Yellow
  Write-Host '           hermes gateway stop                  (default home)' -ForegroundColor Yellow
  Write-Host '           hermes -p <profile> gateway stop     (each profile with Pandora)' -ForegroundColor Yellow
  Write-Host '         Anything still locked is parked out of plugins\; this script sweeps' -ForegroundColor Yellow
  Write-Host '         those parks itself, including the per-profile ones core never reaches.' -ForegroundColor Yellow
}

$homes = @($root)
$profilesDir = Join-Path $root 'profiles'
if (Test-Path -LiteralPath $profilesDir) {
  # Only real profile names: Hermes keeps tombstone folders such as ".deleted"
  # here, and the CLI rejects them as profile names.
  Get-ChildItem -LiteralPath $profilesDir -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^[a-z0-9][a-z0-9_-]{0,63}$' } |
    ForEach-Object { $homes += $_.FullName }
}
$legacy = Join-Path $HOME '.hermes'
if ((Test-Path -LiteralPath $legacy) -and ($legacy -ne $root)) { $homes += $legacy }

# Every folder that could hold a plugin tree, tombstones included: the final
# fallback deletes leftovers there directly, without asking the CLI (which
# rejects names like ".deleted").
$everyDir = @($root)
if (Test-Path -LiteralPath $profilesDir) {
  $everyDir += @(Get-ChildItem -LiteralPath $profilesDir -Directory -ErrorAction SilentlyContinue |
                    ForEach-Object { $_.FullName })
}
if ((Test-Path -LiteralPath $legacy) -and ($legacy -ne $root)) { $everyDir += $legacy }

function Write-TextNoBom([string]$path, [string]$text) {
  [System.IO.File]::WriteAllText($path, $text, [System.Text.UTF8Encoding]::new($false))
}

function Strip-EnvKeys([string]$path) {
  if (-not (Test-Path -LiteralPath $path)) { return }
  $lines = @(Get-Content -LiteralPath $path)
  $kept  = @($lines | Where-Object { $_ -notmatch '^\s*(export\s+)?PANDORA_' })
  if ($kept.Count -eq $lines.Count) { return }
  if ($DryRun) {
    Write-Host ("  would strip {0} PANDORA_* line(s) from {1}" -f ($lines.Count - $kept.Count), $path)
    return
  }
  Copy-Item -LiteralPath $path "$path.bak-$stamp"
  Write-TextNoBom $path (($kept -join "`r`n") + "`r`n")
  Write-Host ("  stripped {0} PANDORA_* line(s) from {1}" -f ($lines.Count - $kept.Count), $path)
}

function Strip-ProviderState([string]$path) {
  if (-not (Test-Path -LiteralPath $path)) { return }
  try { $json = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json } catch { return }
  if (-not $json.PSObject.Properties['providers']) { return }
  if (-not $json.providers.PSObject.Properties['pandora']) { return }
  if ($DryRun) { Write-Host "  would remove providers.pandora from $path"; return }
  Copy-Item -LiteralPath $path "$path.bak-$stamp"
  $json.providers.PSObject.Properties.Remove('pandora')
  Write-TextNoBom $path ($json | ConvertTo-Json -Depth 100)
  Write-Host "  removed providers.pandora from $path"
}

function Strip-InstallRecord([string]$path) {
  if (-not (Test-Path -LiteralPath $path)) { return }
  try { $json = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json } catch { return }
  if (-not $json.PSObject.Properties['pandora']) { return }
  if ($DryRun) { Write-Host "  would remove the pandora install record from $path"; return }
  Copy-Item -LiteralPath $path "$path.bak-$stamp"
  $json.PSObject.Properties.Remove('pandora')
  Write-TextNoBom $path ($json | ConvertTo-Json -Depth 100)
  Write-Host "  removed the pandora install record from $path"
}

function Strip-ConfigRefs([string]$path) {
  # Post-uninstall scrub: `plugins remove` deletes the tree and install record
  # but leaves the plugin's registered flags in config.yaml
  # (known_plugin_toolsets / plugins / tools lists), so a fresh install would
  # start from stale registrations. Only list items inside those three
  # top-level sections are removed - a profile, provider or tool anywhere else
  # in the config is never touched. Block-style YAML only (what Hermes writes);
  # flow-style [a, b] lists are left alone.
  if (-not (Test-Path -LiteralPath $path)) { return }
  $lines = @(Get-Content -LiteralPath $path)
  $scope = ''; $removed = 0
  $kept  = New-Object System.Collections.Generic.List[string]
  foreach ($line in $lines) {
    if ($line -match '^([A-Za-z_][A-Za-z0-9_-]*):\s*(#.*)?$') { $scope = $Matches[1] }
    $inScope = $scope -in @('known_plugin_toolsets', 'plugins', 'tools')
    if ($inScope -and $line -match '^\s*-\s*("pandora"|pandora)\s*(#.*)?$') { $removed++; continue }
    $kept.Add($line)
  }
  if ($removed -eq 0) { return }
  if ($DryRun) { Write-Host ("  would scrub {0} pandora reference(s) from {1}" -f $removed, $path); return }
  Copy-Item -LiteralPath $path "$path.bak-$stamp"
  Write-TextNoBom $path (($kept -join "`r`n") + "`r`n")
  Write-Host ("  scrubbed {0} pandora reference(s) from {1}" -f $removed, $path)
}

# Does this home actually have Pandora? Probed BEFORE the credential scrub
# below removes the install record, so the CLI fan-out can skip homes that
# never had the plugin. Every `hermes` invocation pays prepare_launch
# (venv_is_current -> on a stale stamp a full dependency sync and a relaunch
# into another interpreter), so a blind call per home is minutes of silent
# no-ops.
function Test-PandoraPresent([string]$homePath) {
  if (Test-Path -LiteralPath (Join-Path $homePath 'plugins\pandora')) { return $true }
  $meta = Join-Path $homePath 'plugins\.install-metadata.json'
  if (Test-Path -LiteralPath $meta) {
    try {
      $j = Get-Content -LiteralPath $meta -Raw | ConvertFrom-Json
      if ($j.PSObject.Properties['pandora']) { return $true }
    } catch { }
  }
  $cfg = Join-Path $homePath 'config.yaml'
  if (Test-Path -LiteralPath $cfg) {
    $scope = ''
    foreach ($line in @(Get-Content -LiteralPath $cfg -ErrorAction SilentlyContinue)) {
      if ($line -match '^([A-Za-z_][A-Za-z0-9_-]*):\s*(#.*)?$') { $scope = $Matches[1] }
      if ($scope -in @('known_plugin_toolsets', 'plugins', 'tools') -and
          $line -match '^\s*-\s*("pandora"|pandora)\s*(#.*)?$') { return $true }
    }
  }
  return $false
}

# True only when this home is the one the running gateway sweeps at startup.
function Test-SweptByGateway([string]$homePath) {
  if (-not $gatewayHome) { return $false }
  try {
    $a = [System.IO.Path]::GetFullPath($homePath).TrimEnd('\')
    $b = [System.IO.Path]::GetFullPath($gatewayHome).TrimEnd('\')
    return ($a -ieq $b)
  } catch { return $false }
}

# The backups this wipe creates, across every home. They are a rollback aid
# DURING the run, but auth.json.bak-* retains providers.pandora (auth_token,
# cookies, csrf_token) in plaintext, so a "full" wipe that leaves them behind
# has not removed the secret. Only the exact basenames this script backs up are
# considered - unrelated .bak files are never touched.
function Get-WipeBackups {
  $names = @('auth.json', 'config.yaml', '.env', '.install-metadata.json')
  $out = @()
  foreach ($h in $everyDir) {
    foreach ($sub in @('', 'plugins', 'managed')) {
      $dir = if ($sub) { Join-Path $h $sub } else { $h }
      if (-not (Test-Path -LiteralPath $dir)) { continue }
      foreach ($f in @(Get-ChildItem -LiteralPath $dir -Force -File -ErrorAction SilentlyContinue)) {
        foreach ($bn in $names) {
          if ($f.Name -like "$bn.bak-*") { $out += $f; break }
        }
      }
    }
  }
  return $out
}

# Snapshot the CLI targets now, before Strip-InstallRecord removes the record.
$cliTargets = @()
foreach ($h in @($homes | Where-Object { $_ -ne $legacy })) {
  if (Test-PandoraPresent $h) {
    $cliTargets += [pscustomobject]@{
      Label   = $(if ($h -eq $root) { 'global' } else { Split-Path $h -Leaf })
      Profile = $(if ($h -eq $root) { $null } else { Split-Path $h -Leaf })
    }
  }
}

foreach ($h in $homes) {
  $label = if ($h -eq $root) { 'global' } else { Split-Path $h -Leaf }
  Write-Host "[$label]"
  Strip-ProviderState (Join-Path $h 'auth.json')
  Strip-EnvKeys (Join-Path $h '.env')
  Strip-InstallRecord (Join-Path $h 'plugins\.install-metadata.json')
}

# The managed env layer (all-profiles credentials); keep the file/var if it
# still carries values that are not ours.
$managed = Join-Path $root 'managed\.env'
Strip-EnvKeys $managed
if (Test-Path -LiteralPath $managed) {
  $rest = @(Get-Content -LiteralPath $managed | Where-Object { $_ -match '\S' -and $_ -notmatch '^\s*#' })
  if ($rest.Count -eq 0) {
    if ($DryRun) {
      Write-Host '  would remove the now-empty managed env file'
    } else {
      Remove-Item -LiteralPath $managed -Force
      Write-Host '  removed the now-empty managed env file'
    }
    Write-Host '  note: the HERMES_MANAGED_DIR user variable can stay; it is harmless when the folder is empty'
  }
}

# A gateway outliving the Desktop window keeps its kill-on-close job open, so
# the plugin's mpv survives "close the app". Stop it first — matched by its
# executable path in this plugin's data dir, so an unrelated mpv (e.g. a
# PANDORA_MPV_PATH install) is spared — otherwise its locked exe/DLLs survive
# the delete below.
$pluginMpv = Join-Path $root 'plugin-data\pandora\bin\mpv.exe'
$strayMpv = @(Get-CimInstance Win32_Process -Filter "Name='mpv.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.ExecutablePath -and ($_.ExecutablePath -ieq $pluginMpv) })
foreach ($proc in $strayMpv) {
  if ($DryRun) {
    Write-Host "  would stop plugin mpv (pid $($proc.ProcessId))"
  } else {
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    Write-Host "  stopped plugin mpv (pid $($proc.ProcessId))"
  }
}
if (-not $DryRun -and $strayMpv.Count -gt 0) { Start-Sleep -Milliseconds 500 }   # let the OS release the file locks

# Best effort: a running Hermes (a playing mpv.exe, an open diag.log) locks
# individual files, and Windows refuses to delete or even open them. Delete
# item by item deepest-first so one locked file cannot strand the rest of the
# tree; anything that survives is reported for a re-run. The script is
# idempotent, so re-running it after closing Hermes finishes the job.
$leftovers = @()
foreach ($dir in @((Join-Path $root 'plugin-data\pandora'),
                   (Join-Path $root 'desktop-plugins\pandora'))) {
  if (-not (Test-Path -LiteralPath $dir)) { continue }
  if ($DryRun) { Write-Host "  would delete $dir"; continue }
  $items = @(Get-ChildItem -LiteralPath $dir -Recurse -ErrorAction SilentlyContinue |
             Sort-Object { $_.FullName.Length } -Descending)
  foreach ($item in $items) {
    try { Remove-Item -LiteralPath $item.FullName -Recurse -Force }
    catch { $leftovers += $item.FullName }
  }
  # -Recurse here (and never interactively): the children were already
  # attempted individually above, so only locked stragglers can remain, and a
  # prompt-less attempt on them simply fails into the catch below.
  try { Remove-Item -LiteralPath $dir -Recurse -Force } catch { }
  if (-not (Test-Path -LiteralPath $dir)) { Write-Host "  deleted $dir" }
}
if ($leftovers.Count -gt 0) {
  Write-Warning ("{0} item(s) survived - a running Hermes (mpv playback, open log) holds them." -f $leftovers.Count)
  Write-Warning 'Close Hermes Desktop and re-run this script (it is idempotent), or delete them by hand:'
  foreach ($left in $leftovers) { Write-Warning "  $left" }
}

# Uninstall the code from every home. The CLI is what removes the tree and the
# install metadata together; a direct delete is the fallback if it is missing.
$hermesExe = Get-Command hermes -ErrorAction SilentlyContinue
$savedEap = $ErrorActionPreference
$ErrorActionPreference = 'SilentlyContinue'   # a home without the plugin must not stop the run
try {
  if ($DryRun) {
    if ($cliTargets.Count -eq 0) {
      Write-Host '  would uninstall: Pandora is not present in any home'
    } else {
      foreach ($t in $cliTargets) { Write-Host ("  would uninstall from {0}" -f $t.Label) }
    }
  } elseif ($hermesExe) {
    # Exit code 1 with "No plugin named ..." (or the older "not installed")
    # just means that home never had the plugin: an expected no-op, not a
    # failure. Only count real errors.
    $cliFailed = 0
    if ($cliTargets.Count -eq 0) {
      Write-Host '  Pandora is not present in any home - nothing to uninstall'
    } else {
      Write-Host ("  uninstalling from {0} home(s); each call can take a minute if Hermes re-syncs dependencies" -f $cliTargets.Count)
      foreach ($t in $cliTargets) {
        # Named progress plus streamed output. `| Out-String` buffers every
        # byte until the process exits, so this phase printed nothing for
        # minutes and read as a hang at "deleting plugins\pandora".
        Write-Host ("  removing from {0}..." -f $t.Label)
        if ($t.Profile) {
          & hermes -p $t.Profile plugins remove pandora 2>&1 | Tee-Object -Variable cliOut | Out-Host
        } else {
          & hermes plugins remove pandora 2>&1 | Tee-Object -Variable cliOut | Out-Host
        }
        $report = ($cliOut | Out-String)
        if ($LASTEXITCODE -ne 0 -and $report -notmatch 'No plugin named|not installed') { $cliFailed++ }
      }
    }
    if ($cliFailed -eq 0) {
      Write-Host '  plugin removed from every home it was installed in'
    } else {
      Write-Warning ("  the CLI reported a real error for $cliFailed home(s); leftover trees are deleted below")
    }
  } else {
    Write-Warning 'hermes is not on PATH - uninstall from the Desktop trash button instead'
  }
} catch {
  Write-Warning "the CLI reported an error for one home; the fallback delete below still runs: $($_.Exception.Message)"
} finally {
  $ErrorActionPreference = $savedEap
}

$deferred = @()
$failed   = @()
foreach ($h in $everyDir) {
  $tree = Join-Path $h 'plugins\pandora'
  if (-not (Test-Path -LiteralPath $tree)) { continue }
  if ($DryRun) { Write-Host "  would remove leftover $tree"; continue }
  try {
    Remove-Item -LiteralPath $tree -Recurse -Force -ErrorAction Stop
    Write-Host "  removed leftover $tree"
  } catch {
    # A running gateway/plugin host keeps plugin files open, so Windows refuses
    # both the delete and (usually) a rename. Either way the tree must leave
    # plugins\, or a plain reinstall answers "already exists". Park it where the
    # gateway's startup sweep looks (same mechanism `hermes plugins remove`
    # uses): <home>\cache\plugin-pending-delete. A directory is swept directly;
    # a refused rename leaves a .path note that names the tree to sweep.
    $cache = Join-Path $h 'cache\plugin-pending-delete'
    try { New-Item -ItemType Directory -Path $cache -Force | Out-Null } catch { }
    $parked = $false
    try {
      Move-Item -LiteralPath $tree -Destination (Join-Path $cache ("pandora-" + $stamp)) -ErrorAction Stop
      Write-Host "  parked leftover $tree (locked by a running Hermes)"
      $parked = $true
    } catch {
      try {
        $note = Join-Path $cache 'plugins-pandora.path'
        [System.IO.File]::WriteAllText($note, $tree, [System.Text.UTF8Encoding]::new($false))
        Write-Host "  deferred leftover $tree (locked by a running Hermes)"
        $parked = $true
      } catch { }
    }
    if ($parked) {
      if (Test-SweptByGateway $h) {
        Write-Host '    it will be deleted at the next gateway start' -ForegroundColor Yellow
      } else {
        Write-Host '    inert leftover: the running gateway sweeps only its own home, so' -ForegroundColor Yellow
        Write-Host '    re-run this script (or delete it by hand) once nothing holds it' -ForegroundColor Yellow
      }
      $deferred += $tree
    } else {
      Write-Warning "could not remove $tree - close Hermes, then re-run this script"
      $failed += $tree
    }
  }
}

# Sweep each home's pending-delete area ourselves. Core's
# sweep_pending_plugin_deletes() reads only the gateway's OWN home, so on a
# multiplexed root-home gateway the parks under profiles\<p>\cache are never
# collected (observed 2026-11-15: 8 parks / 805K dating back two days beside an
# empty root park dir, still present after a gateway restart). Only
# pandora-shaped entries are touched - another plugin's parks are left alone.
$swept = 0
$parkLeft = @()
foreach ($h in $everyDir) {
  $cache = Join-Path $h 'cache\plugin-pending-delete'
  if (-not (Test-Path -LiteralPath $cache)) { continue }
  $entries = @(Get-ChildItem -LiteralPath $cache -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like 'pandora-*' -or $_.Name -like '*-pandora.path' })
  foreach ($e in $entries) {
    if ($e.Name -like '*-pandora.path') {
      # The note names a tree that could not even be renamed out of plugins\.
      $target = ''
      try { $target = (Get-Content -LiteralPath $e.FullName -Raw).Trim() } catch { }
      if ($DryRun) { Write-Host "  would clear the deferred note $($e.FullName)"; continue }
      if ($target -and (Test-Path -LiteralPath $target)) {
        try { Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction Stop } catch { }
      }
      if ($target -and (Test-Path -LiteralPath $target)) { $parkLeft += $target; continue }
      try {
        Remove-Item -LiteralPath $e.FullName -Force -ErrorAction Stop
        Write-Host "  cleared the deferred note $($e.FullName)"
        $swept++
      } catch { $parkLeft += $e.FullName }
      continue
    }
    if ($DryRun) { Write-Host "  would sweep parked leftover $($e.FullName)"; continue }
    try {
      Remove-Item -LiteralPath $e.FullName -Recurse -Force -ErrorAction Stop
      Write-Host "  swept parked leftover $($e.FullName)"
      $swept++
    } catch { $parkLeft += $e.FullName }
  }
}
if (-not $DryRun -and $swept -gt 0) {
  Write-Host ("  swept {0} parked leftover(s) the gateway's startup sweep would not reach" -f $swept)
}
if ($parkLeft.Count -gt 0) {
  Write-Warning ("{0} parked leftover(s) are still locked. They are inert (no manifest, outside plugins\) and safe to delete by hand:" -f $parkLeft.Count)
  foreach ($p in $parkLeft) { Write-Warning "  $p" }
}

# Post-phase: scrub the config flags the CLI cannot remove, so a reinstall
# starts from a clean registration state (observed 2026-11-13: a reinstall
# re-added them and the wipe left them behind).
foreach ($h in $everyDir) {
  Strip-ConfigRefs (Join-Path $h 'config.yaml')
}

Write-Host ''
if ($DryRun) {
  $wouldPrune = @(Get-WipeBackups)
  if ($wouldPrune.Count -gt 0) {
    Write-Host ("  would prune {0} backup file(s) left by earlier wipes" -f $wouldPrune.Count)
    Write-Host '    (auth.json backups hold the Pandora session in plaintext)'
  }
  Write-Host 'Dry run: nothing was changed.' -ForegroundColor Yellow
  if (-not $Yes -and $Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' }
  exit 0
}

# Success means nothing Pandora-shaped is left in a plugins\ directory. Trees
# parked out of plugins\ were swept above, so they no longer count against
# success; a tree still in plugins\ does - report it, and leave the copy-out
# script in place so "close Hermes and re-run" is actually possible.
$stillThere = @($everyDir | ForEach-Object { Join-Path $_ 'plugins\pandora' } |
  Where-Object { Test-Path -LiteralPath $_ })
if ($stillThere.Count -gt 0) {
  Write-Host 'NOT fully removed: a plugin tree is still in a plugins\ directory:' -ForegroundColor Red
  foreach ($t in $stillThere) { Write-Host ("  " + $t) -ForegroundColor Red }
  if ($env:PANDORA_WIPE_COPY -and (Test-Path -LiteralPath $env:PANDORA_WIPE_COPY)) {
    Write-Host 'The script is still available here; close Hermes and re-run it:' -ForegroundColor Yellow
    Write-Host ("  powershell -ExecutionPolicy Bypass -File `"" + $env:PANDORA_WIPE_COPY + "`"") -ForegroundColor Yellow
  } else {
    Write-Host 'Close Hermes, re-download the script, and re-run it:' -ForegroundColor Yellow
    Write-Host '  https://raw.githubusercontent.com/36North/Pandora-for-Hermes/main/pandora/scripts/full-wipe-pandora-plugin.ps1' -ForegroundColor Yellow
  }
  if (-not $Yes -and $Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' }
  exit 1
}

Write-Host 'Done. Close and reopen Hermes Desktop; a reinstall now starts signed out.' -ForegroundColor Green
if ($deferred.Count -gt 0) {
  Write-Host ("  ({0} tree(s) parked out of plugins\; the notes above say whether a" -f $deferred.Count) -ForegroundColor Yellow
  Write-Host '   gateway start will collect them or a re-run is needed)' -ForegroundColor Yellow
}
# Prune the backups now that the wipe succeeded. A FAILED run never reaches this
# (the exit-1 path above returns first), so its backups survive for recovery.
$pruned = 0
$pruneFailed = @()
foreach ($f in @(Get-WipeBackups)) {
  try {
    Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop
    $pruned++
  } catch { $pruneFailed += $f.FullName }
}
if ($pruned -gt 0) {
  Write-Host ("  pruned {0} backup file(s); auth.json backups held the session in plaintext" -f $pruned)
}
foreach ($p in $pruneFailed) {
  Write-Warning "could not prune backup (delete it by hand): $p"
}

# Remove the copy-out workspace on success: the directory the bootstrap created
# (env var), or - when a user re-ran the printed copy directly - the
# pandora-wipe-* folder this very script lives in. On failure both are kept so
# the printed re-run path stays valid.
$copyOutDirs = @()
if ($env:PANDORA_WIPE_COPYDIR) { $copyOutDirs += $env:PANDORA_WIPE_COPYDIR }
if ($PSCommandPath) {
  $selfDir = Split-Path -Parent $PSCommandPath
  if ($selfDir -match '[\\/]pandora-wipe-\d{8}-\d{6}$') { $copyOutDirs += $selfDir }
}
foreach ($d in @($copyOutDirs | Select-Object -Unique)) {
  if (Test-Path -LiteralPath $d) { Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue }
}
if (-not $Yes -and $Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' }
exit 0
