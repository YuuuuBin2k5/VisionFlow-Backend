param(
    [string]$ApiBaseUrl = $env:VISIONFLOW_API_BASE_URL,
    [string]$TokenFile = 'D:\VisionFlow\.media_cache\desktop-main.worker-token.dpapi',
    [string]$WorkDir = 'D:\VisionFlowWorker',
    [string]$WorkerId = 'desktop-main',
    [switch]$Check,
    [int]$SoakSeconds = 0
)
$ErrorActionPreference = 'Stop'
if (-not $ApiBaseUrl) { throw 'Provide -ApiBaseUrl or VISIONFLOW_API_BASE_URL (HTTPS backend origin).' }
$backendDir = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $backendDir 'venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) { throw 'Backend virtualenv Python is missing.' }
if (-not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) { throw "Worker token file is missing: $TokenFile" }
$tokenPayload = (Get-Content -Raw -LiteralPath $TokenFile).Trim()
try {
    $workerSecure = ConvertTo-SecureString -String $tokenPayload
} catch {
    throw 'Could not decrypt the worker token for this Windows account. Recreate the DPAPI token file under the account that runs this worker.'
}
$workerToken = [System.Net.NetworkCredential]::new('', $workerSecure).Password
if ($workerToken.Length -lt 32) {
    Remove-Variable workerToken -ErrorAction SilentlyContinue
    Remove-Variable workerSecure -ErrorAction SilentlyContinue
    throw 'The worker token must contain at least 32 characters.'
}
$env:VISIONFLOW_WORKER_TOKEN = $workerToken
$env:VISIONFLOW_API_BASE_URL = $ApiBaseUrl
$env:VISIONFLOW_WORKER_ID = $WorkerId
$env:VISIONFLOW_WORKER_WORK_DIR = $WorkDir
$env:PYTHONUTF8 = '1'
$workerArgs = @('-m', 'worker.remote_render_worker')
if ($Check) { $workerArgs += '--check' }
if ($SoakSeconds -gt 0) { $workerArgs += @('--soak-seconds', "$SoakSeconds") }
Push-Location $backendDir
try {
    & $pythonExe @workerArgs
    $workerExit = $LASTEXITCODE
} finally {
    Remove-Item Env:VISIONFLOW_WORKER_TOKEN -ErrorAction SilentlyContinue
    Remove-Variable workerToken -ErrorAction SilentlyContinue
    Remove-Variable workerSecure -ErrorAction SilentlyContinue
    Remove-Variable tokenPayload -ErrorAction SilentlyContinue
    Pop-Location
}
exit $workerExit
