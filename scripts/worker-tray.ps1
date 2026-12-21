<#
.SYNOPSIS
    Clean Media Worker tray icon: live status, start/restart, pause, log.

.DESCRIPTION
    A notification-area icon that is always there, so you can see at a glance
    whether the worker is up and what it is doing, and fix it in one click.

      green dot   online, idle
      blue dot    online, working (tooltip shows the job and its progress)
      grey dot    online, queue paused
      red dot     offline / not answering

    Right-click menu: open the review page, restart (or start) the worker,
    pause/resume the queue, view recent activity, and the full manage menu.
    Restart goes through `install-service.ps1 -Restart` (elevated, so Windows
    asks for permission) -- the one safe way to restart, because a bare
    Stop/Start of the scheduled task leaves an orphaned old worker serving
    stale code on the port.

    A balloon pops up when the worker goes offline or comes back, and when a
    job finishes or fails, so a long pass doesn't need watching.

    Installed to run at login by `install-service.ps1` (and by
    `install-tray.ps1` on its own). Polls without ever blocking the icon: a
    slow or dead worker never freezes the menu.

.PARAMETER SelfTest
    Build the icon and menu, poll the worker once, print the result and exit
    (no window, no tray icon left behind). Used to check the script works.
#>
param(
    [string]$TaskName = 'CleanMediaWorker',
    [int]$Port = 8765,
    [switch]$SelfTest
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Net.Http

# One tray per user session: a second launch (login + a manual start) exits.
$created = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\CleanMediaWorkerTray-$Port", [ref]$created)
if (-not $created -and -not $SelfTest) { return }

$base = "http://127.0.0.1:$Port"
$stateDir = Join-Path $env:LOCALAPPDATA 'CleanMedia'
$logPath = Join-Path $stateDir 'worker.log'
$installService = Join-Path $PSScriptRoot 'install-service.ps1'
$manageScript = Join-Path $PSScriptRoot 'worker-manage.ps1'

# -- icons ---------------------------------------------------------------------

function New-DotIcon([System.Drawing.Color]$color) {
    $bmp = New-Object System.Drawing.Bitmap 32, 32
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.Clear([System.Drawing.Color]::Transparent)
    # A film-frame square with a status dot: recognisable at 16px.
    $frame = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(235, 40, 44, 52))
    $g.FillRectangle($frame, 2, 4, 28, 24)
    $hole = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 200, 205, 215))
    foreach ($x in 5, 12, 19, 26) { $g.FillRectangle($hole, $x - 1, 6, 3, 3); $g.FillRectangle($hole, $x - 1, 23, 3, 3) }
    $dot = New-Object System.Drawing.SolidBrush $color
    $g.FillEllipse($dot, 9, 9, 14, 14)
    $g.Dispose()
    return [System.Drawing.Icon]::FromHandle($bmp.GetHicon())
}

$icons = @{
    online  = New-DotIcon ([System.Drawing.Color]::FromArgb(255, 46, 190, 90))
    busy    = New-DotIcon ([System.Drawing.Color]::FromArgb(255, 70, 140, 255))
    paused  = New-DotIcon ([System.Drawing.Color]::FromArgb(255, 150, 158, 170))
    offline = New-DotIcon ([System.Drawing.Color]::FromArgb(255, 230, 70, 70))
}

# -- polling (never blocks the UI thread) -------------------------------------

$http = New-Object System.Net.Http.HttpClient
# /api/health probes the local Ollama too, which can take a few seconds when
# it's not running; give it room before calling the worker offline.
$http.Timeout = [TimeSpan]::FromSeconds(10)

$state = [PSCustomObject]@{
    Online      = $null      # $null = unknown yet
    Version     = ''
    Paused      = $false
    QueueSize   = 0
    Active      = @()        # running jobs
    Known       = @{}        # job id -> engine/name, to announce finishes
    HealthTask  = $null
    JobsTask    = $null
    Fails       = 0
    ClaudeHold  = ''
    Finished    = @()
    Failed      = @()
    LastSummary = [datetime]::MinValue
}

function Get-FilmName([string]$path) {
    if (-not $path) { return '' }
    return [System.IO.Path]::GetFileNameWithoutExtension($path)
}

