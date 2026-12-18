param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("start", "stop", "suspend", "status", "snapshot", "ssh", "deploy", "start-app", "stop-app", "pull-logs", "test-push", "set-ram")]
    [string]$Action,
    [string]$Arg = "",
    [string]$VmUser = "",
    [string]$VmAppDir = "",
    [string]$VmIp = "",
    [string]$ConfigPath = (Join-Path $PSScriptRoot "vm_config.json"),
    [switch]$NoGui,
    [switch]$AutoStart
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $ConfigPath)) {
    throw "Missing config file: $ConfigPath"
}
$cfg = Get-Content -Path $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($VmUser) { $cfg.vm_user = $VmUser }
if ($VmAppDir) { $cfg.vm_app_dir = $VmAppDir }
if ($VmIp) { $cfg.vm_ip = $VmIp }

function Save-VmConfig {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($ConfigPath, ($cfg | ConvertTo-Json -Depth 4) + "`r`n", $utf8NoBom)
}

function Invoke-VmHttp {
    param([string]$Path, [string]$Method = "GET", [string]$Body = "", [int]$TimeoutMs = 5000)
    $url = "http://$($cfg.vm_ip):$($cfg.web_port)$Path"
    $req = [System.Net.HttpWebRequest]::Create($url)
    $req.Method = $Method
    $req.Timeout = $TimeoutMs
    $req.Proxy = $null
    if ($Body) {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Body)
        $req.ContentType = "application/json; charset=utf-8"
        $req.ContentLength = $bytes.Length
        $stream = $req.GetRequestStream()
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Close()
    }
    $resp = $req.GetResponse()
    try {
        $reader = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        return $reader.ReadToEnd()
    } finally {
        $resp.Close()
    }
}

function Get-SshBaseArgs {
    if (-not $cfg.vm_user) { throw "vm_user is empty in $ConfigPath. Pass -VmUser <name> once." }
    if (-not (Test-Path $cfg.key_path)) { throw "SSH key not found: $($cfg.key_path)" }
    return @(
        "-i", $cfg.key_path,
        "-p", "$($cfg.ssh_port)",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=8"
    )
}

function Invoke-VmSsh {
    param([string]$RemoteCmd)
    $argsList = (Get-SshBaseArgs) + @("$($cfg.vm_user)@$($cfg.vm_ip)", $RemoteCmd)
    & ssh.exe @argsList
    if ($LASTEXITCODE -ne 0) {
        throw "SSH command failed (exit=$LASTEXITCODE): $RemoteCmd"
    }
}

function Start-AppInteractive {
    param([string]$Dir, [bool]$RunAuto = $false)
    $exe = Join-Path $Dir "RiftAssist.exe"
    $extra = if ($RunAuto) { " --autostart" } else { "" }
    $psCmd = @(
        "`$bat = Join-Path `$env:TEMP 'run_rift_launch.bat';",
        "`$body = `"@echo off``r``ncd /d ```"$Dir```"``r``nstart ```"```" ```"$exe```"$extra``r``n`";",
        "[IO.File]::WriteAllText(`$bat, `$body, [Text.Encoding]::Default);",
        "schtasks.exe /Create /F /TN RiftAssistLaunch /SC ONCE /ST 23:59 /RU `"`$env:USERNAME`" /IT /RL HIGHEST /TR `$bat | Out-Null;",
        "schtasks.exe /Run /TN RiftAssistLaunch | Out-Null;",
        "Start-Sleep -Seconds 1;",
        "schtasks.exe /Delete /F /TN RiftAssistLaunch 2>`$null | Out-Null;",
        "Write-Output 'LAUNCHED_IN_SESSION1'"
    ) -join " "
    $enc = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($psCmd))
    Invoke-VmSsh "powershell.exe -NoProfile -EncodedCommand $enc"
}

function Ensure-VmAppDir {
    if ($cfg.vm_app_dir) { return $cfg.vm_app_dir }
    $probe = "powershell.exe -NoProfile -Command `"`$p = Get-Process RiftAssist -EA SilentlyContinue | Select -First 1; if (`$p) { Split-Path `$p.Path } else { `$f = Get-ChildItem `$env:USERPROFILE -Filter RiftAssist.exe -Recurse -EA SilentlyContinue | Select -First 1; if (`$f) { `$f.DirectoryName } }`""
    $argsList = (Get-SshBaseArgs) + @("$($cfg.vm_user)@$($cfg.vm_ip)", $probe)
    $found = (& ssh.exe @argsList | Select-Object -Last 1)
    if ($found) {
        $cfg.vm_app_dir = $found.Trim()
        Save-VmConfig
        return $cfg.vm_app_dir
    }
    throw "vm_app_dir is empty and RiftAssist.exe was not found automatically. Pass -VmAppDir <path>."
}

