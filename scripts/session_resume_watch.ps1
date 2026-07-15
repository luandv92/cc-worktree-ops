<#
.SYNOPSIS
    Auto-resume an interrupted Claude Code session after a usage-limit reset.

.DESCRIPTION
    When a long Claude Code session runs out of its usage-limit window
    (Claude subscriptions reset on a rolling multi-hour window), the session
    stops and would otherwise need a human to come back and re-run it. This
    watcher is meant to run on a recurring schedule (e.g. every 30 minutes
    via Windows Task Scheduler -- see examples/register_resume_task.example.ps1).

    It looks for a flag file written by the interrupted session in the form:

        <ISO-8601 timestamp of the reset>|<resume prompt>

    If the reset time is still in the future, it exits immediately (nothing
    to do yet). Once the reset time has passed, it consumes the flag file
    (renames it to ".done" BEFORE launching anything, so a hang or crash
    can't cause a double-fire on the next scheduled run) and relaunches the
    Claude Code CLI headless with `claude -c -p <prompt>`, continuing the
    most recent conversation.

    This script does not do anything about context-window compaction --
    the Claude Code harness already re-invokes itself for that. This is
    strictly for the case where the *usage limit* (not just the context
    window) was hit and the CLI process exited.

.PARAMETER ProjectPath
    Path to the project the session should resume in. Defaults to the
    current directory. The watcher `Set-Location`s here before invoking
    `claude -c -p`, so relative paths inside the resumed session resolve
    correctly.

.PARAMETER ClaudeExe
    Optional explicit path to the `claude` executable. If omitted, it is
    auto-detected via `Get-Command claude`, falling back to the common
    per-user npm global install path. If neither resolves, the script logs
    a clear error and exits non-zero instead of failing silently.

.PARAMETER FlagFile
    Path to the flag file written by the interrupted session. Defaults to
    `<ProjectPath>\data\RESUME_AFTER.txt`.

.PARAMETER NotifyCommand
    Optional external command invoked best-effort as `<NotifyCommand>
    "<message>"` on notable events (reset reached, resume succeeded, resume
    failed, claude CLI missing). Wire this to whatever you use for alerts --
    see examples/notify_hook.example.py for a stub. Leave empty to disable
    notifications entirely.

.PARAMETER MaxSessionHours
    Safety cap on how long the relaunched `claude -c -p` is allowed to run
    before this watcher gives up waiting and terminates it. Defaults to 5
    hours (roughly one usage-limit window). This does not prevent Claude
    Code's own compaction/continuation behavior -- it only stops this
    watcher process from waiting forever if something hangs.

.EXAMPLE
    powershell -File scripts\session_resume_watch.ps1 -ProjectPath C:\code\my-repo

.EXAMPLE
    powershell -File scripts\session_resume_watch.ps1 `
        -ProjectPath C:\code\my-repo `
        -NotifyCommand "python C:\code\my-repo\scripts\notify.py"

.NOTES
    This file is kept plain ASCII on purpose: Windows PowerShell 5.1 reads a
    BOM-less .ps1 using the system ANSI code page, and accented characters
    or emoji silently corrupt on read in that mode. Keep edits ASCII-only.
#>
param(
    [string]$ProjectPath = (Get-Location).Path,
    [string]$ClaudeExe = '',
    [string]$FlagFile = '',
    [string]$NotifyCommand = '',
    [int]$MaxSessionHours = 5
)

$ErrorActionPreference = 'Continue'

if (-not $FlagFile) { $FlagFile = Join-Path $ProjectPath 'data\RESUME_AFTER.txt' }
$LogFile = Join-Path $ProjectPath 'data\session_resume.log'
$DefaultResumePrompt = 'Resume from the last checkpoint and continue any pending tasks where you left off, without asking for confirmation.'
$AuthFailurePattern = 'not logged in|/login|authentication|invalid.*api.*key|unauthorized|expired|no active subscription|please upgrade|usage limit|credit balance'

function Write-Log {
    param([string]$Message)
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    $logDir = Split-Path -Parent $LogFile
    if ($logDir -and -not (Test-Path $logDir)) {
        New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    }
    $line | Out-File -Append -Encoding utf8 $LogFile
}

function Invoke-Notify {
    param([string]$Command, [string]$Message)
    if (-not $Command) { return }
    try {
        $escaped = $Message -replace '"', '""'
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = 'cmd.exe'
        $psi.Arguments = '/c ' + $Command + ' "' + $escaped + '"'
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        $proc.WaitForExit(25000) | Out-Null
    } catch {
        # Best-effort only: a broken notifier must never break the watcher.
    }
}

function Resolve-ClaudeExe {
    param([string]$ExplicitPath)
    if ($ExplicitPath -and (Test-Path $ExplicitPath)) { return $ExplicitPath }
    $cmd = Get-Command claude -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $npmGlobal = Join-Path $env:APPDATA 'npm\claude.cmd'
    if (Test-Path $npmGlobal) { return $npmGlobal }
    return $null
}

function Invoke-ClaudeResume {
    param(
        [string]$ClaudePath,
        [string]$Prompt,
        [string]$WorkDir,
        [int]$TimeoutHours
    )
    $stdoutFile = [System.IO.Path]::GetTempFileName()
    $stderrFile = [System.IO.Path]::GetTempFileName()
    $result = [ordered]@{ Output = ''; ExitCode = -1; TimedOut = $false }
    try {
        # -c continues the most recent conversation; -p runs headless.
        # No --dangerously-skip-permissions here: this relies on whatever
        # permission allowlist the target project already has configured.
        $proc = Start-Process -FilePath $ClaudePath `
            -ArgumentList @('-c', '-p', $Prompt) `
            -WorkingDirectory $WorkDir `
            -NoNewWindow -PassThru `
            -RedirectStandardOutput $stdoutFile `
            -RedirectStandardError $stderrFile

        $timeoutMs = [int]([math]::Max(1, $TimeoutHours)) * 3600 * 1000
        $exited = $proc.WaitForExit($timeoutMs)
        if (-not $exited) {
            $result.TimedOut = $true
            try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch {}
        } else {
            $result.ExitCode = $proc.ExitCode
        }
    } catch {
        $result.Output = "failed to launch claude: $_"
        return $result
    }
    $out = ''
    if (Test-Path $stdoutFile) { $out += (Get-Content $stdoutFile -Raw -ErrorAction SilentlyContinue) }
    if (Test-Path $stderrFile) { $out += (Get-Content $stderrFile -Raw -ErrorAction SilentlyContinue) }
    Remove-Item $stdoutFile, $stderrFile -Force -ErrorAction SilentlyContinue
    $result.Output = $out
    return $result
}

# --- main -------------------------------------------------------------

if (-not (Test-Path $FlagFile)) { exit 0 }

$raw = (Get-Content $FlagFile -Raw).Trim()
if (-not $raw) {
    Move-Item $FlagFile "$FlagFile.bad" -Force
    exit 0
}

$parts = $raw -split '\|', 2
try {
    $resetAt = [datetime]::Parse($parts[0].Trim())
} catch {
    Write-Log "unreadable flag file content: $raw"
    Move-Item $FlagFile "$FlagFile.bad" -Force
    exit 1
}

$prompt = $DefaultResumePrompt
if ($parts.Count -gt 1 -and $parts[1].Trim()) { $prompt = $parts[1].Trim() }

if ((Get-Date) -lt $resetAt) { exit 0 }   # still inside the usage-limit window

# One-shot: consume the flag BEFORE firing anything, so a hang or crash
# below can never cause this to fire twice on the next scheduled run.
Move-Item $FlagFile "$FlagFile.done" -Force
Write-Log ("reset time reached ({0}). Launching claude -c -p ..." -f $resetAt)

$claude = Resolve-ClaudeExe -ExplicitPath $ClaudeExe
if (-not $claude) {
    $errMsg = 'claude CLI not found on PATH and no valid -ClaudeExe override was given. Install Claude Code or pass -ClaudeExe <path-to-claude>.'
    Write-Log $errMsg
    Invoke-Notify -Command $NotifyCommand -Message ("Session resume watcher: " + $errMsg)
    exit 1
}

Invoke-Notify -Command $NotifyCommand -Message ("Usage limit reset reached - resuming the Claude Code session automatically. Prompt: " + $prompt)

$run = Invoke-ClaudeResume -ClaudePath $claude -Prompt $prompt -WorkDir $ProjectPath -TimeoutHours $MaxSessionHours
Add-Content -Path $LogFile -Value $run.Output -Encoding utf8

if ($run.TimedOut) {
    Write-Log ("claude -c -p exceeded MaxSessionHours ({0}h) - process was stopped." -f $MaxSessionHours)
    Invoke-Notify -Command $NotifyCommand -Message ("Session resume watcher: claude -c -p ran past the " + $MaxSessionHours + "h safety limit and was stopped.")
    exit 0
}

Write-Log ("claude -c -p finished (exit={0})." -f $run.ExitCode)

$authFail = ($run.ExitCode -ne 0)
if ($run.Output -match $AuthFailurePattern) { $authFail = $true }

if ($authFail) {
    Write-Log 'claude -c -p failed or did not authenticate (subscription may be cancelled, expired, or out of credit).'
    $failMsg = 'Claude Code did not resume the session successfully (exit=' + $run.ExitCode + '). Likely cause: subscription cancelled, expired, or out of credit. Any separately scheduled automation in this project is unaffected -- this only pauses automatic resumption of interactive engineering work. Renew when you can.'
    Invoke-Notify -Command $NotifyCommand -Message $failMsg
} else {
    Invoke-Notify -Command $NotifyCommand -Message 'Claude Code session resumed successfully after the usage-limit reset.'
}

exit 0