function Get-EngineLabel($job) {
    switch ($job.engine) {
        'vlm'       { if ($job.options.backend -eq 'claude') { 'Visual (Claude)' } else { 'Visual' } }
        'whisper'   { 'Profanity (speech)' }
        'subtitles' { 'Profanity (subtitles)' }
        'verify'    { 'Double-check' }
        'dialogue'  { 'Missed words' }
        'render'    { 'Render' }
        default     { $job.engine }
    }
}

function Show-Balloon([string]$title, [string]$text, [string]$kind = 'Info') {
    if ($SelfTest) { Write-Host "balloon: $title - $text"; return }
    $script:tray.BalloonTipTitle = $title
    $script:tray.BalloonTipText = $text
    $script:tray.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::$kind
    $script:tray.ShowBalloonTip(5000)
}

function Update-FromHealth([string]$json) {
    $h = $json | ConvertFrom-Json
    $wasOnline = $state.Online
    $state.Online = $true
    $state.Fails = 0
    $state.Version = $h.version
    $state.Paused = [bool]$h.paused
    $state.QueueSize = [int]$h.queueSize
    $hold = "$($h.claudeHold)"
    if ($hold -and -not $state.ClaudeHold) { Show-Balloon 'Claude paused' 'Claude credit or spending limit reached. Add credit or wait for the limit to reset, then Resume queue.' 'Warning' }
    $state.ClaudeHold = $hold
    if ($wasOnline -eq $false) { Show-Balloon 'Clean Media Worker' "Back online (v$($h.version))." }
}

function Update-FromJobs([string]$json) {
    # Windows PowerShell 5.1's ConvertFrom-Json emits a JSON array as ONE
    # object; piping it through ForEach-Object enumerates the jobs (wrapping
    # it in @() would not -- that made the whole list look like one job).
    $jobs = @($json | ConvertFrom-Json | ForEach-Object { $_ })
    $running = @($jobs | Where-Object { $_.status -eq 'running' -or $_.status -eq 'rendering' })
    $state.Active = $running
    # Collect what finished since the last poll. Pop-ups are batched (see
    # Send-JobSummary): one per job turned a burst of quick jobs into a
    # stream of notifications.
    foreach ($id in @($state.Known.Keys)) {
        $j = $jobs | Where-Object { $_.id -eq $id } | Select-Object -First 1
        if ($j -and $j.status -in 'completed', 'rendered', 'failed', 'cancelled') {
            # Re-apply jobs are instant bookkeeping: never worth a pop-up.
            if (-not $j.options.reapply -and $j.status -ne 'cancelled') {
                $what = "$(Get-EngineLabel $j) - $(Get-FilmName $j.mediaPath)"
                if ($j.status -eq 'failed') {
                    $why = ("$($j.error)" -split "`n")[0]
                    $state.Failed += "$what`: $why"
                } else {
                    $state.Finished += $what
                }
            }
            $state.Known.Remove($id)
        } elseif (-not $j) {
            $state.Known.Remove($id)
        }
    }
    foreach ($j in $running) { $state.Known[$j.id] = $true }
    Send-JobSummary
}

function Send-JobSummary {
    # At most one job pop-up a minute, summarising everything since the last.
    $n = $state.Finished.Count + $state.Failed.Count
    if ($n -eq 0) { return }
    if (((Get-Date) - $state.LastSummary).TotalSeconds -lt 60) { return }
    if ($n -eq 1 -and $state.Failed.Count -eq 1) {
        Show-Balloon 'Job failed' $state.Failed[0] 'Warning'
    } elseif ($n -eq 1) {
        Show-Balloon 'Job finished' $state.Finished[0]
    } else {
        $title = "$($state.Finished.Count) job(s) finished" + $(if ($state.Failed.Count) { ", $($state.Failed.Count) failed" } else { '' })
        $lines = @($state.Failed | Select-Object -First 2) + @($state.Finished | Select-Object -First 2)
        $kind = if ($state.Failed.Count) { 'Warning' } else { 'Info' }
        Show-Balloon $title (($lines -join "`n") + $(if ($n -gt $lines.Count) { "`n...and $($n - $lines.Count) more" } else { '' })) $kind
    }
    $state.Finished = @()
    $state.Failed = @()
    $state.LastSummary = Get-Date
}