switch ($Action) {
    "start" {
        $mode = if ($NoGui) { "nogui" } else { "gui" }
        & $cfg.vmrun_path -T ws start $cfg.vmx_path $mode
    }
    "stop" {
        & $cfg.vmrun_path -T ws stop $cfg.vmx_path soft
    }
    "suspend" {
        & $cfg.vmrun_path -T ws suspend $cfg.vmx_path soft
    }
    "status" {
        & $cfg.vmrun_path -T ws list
        try {
            $json = Invoke-VmHttp -Path "/api/status" -TimeoutMs 3000
            Write-Output "WEB_STATUS=$json"
        } catch {
            Write-Output "WEB_STATUS=OFFLINE ($($_.Exception.Message))"
        }
    }
    "snapshot" {
        if (-not $Arg) {
            & $cfg.vmrun_path -T ws listSnapshots $cfg.vmx_path
        } else {
            & $cfg.vmrun_path -T ws snapshot $cfg.vmx_path $Arg
        }
    }
    "set-ram" {
        $mb = [int]$Arg
        if ($mb -lt 4096 -or $mb -gt 12288) { throw "RAM MB must be between 4096 and 12288." }
        $running = (& $cfg.vmrun_path -T ws list) -join "`n"
        if ($running -match "Windows_10_1909\.vmx") { throw "Power off VM before changing memsize." }
        $vmx = $cfg.vmx_path
        Copy-Item -Path $vmx -Destination "$vmx.bak_$(Get-Date -Format 'yyyyMMdd_HHmmss')" -Force
        $raw = Get-Content -Path $vmx -Raw
        $updated = [regex]::Replace($raw, '(?m)^memsize\s*=\s*"\d+"', "memsize = `"$mb`"")
        Set-Content -Path $vmx -Value $updated -NoNewline
        Write-Output "UPDATED memsize=$mb in $vmx"
    }
    "ssh" {
        if (-not $Arg) { throw "Pass command via -Arg '...'" }
        if ($VmUser -or $VmIp -or $VmAppDir) { Save-VmConfig }
        Invoke-VmSsh $Arg
    }
    "stop-app" {
        try { Invoke-VmHttp -Path "/api/control" -Method "POST" -Body '{"action":"stop"}' -TimeoutMs 3000 | Out-Null } catch {}
        Start-Sleep -Seconds 2
        Invoke-VmSsh "taskkill.exe /F /IM RiftAssist.exe 2>nul & exit /b 0"
        Write-Output "APP_STOPPED"
    }
    "start-app" {
        $dir = Ensure-VmAppDir
        Start-AppInteractive -Dir $dir -RunAuto ([bool]$AutoStart)
    }
    "deploy" {
        if ($VmUser -or $VmIp -or $VmAppDir) { Save-VmConfig }
        $localExe = $cfg.local_exe
        if (-not (Test-Path $localExe)) { throw "Local EXE not found: $localExe" }
        $localHash = (Get-FileHash -Path $localExe -Algorithm SHA256).Hash.ToUpper()
        $dir = Ensure-VmAppDir
        $remoteNew = ($dir.TrimEnd("\") + "\RiftAssist.exe.new").Replace("\", "/")
        Write-Output "[1/4] Uploading $localExe (SHA256=$($localHash.Substring(0,16))) -> $dir"
        $scpArgs = @(
            "-O",
            "-i", $cfg.key_path,
            "-P", "$($cfg.ssh_port)",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            $localExe,
            "$($cfg.vm_user)@$($cfg.vm_ip):`"$remoteNew`""
        )
        & scp.exe @scpArgs
        if ($LASTEXITCODE -ne 0) { throw "SCP upload failed (exit=$LASTEXITCODE)" }

        Write-Output "[2/4] Verifying SHA256 and stopping old RiftAssist..."
        try { Invoke-VmHttp -Path "/api/control" -Method "POST" -Body '{"action":"stop"}' -TimeoutMs 3000 | Out-Null } catch {}
        $swapPs = @(
            "`$dir = '$dir';",
            "`$newF = Join-Path `$dir 'RiftAssist.exe.new';",
            "`$curF = Join-Path `$dir 'RiftAssist.exe';",
            "`$bakF = Join-Path `$dir 'RiftAssist.exe.bak';",
            "`$h = (Get-FileHash `$newF -Algorithm SHA256).Hash.ToUpper();",
            "if (`$h -ne '$localHash') { throw `"SHA256 mismatch: `$h`" };",
            "Start-Sleep -Seconds 1;",
            "Stop-Process -Name RiftAssist -Force -ErrorAction SilentlyContinue;",
            "for (`$i=0; `$i -lt 10; `$i++) { if (-not (Get-Process RiftAssist -EA SilentlyContinue)) { break }; Start-Sleep -Milliseconds 500 };",
            "if (Test-Path `$curF) { Copy-Item `$curF `$bakF -Force };",
            "Move-Item `$newF `$curF -Force;",
            "Write-Output `"SWAPPED_OK SHA256=`$(`$h.Substring(0,16))`""
        ) -join " "
        $enc = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($swapPs))
        Invoke-VmSsh "powershell.exe -NoProfile -EncodedCommand $enc"

        Write-Output "[3/4] Starting RiftAssist inside interactive desktop Session 1..."
        Start-AppInteractive -Dir $dir -RunAuto ([bool]$AutoStart)

        Write-Output "[4/4] Waiting for Web Console (:$($cfg.web_port))..."
        for ($i = 0; $i -lt 12; $i++) {
            Start-Sleep -Seconds 1
            try {
                $st = Invoke-VmHttp -Path "/api/status" -TimeoutMs 2000
                Write-Output "DEPLOY_OK STATUS=$st"
                return
            } catch {}
        }
        Write-Output "DEPLOY_DONE (GUI launched; Web Console listens once Start is clicked or running)."
    }
    "pull-logs" {
        $dir = Ensure-VmAppDir
        $outDir = if ($Arg) { $Arg } else { Join-Path $PSScriptRoot ("pulled_" + (Get-Date -Format "yyyyMMdd_HHmmss")) }
        New-Item -ItemType Directory -Path $outDir -Force | Out-Null
        $packPs = @(
            "`$dir = '$dir';",
            "`$stage = Join-Path `$env:TEMP 'rift_logs_stage';",
            "`$zip = Join-Path `$env:TEMP 'rift_logs.zip';",
            "if (Test-Path `$stage) { Remove-Item `$stage -Recurse -Force };",
            "if (Test-Path `$zip) { Remove-Item `$zip -Force };",
            "New-Item -ItemType Directory -Path `$stage -Force | Out-Null;",
            "foreach (`$rel in @('logs\telemetry.jsonl','logs\match_stats.json','logs\monitor\LATEST_REPORT.md')) { `$p = Join-Path `$dir `$rel; if (Test-Path `$p) { Copy-Item `$p `$stage -Force } };",
            "Get-ChildItem (Join-Path `$dir 'logs\monitor') -Filter 'report.md' -Recurse -EA SilentlyContinue | Sort-Object FullName | Select-Object -Last 20 | ForEach-Object { `$m = Split-Path -Leaf `$_.DirectoryName; Copy-Item `$_.FullName (Join-Path `$stage `"`${m}_report.md`") -Force };",
            "if (-not (Get-ChildItem `$stage)) { throw 'No logs found' };",
            "Compress-Archive -Path (Join-Path `$stage '*') -DestinationPath `$zip -Force;",
            "Remove-Item `$stage -Recurse -Force;",
            "Write-Output `$zip"
        ) -join " "
        $enc = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($packPs))
        $remoteZip = (Invoke-VmSsh "powershell.exe -NoProfile -EncodedCommand $enc" | Select-Object -Last 1).Trim().Replace("\", "/")
        $localZip = Join-Path $outDir "rift_logs.zip"
        $scpArgs = @("-O", "-i", $cfg.key_path, "-P", "$($cfg.ssh_port)", "-o", "BatchMode=yes", "$($cfg.vm_user)@$($cfg.vm_ip):`"$remoteZip`"", $localZip)
        & scp.exe @scpArgs
        if ($LASTEXITCODE -ne 0) { throw "SCP pull failed" }
        Write-Output "PULLED=$localZip"
    }
    "test-push" {
        $res = Invoke-VmHttp -Path "/api/control" -Method "POST" -Body '{"action":"test_push"}' -TimeoutMs 15000
        Write-Output "TEST_PUSH=$res"
    }
}
