param(
    [Parameter(Mandatory = $true)][string]$CurrentPath,
    [Parameter(Mandatory = $true)][string]$StagedPath,
    [Parameter(Mandatory = $true)][int]$ParentPid,
    [Parameter(Mandatory = $true)][string]$CurrentVersion,
    [Parameter(Mandatory = $true)][string]$LatestVersion
)

$ErrorActionPreference = "Stop"
$current = [IO.Path]::GetFullPath($CurrentPath)
$staged = [IO.Path]::GetFullPath($StagedPath)
$appDir = [IO.Path]::GetDirectoryName($current)

# Keep this script pure ASCII so Windows PowerShell 5.1 never mis-decodes UTF-8 without BOM as GBK.
$updateDirName = "$([char]0x66f4)$([char]0x65b0)$([char]0x4e34)$([char]0x65f6)$([char]0x6587)$([char]0x4ef6)"
$backupDirName = "$([char]0x66f4)$([char]0x65b0)$([char]0x5907)$([char]0x4efd)"
$logDirName = "$([char]0x66f4)$([char]0x65b0)$([char]0x65e5)$([char]0x5fd7)"

$updateDir = [IO.Path]::GetFullPath((Join-Path $appDir $updateDirName))
$backupDir = Join-Path $appDir $backupDirName
$logDir = Join-Path $appDir $logDirName
$backup = Join-Path $backupDir "Fusion.Downloader.previous.exe"
$logPath = Join-Path $logDir "latest-update.log"

New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Write-UpdateLog([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    [IO.File]::AppendAllText($logPath, $line + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
}

function Wait-ExecutableRelease([string]$TargetPath, [int]$TimeoutSeconds = 30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $holders = @(
            Get-Process -ErrorAction SilentlyContinue | Where-Object {
                try {
                    $_.Path -and ([IO.Path]::GetFullPath($_.Path) -ieq $TargetPath)
                }
                catch {
                    $false
                }
            }
        )
        if ($holders.Count -eq 0) {
            return
        }
        Start-Sleep -Milliseconds 500
    }
}

function Move-WithRetry([string]$Source, [string]$Destination, [int]$Attempts = 15) {
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            Move-Item -LiteralPath $Source -Destination $Destination -Force
            return
        }
        catch {
            if ($attempt -ge $Attempts) {
                throw
            }
            Start-Sleep -Seconds 1
        }
    }
}

try {
    if (-not $staged.StartsWith($updateDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Staged executable is outside the owned update directory."
    }
    if (-not (Test-Path -LiteralPath $current -PathType Leaf)) {
        throw "Current executable does not exist."
    }
    if (-not (Test-Path -LiteralPath $staged -PathType Leaf)) {
        throw "Staged executable does not exist."
    }

    Write-UpdateLog "Waiting for version $CurrentVersion to exit before installing $LatestVersion."
    try {
        Wait-Process -Id $ParentPid -Timeout 120 -ErrorAction Stop
    }
    catch {
        if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
            throw "The application did not exit within 120 seconds."
        }
    }
    Wait-ExecutableRelease -TargetPath $current -TimeoutSeconds 30

    if (Test-Path -LiteralPath $backup) {
        Remove-Item -LiteralPath $backup -Force
    }
    Move-WithRetry -Source $current -Destination $backup
    try {
        Move-WithRetry -Source $staged -Destination $current
        $newProcess = Start-Process -FilePath $current -WorkingDirectory $appDir -PassThru -WindowStyle Normal
        Start-Sleep -Seconds 5
        if ($newProcess.HasExited) {
            throw "The updated application exited during startup verification."
        }
        Write-UpdateLog "Update to $LatestVersion installed and startup verification passed. Backup: $backup"
    }
    catch {
        if (Test-Path -LiteralPath $current) {
            Remove-Item -LiteralPath $current -Force
        }
        Move-WithRetry -Source $backup -Destination $current
        Start-Process -FilePath $current -WorkingDirectory $appDir -WindowStyle Normal | Out-Null
        throw
    }
}
catch {
    Write-UpdateLog ("Update failed: " + $_.Exception.Message)
    exit 1
}

exit 0
