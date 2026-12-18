param(
    [string]$HostIp = "192.168.1.6",
    [int]$HttpPort = 9000,
    [string]$PubKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFrVi6zbTEMHVInR23cdqfVnpVdaiq0trxP1WqxJClCf host-to-rift-vm",
    [switch]$DownloadExe,
    [string]$AppDir = ""
)

$ErrorActionPreference = "Stop"

function Test-IsAdmin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-IsAdmin)) {
    Write-Host "[ERROR] Please run this script as Administrator." -ForegroundColor Red
    exit 1
}

function Write-KeyFile {
    param([string]$Path, [string]$KeyLine, [bool]$AdminShared)
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $lines = @()
    if (Test-Path $Path) {
        $lines = @(Get-Content -Path $Path -ErrorAction SilentlyContinue | Where-Object { $_.Trim() -ne "" })
    }
    if ($lines -notcontains $KeyLine.Trim()) {
        $lines += $KeyLine.Trim()
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, (($lines -join "`r`n") + "`r`n"), $utf8NoBom)

    if ($AdminShared) {
        & icacls.exe $Path /inheritance:r /grant "*S-1-5-18:F" /grant "*S-1-5-32-544:F" | Out-Null
    } else {
        $sid = ([Security.Principal.WindowsIdentity]::GetCurrent()).User.Value
        & icacls.exe $Path /inheritance:r /grant "*S-1-5-18:F" /grant "*S-1-5-32-544:F" /grant "*${sid}:F" | Out-Null
    }
}

Write-Host "[1/5] Checking OpenSSH Server (sshd)..."
$svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
if (-not $svc) {
    $installed = $false
    $localZip = Join-Path $PSScriptRoot "OpenSSH-Win64.zip"
    if (-not (Test-Path $localZip)) {
        $tmpZip = Join-Path $env:TEMP "OpenSSH-Win64.zip"
        $zipUrl = "http://${HostIp}:${HttpPort}/OpenSSH-Win64.zip"
        Write-Host "      Trying host offline package: $zipUrl"
        try {
            Invoke-WebRequest -Uri $zipUrl -OutFile $tmpZip -UseBasicParsing -TimeoutSec 25
            if ((Test-Path $tmpZip) -and ((Get-Item $tmpZip).Length -gt 1000000)) {
                $localZip = $tmpZip
            }
        } catch {
            Write-Host "      Host zip unavailable: $($_.Exception.Message)" -ForegroundColor Yellow
        }
    }

    if (Test-Path $localZip) {
        $destRoot = "C:\Program Files\OpenSSH-Win64"
        Write-Host "      Installing Win32-OpenSSH from $localZip -> $destRoot"
        if (Test-Path $destRoot) {
            Remove-Item -Path $destRoot -Recurse -Force
        }
        $stage = Join-Path $env:TEMP "openssh_stage"
        if (Test-Path $stage) { Remove-Item -Path $stage -Recurse -Force }
        Expand-Archive -Path $localZip -DestinationPath $stage -Force
        $inner = Get-ChildItem -Path $stage -Directory | Select-Object -First 1
        if ($inner -and (Test-Path (Join-Path $inner.FullName "sshd.exe"))) {
            Move-Item -Path $inner.FullName -Destination $destRoot
        } else {
            Move-Item -Path $stage -Destination $destRoot
        }
        if (Test-Path $stage) { Remove-Item -Path $stage -Recurse -Force }
        # Reset RX ACLs lost when Move-Item moves extracted files across same C: volume from %TEMP%
        & icacls.exe $destRoot /reset /T /C | Out-Null
        $machPath = [Environment]::GetEnvironmentVariable("Path", "Machine")
        if ($machPath -notlike "*$destRoot*") {
            [Environment]::SetEnvironmentVariable("Path", "$machPath;$destRoot", "Machine")
            $env:Path = "$env:Path;$destRoot"
        }
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $destRoot "install-sshd.ps1")
        & icacls.exe $destRoot /grant "*S-1-5-11:(OI)(CI)RX" /grant "*S-1-5-32-545:(OI)(CI)RX" /grant "NT SERVICE\sshd:(OI)(CI)RX" | Out-Null
        & icacls.exe "$destRoot\*" /grant "*S-1-5-11:RX" /grant "*S-1-5-32-545:RX" /grant "NT SERVICE\sshd:RX" /C | Out-Null
        $installed = $null -ne (Get-Service -Name sshd -ErrorAction SilentlyContinue)
    }

    if (-not $installed) {
        Write-Host "      Falling back to Windows Capability OpenSSH.Server..."
        Add-WindowsCapability -Online -Name "OpenSSH.Server~~~~0.0.1.0" | Out-Null
    }
}

