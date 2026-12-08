param(
    [string]$ApiBaseUrl = $env:VISIONFLOW_API_BASE_URL,
    [string]$TokenFile = 'D:\VisionFlow\.media_cache\desktop-main.worker-token.dpapi',
    [string]$WorkDir = 'D:\VisionFlowWorker',
    [string]$WorkerId = 'desktop-main',
    [switch]$Check,
    [int]$SoakSeconds = 0
)

$ErrorActionPreference = 'Stop'
$remoteLauncher = Join-Path $PSScriptRoot 'start_remote_worker.ps1'
if (-not (Test-Path -LiteralPath $remoteLauncher)) {
    throw "Local render worker launcher is missing: $remoteLauncher"
}
if (-not $ApiBaseUrl) {
    throw 'Set VISIONFLOW_API_BASE_URL or pass -ApiBaseUrl with the deployed HTTPS API origin.'
}
if ($SoakSeconds -lt 0) {
    throw '-SoakSeconds must be zero or greater.'
}

# This entrypoint intentionally starts only the outbound-only render worker.
# Planning, asset retrieval and workflow state remain on the deployed backend.
$workerParams = @{
    ApiBaseUrl = $ApiBaseUrl
    TokenFile = $TokenFile
    WorkDir = $WorkDir
    WorkerId = $WorkerId
    Check = $Check
    SoakSeconds = $SoakSeconds
}

Write-Host '[*] VisionFlow cloud API: configured'
Write-Host '[*] Local process: render worker only (no local database or pipeline daemon)'
& $remoteLauncher @workerParams
exit $LASTEXITCODE
