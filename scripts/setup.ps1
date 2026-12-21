[CmdletBinding()]
param(
    [switch]$PythonOnly,
    [string]$VulkanSdkPath,
    [switch]$InstallLocalSdk
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    throw 'uv is required for source setup. Install it from https://docs.astral.sh/uv/getting-started/installation/ and rerun setup.'
}

Push-Location -LiteralPath $root
$oldEnvironment = $env:UV_PROJECT_ENVIRONMENT
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $root '.venv'
    $interpreter = 'cpython-3.12-windows-x86_64-none'
    & $uv python install $interpreter --no-bin --no-registry
    if ($LASTEXITCODE) { throw "uv python install failed (exit $LASTEXITCODE)." }
    & $uv sync --locked --python $interpreter --managed-python --dev
    if ($LASTEXITCODE) { throw "uv sync failed (exit $LASTEXITCODE)." }
    if (-not $PythonOnly) {
        & "$PSScriptRoot\build-runtime.ps1" -VulkanSdkPath $VulkanSdkPath -InstallLocalSdk:$InstallLocalSdk
    }
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $oldEnvironment
    Pop-Location
}
