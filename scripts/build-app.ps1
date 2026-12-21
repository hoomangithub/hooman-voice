[CmdletBinding()]
param([string]$MsvcRedistPath)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The project Python environment is missing. Run scripts\setup.ps1 first.'
}

function Resolve-RedistDirectory {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Container)) { return }
    foreach ($file in @('msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')) {
        $dll = Get-Item -LiteralPath (Join-Path $Path $file) -ErrorAction SilentlyContinue
        if (-not $dll -or [version]$dll.VersionInfo.FileVersion -lt [version]'14.50') { return }
        # IMAGE_FILE_MACHINE_AMD64 in the PE COFF header, not an x86 or ARM64 CRT.
        $stream = [IO.File]::OpenRead($dll.FullName)
        $reader = [IO.BinaryReader]::new($stream)
        try {
            if ($reader.ReadUInt16() -ne 0x5a4d) { return }
            $stream.Position = 0x3c
            $stream.Position = $reader.ReadUInt32()
            if ($reader.ReadUInt32() -ne 0x00004550 -or $reader.ReadUInt16() -ne 0x8664) { return }
        } finally {
            $reader.Dispose()
        }
    }
    return (Resolve-Path -LiteralPath $Path).Path
}

# The pinned llama release uses the VS 2026 C++ toolset. Ship only the needed app-local CRT DLLs.
$redist = Resolve-RedistDirectory $MsvcRedistPath
if (-not $MsvcRedistPath -and -not $redist) {
    $vswhere = Join-Path ([Environment]::GetFolderPath('ProgramFilesX86')) 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $candidates = & $vswhere -all -products '*' -find 'VC\Redist\MSVC\**\x64\Microsoft.VC*.CRT\msvcp140.dll'
        foreach ($candidate in $candidates) {
            $redist = Resolve-RedistDirectory (Split-Path -Parent $candidate)
            if ($redist) { break }
        }
    }
}
if (-not $redist) {
    throw 'Provide -MsvcRedistPath pointing to the official distributable x64 MSVC v14.50 or newer CRT DLL directory (Microsoft.VC*.CRT). Do not copy arbitrary copies from System32. See https://learn.microsoft.com/cpp/windows/redistributing-visual-cpp-files.'
}

$stage = Join-Path $root ".build\app-$([guid]::NewGuid().ToString('N'))"
$previousRedist = $env:HOOMANVOICE_MSVC_REDIST
try {
    $env:HOOMANVOICE_MSVC_REDIST = $redist
    & $python -m PyInstaller --noconfirm --distpath $stage --workpath (Join-Path $root '.build\pyinstaller') (Join-Path $root 'HoomanVoice.spec')
    if ($LASTEXITCODE) { throw "PyInstaller failed (exit $LASTEXITCODE)." }
    $output = Join-Path $root 'dist\HoomanVoice'
    $built = Join-Path $stage 'HoomanVoice'
    $backup = Join-Path $stage 'previous'
    New-Item -ItemType Directory -Path $output, $backup -Force | Out-Null
    $published = @()
    try {
        foreach ($item in @('HoomanVoice.exe', '_internal', 'runtime')) {
            $target = Join-Path $output $item
            if (Test-Path -LiteralPath $target) { Move-Item -LiteralPath $target -Destination $backup }
            Move-Item -LiteralPath (Join-Path $built $item) -Destination $output
            $published += $item
        }
    } catch {
        foreach ($item in $published) { Remove-Item -LiteralPath (Join-Path $output $item) -Recurse -Force }
        Get-ChildItem -LiteralPath $backup | Move-Item -Destination $output
        throw
    }
    # stt-model and other user files beside the executable are never touched by a rebuild.
    Write-Host "Application written to '$output\HoomanVoice.exe'."
} finally {
    $env:HOOMANVOICE_MSVC_REDIST = $previousRedist
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
