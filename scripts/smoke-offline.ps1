# Run changes to test-specific rules in an elevated shell. Run smoke_windows.py itself as the user.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Enable', 'Disable')][string]$Action,
    [Parameter(Mandatory)][string]$Executable
)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Nur Firewallregeln benötigen Administratorrechte. Den GUI-Smoke normal starten.'
}
$exe = (Resolve-Path -LiteralPath $Executable).Path
$dir = Split-Path -Parent $exe
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $bytes = [Text.Encoding]::UTF8.GetBytes($exe.ToLowerInvariant())
    $group = 'HoomanVoice-Offline-Smoke-' + [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').Substring(0, 16)
} finally {
    $sha.Dispose()
}
if ($Action -eq 'Disable') {
    Get-NetFirewallRule -Group $group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    return
}
if ((Split-Path -Leaf $exe) -ne 'HoomanVoice.exe' -or $dir -notlike '* *') {
    throw 'Die gepackte HoomanVoice.exe in einem separaten Testpfad mit Leerzeichen verwenden.'
}
$runtime = Join-Path $dir 'runtime'
if (-not (Test-Path -LiteralPath $runtime)) { $runtime = Join-Path $dir '_internal\runtime' }
$native = @(Get-ChildItem -LiteralPath $runtime -Filter '*.exe' -Recurse)
if (-not ($native.Name -contains 'whisper-server.exe') -or -not ($native.Name -contains 'llama-server.exe')) {
    throw 'Es fehlen gepackte Inferenz-Runtimes.'
}
$profiles = Get-NetFirewallProfile -PolicyStore ActiveStore
if (($profiles | Where-Object { $_.Enabled -ne 'True' -or $_.AllowLocalFirewallRules -eq 'False' })) {
    throw 'Mindestens ein Firewallprofil ist deaktiviert oder ignoriert lokale Regeln. Offline-Isolation nicht belegt.'
}
$external = @('0.0.0.0-126.255.255.255', '128.0.0.0-255.255.255.255', '::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff')
try {
    foreach ($binary in @($exe) + @($native.FullName)) {
        New-NetFirewallRule -DisplayName "$group $binary" -Group $group -Direction Outbound -Action Block `
            -Program $binary -RemoteAddress $external -Profile Any | Out-Null
    }
    $active = @(Get-NetFirewallRule -PolicyStore ActiveStore -Group $group)
    if ($active.Count -ne ($native.Count + 1)) { throw 'Die Offline-Regeln sind nicht im aktiven Firewall-Store.' }
} catch {
    Get-NetFirewallRule -Group $group -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    throw
}
Write-Host "Loopback bleibt erlaubt. GUI-Smoke ohne Elevation starten: uv run --frozen python scripts/smoke_windows.py --exe `"$exe`""
Write-Host "Danach als Administrator entfernen: .\scripts\smoke-offline.ps1 -Action Disable -Executable `"$exe`""
