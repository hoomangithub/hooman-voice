[CmdletBinding()]
param(
    [string]$VulkanSdkPath,
    [switch]$InstallLocalSdk,
    [ValidateSet('2019', '2022')][string]$VisualStudioVersion,
    [ValidateRange(1, 128)][int]$Jobs = 8
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$build = Join-Path $root '.build'
$downloads = Join-Path $build 'downloads'
$python = Join-Path $root '.venv\Scripts\python.exe'
$extract = Join-Path $PSScriptRoot 'extract-runtime.py'
$pins = Get-Content -Raw -LiteralPath (Join-Path $root 'resources\runtimes.json') | ConvertFrom-Json

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE) { throw "$(Split-Path -Leaf $Executable) failed (exit $LASTEXITCODE): $($Arguments -join ' ')" }
}

function Get-PinnedDownload {
    param($Artifact)
    $path = Join-Path $downloads ([IO.Path]::GetFileName(([uri]$Artifact.url).AbsolutePath))
    if ((Test-Path -LiteralPath $path -PathType Leaf) -and
        (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $Artifact.sha256) {
        return $path
    }
    $part = "$path.$([guid]::NewGuid().ToString('N')).part"
    $previousProgress = $ProgressPreference
    try {
        $ProgressPreference = 'SilentlyContinue'
        Write-Host "Downloading $($Artifact.url)"
        Invoke-WebRequest -UseBasicParsing -Uri $Artifact.url -OutFile $part
        if ((Get-FileHash -LiteralPath $part -Algorithm SHA256).Hash -ne $Artifact.sha256) {
            throw "SHA-256 mismatch for $($Artifact.url)."
        }
        Move-Item -LiteralPath $part -Destination $path -Force
    } finally {
        $ProgressPreference = $previousProgress
        if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
    }
    return $path
}

function Get-ExactSdk {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Container)) { return }
    $header = Join-Path $Path 'Include\vulkan\vulkan_core.h'
    $expectedHeader = ([version]$pins.vulkan_sdk.version).Build
    foreach ($file in @($header, (Join-Path $Path 'Include\vulkan\vulkan.hpp'),
                        (Join-Path $Path 'Bin\glslc.exe'), (Join-Path $Path 'Lib\vulkan-1.lib'))) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { return }
    }
    if (-not (Select-String -LiteralPath $header -Pattern "^#define\s+VK_HEADER_VERSION\s+$expectedHeader\s*$" -Quiet)) { return }
    $spirv = Get-ChildItem -LiteralPath $Path -Recurse -File -Filter '*config.cmake' |
        Where-Object { $_.Name -in @('SPIRV-HeadersConfig.cmake', 'spirv-headers-config.cmake') } |
        Select-Object -First 1
    if ($spirv) {
        return @{ Root = (Resolve-Path -LiteralPath $Path).Path; Spirv = $spirv.DirectoryName }
    }
}