Write-Host "[2/5] Initializing sshd service and sshd_config..."
Set-Service -Name sshd -StartupType Automatic
Start-Service -Name sshd
Start-Sleep -Seconds 1

$sshdCfg = "C:\ProgramData\ssh\sshd_config"
if (Test-Path $sshdCfg) {
    $cfgText = Get-Content -Path $sshdCfg -Raw
    if ($cfgText -match "(?m)^#?\s*PubkeyAuthentication\s+") {
        $cfgText = [regex]::Replace($cfgText, "(?m)^#?\s*PubkeyAuthentication\s+.*$", "PubkeyAuthentication yes")
    } else {
        $cfgText += "`r`nPubkeyAuthentication yes`r`n"
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($sshdCfg, $cfgText, $utf8NoBom)
}

Write-Host "[3/5] Installing host ED25519 public key with strict SID ACLs..."
Write-KeyFile -Path "C:\ProgramData\ssh\administrators_authorized_keys" -KeyLine $PubKey -AdminShared $true
Write-KeyFile -Path (Join-Path $env:USERPROFILE ".ssh\authorized_keys") -KeyLine $PubKey -AdminShared $false

Restart-Service -Name sshd

Write-Host "[4/5] Restricting inbound TCP/22 strictly to host IP $HostIp..."
foreach ($old in @("OpenSSH-Server-In-TCP", "sshd", "Allow-SSH-From-Host")) {
    Get-NetFirewallRule -Name $old -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
    Get-NetFirewallRule -DisplayName $old -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
}
New-NetFirewallRule `
    -Name "Allow-SSH-From-Host" `
    -DisplayName "Allow-SSH-From-Host" `
    -Enabled True `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort 22 `
    -RemoteAddress $HostIp `
    -Action Allow `
    -Profile Any | Out-Null

Write-Host "[5/5] Verifying status..."
$foundExe = ""
$proc = Get-Process -Name "RiftAssist" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($proc) {
    try { $foundExe = Split-Path -Parent $proc.Path } catch {}
}
if (-not $foundExe) {
    foreach ($d in @($AppDir, "$env:USERPROFILE\Desktop", "$env:USERPROFILE\Downloads", "C:\RiftAssist", "D:\RiftAssist")) {
        if ($d -and (Test-Path (Join-Path $d "RiftAssist.exe"))) {
            $foundExe = $d
            break
        }
    }
}
if (-not $foundExe) {
    $hit = Get-ChildItem -Path $env:USERPROFILE -Filter "RiftAssist.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($hit) { $foundExe = $hit.DirectoryName }
}

if ($DownloadExe -and $foundExe) {
    Write-Host "      Updating RiftAssist.exe inside $foundExe..."
    if ($proc) { Stop-Process -Name "RiftAssist" -Force -ErrorAction SilentlyContinue; Start-Sleep -Seconds 1 }
    $targetExe = Join-Path $foundExe "RiftAssist.exe"
    if (Test-Path $targetExe) { Copy-Item $targetExe "$targetExe.bak" -Force }
    Invoke-WebRequest -Uri "http://${HostIp}:${HttpPort}/RiftAssist.exe" -OutFile $targetExe -UseBasicParsing -TimeoutSec 60
    Write-Host "      Updated: $targetExe" -ForegroundColor Green
}

$ips = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" }).IPAddress -join ", "
$st = (Get-Service -Name sshd).Status
Write-Host ""
Write-Host "=== SETUP COMPLETE (Reply these 3 lines to host) ===" -ForegroundColor Green
Write-Host "VM_USER=$env:USERNAME"
Write-Host "VM_IPS=$ips"
Write-Host "VM_APP_DIR=$foundExe"
Write-Host "SSHD_STATUS=$st"
