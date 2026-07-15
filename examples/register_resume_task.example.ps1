<#
.SYNOPSIS
    Example: register a Windows Scheduled Task that runs session_resume_watch.ps1
    on a recurring interval.

.DESCRIPTION
    This is a copy-paste starting point, not a one-click installer -- read it,
    adjust the paths, and review what `schtasks /Create` would do before
    running it. It relies only on `schtasks.exe`, so it works on stock
    Windows without extra modules.

    The registered task runs:
        <pwsh-or-powershell> -NoProfile -ExecutionPolicy Bypass \
            -File <RepoRoot>\scripts\session_resume_watch.ps1 \
            -ProjectPath <ProjectPath> [-NotifyCommand <NotifyCommand>]
    every -IntervalMinutes minutes.

.PARAMETER ProjectPath
    The project the watcher should resume sessions in (passed through to
    session_resume_watch.ps1 -ProjectPath).

.PARAMETER RepoRoot
    Path where this cc-worktree-ops checkout lives (so the task can find
    scripts\session_resume_watch.ps1).

.PARAMETER TaskName
    Name of the Windows Scheduled Task. Defaults to 'ClaudeSessionResumeWatch'.

.PARAMETER NotifyCommand
    Optional notification command forwarded to the watcher's -NotifyCommand.

.PARAMETER IntervalMinutes
    How often the task runs, in minutes. Defaults to 30.

.EXAMPLE
    powershell -File examples\register_resume_task.example.ps1 `
        -ProjectPath 'C:\code\my-repo' `
        -RepoRoot 'C:\code\cc-worktree-ops' `
        -NotifyCommand 'python C:\code\my-repo\scripts\notify_hook.example.py'
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath,

    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,

    [string]$TaskName = 'ClaudeSessionResumeWatch',
    [string]$NotifyCommand = '',
    [int]$IntervalMinutes = 30
)

$watcherScript = Join-Path $RepoRoot 'scripts\session_resume_watch.ps1'
if (-not (Test-Path $watcherScript)) {
    throw "Could not find session_resume_watch.ps1 under -RepoRoot '$RepoRoot' (looked for '$watcherScript')."
}

$pwshCmd = Get-Command pwsh -ErrorAction SilentlyContinue
$exe = if ($pwshCmd) { $pwshCmd.Source } else { (Get-Command powershell).Source }

$argumentList = "-NoProfile -ExecutionPolicy Bypass -File `"$watcherScript`" -ProjectPath `"$ProjectPath`""
if ($NotifyCommand) {
    $argumentList += " -NotifyCommand `"$NotifyCommand`""
}

# /SC MINUTE /MO <n> = run every n minutes, indefinitely, starting now.
# /RL LIMITED = run with standard (non-elevated) privileges.
schtasks /Create /TN $TaskName /TR "`"$exe`" $argumentList" /SC MINUTE /MO $IntervalMinutes /RL LIMITED /F

Write-Host "Registered scheduled task '$TaskName', running every $IntervalMinutes minute(s)."
Write-Host "Inspect it with:  schtasks /Query /TN `"$TaskName`" /V /FO LIST"
Write-Host "Remove it with:   schtasks /Delete /TN `"$TaskName`" /F"
