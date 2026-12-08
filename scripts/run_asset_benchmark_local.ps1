param(
    [string]$OrganizationId = $env:VISIONFLOW_ORGANIZATION_ID,
    [string]$RunId
)

$ErrorActionPreference = 'Stop'
$backendDir = Split-Path -Parent $PSScriptRoot
$composeFile = Join-Path $backendDir 'deploy\asset-benchmark\compose.yaml'
$ownedEnvironment = [System.Collections.Generic.List[string]]::new()
$secretDirectory = $null

function New-RestrictedSecretDirectory {
    $path = Join-Path ([IO.Path]::GetTempPath()) ("visionflow-asset-benchmark-{0}" -f [guid]::NewGuid().ToString('N'))
    [IO.Directory]::CreateDirectory($path) | Out-Null

    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $identity,
        [Security.AccessControl.FileSystemRights]::FullControl,
        [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',
        [Security.AccessControl.PropagationFlags]::None,
        [Security.AccessControl.AccessControlType]::Allow
    )
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $path -AclObject $acl
    return $path
}

try {
    if (-not (Test-Path -LiteralPath $composeFile)) {
        throw "Local benchmark Compose file is missing: $composeFile"
    }
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { throw 'Docker Desktop is not ready.' }

    if ([string]::IsNullOrWhiteSpace($OrganizationId)) {
        $OrganizationId = Read-Host -Prompt 'VisionFlow organization ID'
    }
    $parsedOrganizationId = [guid]::Empty
    if (-not [guid]::TryParse($OrganizationId, [ref]$parsedOrganizationId)) {
        throw 'OrganizationId must be a valid UUID.'
    }

    $secretDirectory = New-RestrictedSecretDirectory
    $pexelsSecretFile = Join-Path $secretDirectory 'pexels_api_key'
    $pixabaySecretFile = Join-Path $secretDirectory 'pixabay_api_key'
    & (Join-Path $backendDir 'venv\Scripts\python.exe') `
        (Join-Path $backendDir 'scripts\materialize_asset_benchmark_secrets.py') `
        --organization-id $parsedOrganizationId.ToString() `
        --pexels-output $pexelsSecretFile `
        --pixabay-output $pixabaySecretFile
    if ($LASTEXITCODE -ne 0) { throw 'Vault credential materialization failed.' }

    [Environment]::SetEnvironmentVariable('VISIONFLOW_PEXELS_SECRET_FILE', $pexelsSecretFile, 'Process')
    [Environment]::SetEnvironmentVariable('VISIONFLOW_PIXABAY_SECRET_FILE', $pixabaySecretFile, 'Process')
    $ownedEnvironment.Add('VISIONFLOW_PEXELS_SECRET_FILE')
    $ownedEnvironment.Add('VISIONFLOW_PIXABAY_SECRET_FILE')

    if ([string]::IsNullOrWhiteSpace($RunId)) {
        $RunId = '{0}-{1}' -f ([DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')), ([guid]::NewGuid().ToString('N').Substring(0, 8))
    }
    if ($RunId -notmatch '^[A-Za-z0-9._-]+$') {
        throw 'RunId may contain only letters, digits, dot, underscore and hyphen.'
    }
    [Environment]::SetEnvironmentVariable('VISIONFLOW_BENCHMARK_RUN_ID', $RunId, 'Process')
    $ownedEnvironment.Add('VISIONFLOW_BENCHMARK_RUN_ID')

    Write-Host "[*] Building isolated Python 3.12 benchmark image..."
    docker compose -f $composeFile build benchmark
    if ($LASTEXITCODE -ne 0) { throw 'Local benchmark image build failed.' }

    Write-Host "[*] Running/resuming benchmark $RunId..."
    docker compose -f $composeFile run --rm benchmark
    if ($LASTEXITCODE -ne 0) { throw 'Local benchmark was blocked or failed.' }

    $resultPath = Join-Path $backendDir "reports\asset-phase19\$RunId"
    Write-Host "[OK] Blind benchmark packet: $resultPath"
} finally {
    foreach ($name in $ownedEnvironment) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    if ($secretDirectory -and (Test-Path -LiteralPath $secretDirectory)) {
        Remove-Item -LiteralPath $secretDirectory -Recurse -Force
    }
}