function Invoke-Poll {
    # Health: start one request at a time; harvest it when it completes.
    if ($state.HealthTask -and $state.HealthTask.IsCompleted) {
        $t = $state.HealthTask; $state.HealthTask = $null
        if ($t.Status -eq 'RanToCompletion') {
            try { Update-FromHealth $t.Result } catch { }
        } else {
            $state.Fails++
            # Two misses in a row before calling it down: one slow answer
            # (a busy NAS walk) isn't an outage.
            if ($state.Fails -ge 2 -and $state.Online -ne $false) {
                $wasKnown = $state.Online -eq $true
                $state.Online = $false
                $state.Active = @()
                if ($wasKnown) { Show-Balloon 'Clean Media Worker' 'Not answering. Right-click the tray icon and choose Restart.' 'Warning' }
            } elseif ($state.Online -eq $null) { $state.Online = $false }
        }
    }
    if (-not $state.HealthTask) { $state.HealthTask = $http.GetStringAsync("$base/api/health") }

    if ($state.JobsTask -and $state.JobsTask.IsCompleted) {
        $t = $state.JobsTask; $state.JobsTask = $null
        if ($t.Status -eq 'RanToCompletion') { try { Update-FromJobs $t.Result } catch { } }
    }
    if (-not $state.JobsTask -and $state.Online) {
        $state.JobsTask = $http.GetStringAsync("$base/api/jobs?recentLimit=5")
    }
}

function Get-StatusText {
    if ($state.Online -eq $null) { return 'Clean Media: checking...' }
    if (-not $state.Online) { return 'Clean Media: OFFLINE' }
    if ($state.Active.Count) {
        $j = $state.Active[0]
        $pct = [int]([double]($j.progress | Select-Object -First 1) * 100)
        $more = if ($state.Active.Count -gt 1) { " (+$($state.Active.Count - 1) more)" } else { '' }
        return "$(Get-EngineLabel $j) $pct% - $(Get-FilmName $j.mediaPath)$more"
    }
    if ($state.Paused) { return "Clean Media: queue paused ($($state.QueueSize) waiting)" }
    if ($state.ClaudeHold) { return "Clean Media: Claude paused (credit/limit)" }
    if ($state.QueueSize) { return "Clean Media: $($state.QueueSize) job(s) queued" }
    return "Clean Media: online, idle (v$($state.Version))"
}

function Get-StageText {
    if ($state.Online -and $state.Active.Count) { return "$($state.Active[0].stage)" }
    return ''
}

# -- actions -------------------------------------------------------------------