if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw 'Run this script in an x64 PowerShell process on Windows.'
}
$vswhere = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'Microsoft Visual Studio\Installer\vswhere.exe'
if (-not (Test-Path -LiteralPath $vswhere -PathType Leaf)) {
    throw 'Visual Studio Installer (vswhere.exe) is missing. Ask your administrator to install Visual Studio 2019 or 2022 Build Tools with the C++ x64/x86 workload and Windows SDK. No system-wide components were installed.'
}
$generators = [ordered]@{ '2019' = 'Visual Studio 16 2019'; '2022' = 'Visual Studio 17 2022' }
$vsRanges = @{ '2019' = '[16.0,17.0)'; '2022' = '[17.0,18.0)' }
$versions = if ($VisualStudioVersion) { @($VisualStudioVersion) } else { $generators.Keys }
$vs = $null
foreach ($year in $versions) {
    $vs = & $vswhere -latest -products '*' -version $vsRanges[$year] `
        -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($LASTEXITCODE) { throw "vswhere failed (exit $LASTEXITCODE)." }
    if ($vs) { break }
}
if (-not $vs) {
    throw 'The selected Visual Studio 2019/2022 installation with MSVC x64/x86 tools was not found. Install the Desktop development with C++ workload and Windows SDK before building.'
}
$kits = (Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows Kits\Installed Roots' -ErrorAction SilentlyContinue).KitsRoot10
$sdkIncludes = if ($kits) { Get-ChildItem -Path (Join-Path $kits 'Include\*') -Directory -ErrorAction SilentlyContinue }
$windowsSdk = $sdkIncludes | Where-Object {
    (Test-Path -LiteralPath (Join-Path $_.FullName 'um\Windows.h')) -and
    (Test-Path -LiteralPath (Join-Path $kits "Lib\$($_.Name)\um\x64\kernel32.lib")) -and
    (Test-Path -LiteralPath (Join-Path $kits "Lib\$($_.Name)\ucrt\x64\ucrt.lib"))
} | Select-Object -First 1
if (-not $windowsSdk) { throw 'A complete Windows 10 or 11 SDK with x64 UCRT and Win32 libraries is required. Add one via Visual Studio Installer.' }

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The project Python environment is missing. Run scripts\setup.ps1 -PythonOnly first.'
}
$cmake = $null
foreach ($candidate in @((Join-Path $vs 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe'),
                        (Join-Path $root '.venv\Scripts\cmake.exe'))) {
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    $banner = & $candidate --version | Select-Object -First 1
    if (-not $LASTEXITCODE -and $banner -match '^cmake version (\d+\.\d+\.\d+)' -and
        [version]$Matches[1] -ge [version]'3.24') {
        $cmake = $candidate
        break
    }
}
if (-not $cmake) { throw 'CMake 3.24 or newer is required. Install the Visual Studio CMake component or run scripts\setup.ps1 -PythonOnly for the uv dev dependency.' }

New-Item -ItemType Directory -Path $downloads -Force | Out-Null
$localSdk = Join-Path $build 'vulkan-sdk'
$sdk = $null
if ($VulkanSdkPath) {
    $sdk = Get-ExactSdk $VulkanSdkPath
    if (-not $sdk) { throw "'$VulkanSdkPath' must contain Vulkan SDK $($pins.vulkan_sdk.version) x64, including glslc, Vulkan headers/libraries and SPIRV-Headers." }
} else {
    foreach ($candidate in @($localSdk, $env:VULKAN_SDK, "$env:SystemDrive\VulkanSDK\$($pins.vulkan_sdk.version)")) {
        $sdk = Get-ExactSdk $candidate
        if ($sdk) { break }
    }
}
if (-not $sdk -and $InstallLocalSdk) {
    $installer = Get-PinnedDownload $pins.vulkan_sdk.installer
    $signature = Get-AuthenticodeSignature -LiteralPath $installer
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '\bLunarG\b') {
        throw "The pinned Vulkan installer signature did not validate as LunarG ($($signature.Status)). Do not run it."
    }
    $argsString = '--root "{0}" --accept-licenses --default-answer --confirm-command install copy_only=1' -f $localSdk
    Write-Host "Copying Vulkan SDK $($pins.vulkan_sdk.version) into '$localSdk' without modifying PATH or the registry."
    $process = Start-Process -FilePath $installer -ArgumentList $argsString -Wait -PassThru
    if ($process.ExitCode) { throw "Vulkan SDK copy-only installer failed (exit $($process.ExitCode)). See https://vulkan.lunarg.com/sdk/home." }
    $sdk = Get-ExactSdk $localSdk
}
if (-not $sdk) {
    throw "Vulkan SDK $($pins.vulkan_sdk.version) x64 is missing/incomplete. Provide -VulkanSdkPath or explicitly use -InstallLocalSdk for a project-local copy-only install. Official download: https://vulkan.lunarg.com/sdk/home."
}

$source = Join-Path $build 'whisper-src'
$sourceKeyPath = Join-Path $build 'whisper-src.key'
$sourceKey = "$($pins.whisper.source.sha256) $((Get-FileHash -LiteralPath $extract -Algorithm SHA256).Hash)"
if (-not (Test-Path -LiteralPath (Join-Path $source 'CMakeLists.txt')) -or
    -not (Test-Path -LiteralPath $sourceKeyPath) -or
    (Get-Content -Raw -LiteralPath $sourceKeyPath).Trim() -ne $sourceKey) {
    $archive = Get-PinnedDownload $pins.whisper.source
    $incoming = "$source.$([guid]::NewGuid().ToString('N')).incoming"
    try {
        Invoke-Checked $python @($extract, $archive, $incoming, '--whisper-root', "whisper.cpp-$($pins.whisper.commit)")
        if (Test-Path -LiteralPath $source) { Remove-Item -LiteralPath $source -Recurse -Force }
        Move-Item -LiteralPath $incoming -Destination $source
        Set-Content -LiteralPath $sourceKeyPath -Value $sourceKey -Encoding Ascii
    } finally {
        if (Test-Path -LiteralPath $incoming) { Remove-Item -LiteralPath $incoming -Recurse -Force }
    }
}

$stage = Join-Path $build "runtime-$([guid]::NewGuid().ToString('N'))"
$previousSdk = $env:VULKAN_SDK
$previousPath = $env:PATH
$previousPolicy = $env:CMAKE_POLICY_VERSION_MINIMUM
try {
    $env:VULKAN_SDK = $sdk.Root
    $env:PATH = "$(Join-Path $sdk.Root 'Bin');$previousPath"
    # CMake 4 removed support for the compatibility level declared by pinned upstream files.
    $env:CMAKE_POLICY_VERSION_MINIMUM = '3.15'
    $compiler = @('-G', $generators[$year], '-A', 'x64', "-DCMAKE_GENERATOR_INSTANCE=$vs")
    $probeBuild = Join-Path $build "gpu-probe-$year"
    Invoke-Checked $cmake (@('-S', (Join-Path $root 'native'), '-B', $probeBuild) + $compiler)
    Invoke-Checked $cmake @('--build', $probeBuild, '--config', 'Release', '--target', 'gpu-probe', '--parallel', "$Jobs")
    New-Item -ItemType Directory -Path $stage | Out-Null
    Copy-Item -LiteralPath (Join-Path $probeBuild 'Release\gpu-probe.exe') -Destination $stage

    $llamaLicense = Get-PinnedDownload $pins.llama.license
    foreach ($variant in @('cpu', 'vulkan')) {
        $whisperBuild = Join-Path $build "whisper-$variant-$year"
        $vulkan = if ($variant -eq 'vulkan') { 'ON' } else { 'OFF' }
        $options = @("-DGGML_VULKAN=$vulkan", '-DGGML_NATIVE=OFF', '-DGGML_OPENMP=OFF',
                     '-DWHISPER_BUILD_TESTS=OFF', '-DWHISPER_BUILD_EXAMPLES=ON', '-DWHISPER_BUILD_SERVER=ON',
                     '-DBUILD_SHARED_LIBS=ON', '-DCMAKE_POLICY_DEFAULT_CMP0091=NEW',
                     '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded$<$<CONFIG:Debug>:Debug>')
        if ($variant -eq 'vulkan') { $options += "-DSPIRV-Headers_DIR=$($sdk.Spirv)" }
        Invoke-Checked $cmake (@('-S', $source, '-B', $whisperBuild) + $compiler + $options)
        Invoke-Checked $cmake @('--build', $whisperBuild, '--config', 'Release', '--target', 'whisper-server', '--parallel', "$Jobs")
        $bin = Join-Path $whisperBuild 'bin\Release'
        $dest = Join-Path $stage "whisper\$variant"
        New-Item -ItemType Directory -Path $dest | Out-Null
        Copy-Item -LiteralPath (Join-Path $bin 'whisper-server.exe'), (Join-Path $source 'LICENSE') -Destination $dest
        Get-ChildItem -LiteralPath $bin -File -Filter '*.dll' | Copy-Item -Destination $dest

        $llamaArchive = Get-PinnedDownload $pins.llama.$variant
        $llamaDest = Join-Path $stage "llama\$variant"
        Invoke-Checked $python @($extract, $llamaArchive, $llamaDest)
        Copy-Item -LiteralPath $llamaLicense -Destination (Join-Path $llamaDest 'LICENSE-llama.cpp')
    }

    $runtime = Join-Path $root 'runtime'
    $backup = "$stage.previous"
    if (Test-Path -LiteralPath $runtime) { Move-Item -LiteralPath $runtime -Destination $backup }
    try {
        Move-Item -LiteralPath $stage -Destination $runtime
    } catch {
        if (Test-Path -LiteralPath $backup) { Move-Item -LiteralPath $backup -Destination $runtime }
        throw
    }
    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Recurse -Force }
    Write-Host "Native runtimes written to '$runtime'."
} finally {
    $env:VULKAN_SDK = $previousSdk
    $env:PATH = $previousPath
    $env:CMAKE_POLICY_VERSION_MINIMUM = $previousPolicy
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