function Invoke-Restart {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $psArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$installService`"",
              '-TaskName', $TaskName, '-Port', $Port)
    if ($task) { $psArgs += '-Restart' }
    try {
        # Elevated: Windows shows its permission prompt. Not -Wait: the tray
        # keeps updating (it will show offline, then back online).
        Start-Process -FilePath 'powershell.exe' -ArgumentList $psArgs -Verb RunAs | Out-Null
        Show-Balloon 'Clean Media Worker' ($(if ($task) { 'Restarting...' } else { 'Setting up the background service...' }))
    } catch {
        Show-Balloon 'Restart cancelled' 'Windows permission was not given.' 'Warning'
    }
}

function Set-Paused([bool]$paused) {
    try {
        $body = New-Object System.Net.Http.StringContent ((@{ paused = $paused } | ConvertTo-Json), [System.Text.Encoding]::UTF8, 'application/json')
        $null = $http.PostAsync("$base/api/jobs/pause", $body)
        $state.Paused = $paused
    } catch { }
}

if ($SelfTest) {
    Invoke-Poll
    $deadline = (Get-Date).AddSeconds(12)
    while ((Get-Date) -lt $deadline -and $state.HealthTask -and -not $state.HealthTask.IsCompleted) { Start-Sleep -Milliseconds 200 }
    Invoke-Poll
    while ((Get-Date) -lt $deadline -and $state.JobsTask -and -not $state.JobsTask.IsCompleted) { Start-Sleep -Milliseconds 200 }
    Invoke-Poll
    # A second jobs read, so finishes between polls are exercised too.
    while ((Get-Date) -lt $deadline -and $state.JobsTask -and -not $state.JobsTask.IsCompleted) { Start-Sleep -Milliseconds 200 }
    Invoke-Poll
    while ((Get-Date) -lt $deadline -and $state.JobsTask -and -not $state.JobsTask.IsCompleted) { Start-Sleep -Milliseconds 200 }
    Invoke-Poll
    Write-Host ("icons: {0}" -f (($icons.Keys | Sort-Object) -join ', '))
    Write-Host ("status: {0}" -f (Get-StatusText))
    Write-Host ("stage: {0}" -f (Get-StageText))
    return
}

# -- tray ----------------------------------------------------------------------

$tray = New-Object System.Windows.Forms.NotifyIcon
$tray.Icon = $icons.offline
$tray.Text = 'Clean Media: checking...'
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$miStatus = $menu.Items.Add('Checking...'); $miStatus.Enabled = $false
$miStage = $menu.Items.Add(''); $miStage.Enabled = $false; $miStage.Visible = $false
$null = $menu.Items.Add('-')
$miOpen = $menu.Items.Add('Open review page')
$miRestart = $menu.Items.Add('Restart worker')
$miPause = $menu.Items.Add('Pause queue')
$null = $menu.Items.Add('-')
$miLog = $menu.Items.Add('View recent activity')
$miManage = $menu.Items.Add('More settings (media folders, VLM hosts)...')
$null = $menu.Items.Add('-')
$miQuit = $menu.Items.Add('Hide tray icon (worker keeps running)')
$tray.ContextMenuStrip = $menu

$miOpen.add_Click({ Start-Process "$base/api/review" })
$tray.add_DoubleClick({ Start-Process "$base/api/review" })
$miRestart.add_Click({ Invoke-Restart })
$miPause.add_Click({ Set-Paused (-not ($state.Paused -or $state.ClaudeHold)); $state.ClaudeHold = ''; Invoke-Poll })
$miLog.add_Click({ if (Test-Path $logPath) { Start-Process notepad.exe $logPath } else { Show-Balloon 'No activity yet' "Nothing logged at $logPath yet." } })
$miManage.add_Click({
    Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$manageScript`"", '-TaskName', $TaskName, '-Port', $Port)
})
$miQuit.add_Click({ $tray.Visible = $false; [System.Windows.Forms.Application]::Exit() })

function Update-Tray {
    Invoke-Poll
    $status = Get-StatusText
    $stage = Get-StageText
    $icon = if (-not $state.Online) { 'offline' } elseif ($state.Active.Count) { 'busy' } elseif ($state.Paused) { 'paused' } else { 'online' }
    $tray.Icon = $icons[$icon]
    # NotifyIcon.Text is capped at 63 characters.
    $tip = if ($stage) { "$status`n$stage" } else { $status }
    if ($tip.Length -gt 63) { $tip = $tip.Substring(0, 62) + [char]0x2026 }
    $tray.Text = $tip
    $miStatus.Text = $status
    $miStage.Text = $stage
    $miStage.Visible = [bool]$stage
    $miRestart.Text = if ($state.Online -eq $false) { 'Start worker' } else { 'Restart worker' }
    $miPause.Text = if ($state.Paused -or $state.ClaudeHold) { 'Resume queue' } else { 'Pause queue (running job finishes)' }
    $miPause.Enabled = [bool]$state.Online
}

$timer = New-Object System.Windows.Forms.Timer
# Fast while something is running so progress feels live; calmer when idle.
$timer.Interval = 1500
$timer.add_Tick({
    # A tray must never die on one bad update (an odd response, a worker
    # mid-restart): WinForms shows an unhandled-exception dialog otherwise.
    try { Update-Tray } catch { $tray.Text = 'Clean Media: status error (retrying)' }
    $timer.Interval = if ($state.Active.Count) { 1500 } else { 4000 }
})
$timer.Start()
try { Update-Tray } catch { }

[System.Windows.Forms.Application]::Run()
$timer.Stop()
$tray.Visible = $false
$tray.Dispose()
$mutex.ReleaseMutex()
