# winlink machine setup. Runs as SYSTEM: first from the answer-file stick during the specialize
# pass, then at every boot from C:\ProgramData\winlink via a scheduled task. Idempotent.
# -JobsOnly: only install a signed setup.ps1.new and run signed job-*.ps1 files (event-triggered task).
param([switch]$JobsOnly)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

$Src = Split-Path -Parent $MyInvocation.MyCommand.Path
$Dst = 'C:\ProgramData\winlink'
$Log = Join-Path $Dst 'setup.log'
New-Item -ItemType Directory -Force -Path $Dst | Out-Null

function Log([string]$m) { Add-Content -Path $Log -Value ('{0} {1}' -f (Get-Date -Format s), $m) }
function Step([string]$name, [scriptblock]$sb) {
    try { & $sb | Out-Null; Log "ok   $name" } catch { Log "FAIL $name : $($_.Exception.Message)" }
}
function RegSet([string]$path, [string]$name, $value, [string]$type = 'DWord') {
    if (-not (Test-Path $path)) { New-Item -Path $path -Force | Out-Null }
    New-ItemProperty -Path $path -Name $name -Value $value -PropertyType $type -Force | Out-Null
}

$FirstRun = ($Src.TrimEnd('\') -ne $Dst)
$KeyFile = Join-Path $Dst 'update.key'

# ---------------------------------------------------------------- signed updates / SYSTEM jobs
# The folder is user-writable (the agent lives here), so anything that runs as SYSTEM must be either
# ACL-protected (setup.ps1/cmd, update.key) or HMAC-SHA256-signed with update.key, which only
# SYSTEM/Administrators can read. The host signs with the same key (config guest_key).
function Test-Signed([string]$file) {
    $sig = "$file.sig"
    if (-not (Test-Path $KeyFile) -or -not (Test-Path $file) -or -not (Test-Path $sig)) { return $false }
    $key = [Text.Encoding]::ASCII.GetBytes((Get-Content $KeyFile -Raw).Trim())
    $h = New-Object Security.Cryptography.HMACSHA256 (, $key)
    $mac = -join ($h.ComputeHash([IO.File]::ReadAllBytes($file)) | ForEach-Object { $_.ToString('x2') })
    return ($mac -eq (Get-Content $sig -Raw).Trim().ToLower())
}
function Protect([string]$path, [switch]$NoUsers) {
    if (-not (Test-Path $path)) { return }
    & icacls.exe $path /setowner '*S-1-5-32-544' /C /Q | Out-Null
    if ($NoUsers) { & icacls.exe $path /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' /C /Q | Out-Null }
    else { & icacls.exe $path /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' '*S-1-5-32-545:RX' /C /Q | Out-Null }
}
if (-not $FirstRun) {
    $New = Join-Path $Dst 'setup.ps1.new'
    if (Test-Path $New) {
        if (Test-Signed $New) {
            Copy-Item -Force $New (Join-Path $Dst 'setup.ps1')
            Remove-Item -Force $New, "$New.sig" -ErrorAction SilentlyContinue
            Log 'installed signed setup.ps1 update; re-running it'
            & "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Dst 'setup.ps1')
            exit 0
        }
        Log 'REJECTED setup.ps1.new: missing/bad signature'
        Remove-Item -Force $New, "$New.sig" -ErrorAction SilentlyContinue
    }
    foreach ($j in @(Get-ChildItem -Path $Dst -Filter 'job-*.ps1' -ErrorAction SilentlyContinue)) {
        $out = [IO.Path]::ChangeExtension($j.FullName, '.out')
        if (Test-Signed $j.FullName) {
            Log "running SYSTEM job $($j.Name)"
            try { & "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File $j.FullName *> "$out.tmp" }
            catch { Add-Content "$out.tmp" "job failed: $_" }
            Move-Item -Force "$out.tmp" $out
        } else {
            Set-Content $out 'rejected: missing/bad signature'
            Log "REJECTED job $($j.Name)"
        }
        Remove-Item -Force $j.FullName, "$($j.FullName).sig" -ErrorAction SilentlyContinue
    }
}
if ($JobsOnly) { exit 0 }
Log "setup.ps1 start (src=$Src, firstRun=$FirstRun)"

# ---------------------------------------------------------------- files
if ($FirstRun) {
    Step 'copy files' {
        foreach ($f in 'winlink-agent.exe', 'apps.ps1', 'token', 'setup.ps1', 'setup.cmd', 'notify', 'update.key') {
            $p = Join-Path $Src $f
            if (Test-Path $p) { Copy-Item -Force $p (Join-Path $Dst $f) } else { Log "missing on stick: $f" }
        }
    }
}
# The agent runs non-elevated in the user's session and writes its log / self-updates in $Dst.
Step 'acl' { & icacls.exe $Dst /grant '*S-1-5-32-545:(OI)(CI)M' /C /Q }
Step 'protect SYSTEM-run files' {
    Protect (Join-Path $Dst 'setup.ps1'); Protect (Join-Path $Dst 'setup.cmd'); Protect $KeyFile -NoUsers
}

# ---------------------------------------------------------------- RDP / RemoteApp
$TS = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
Step 'rdp enable' {
    RegSet $TS 'fDenyTSConnections' 0
    RegSet "$TS\WinStations\RDP-Tcp" 'UserAuthentication' 1      # keep NLA
    RegSet "$TS\WinStations\RDP-Tcp" 'SecurityLayer' 2
    Set-Service -Name TermService -StartupType Automatic
}
Step 'rdp firewall' {
    Enable-NetFirewallRule -Group '@FirewallAPI.dll,-28752' -ErrorAction Stop
    Get-NetFirewallRule -Group '@FirewallAPI.dll,-28752' | Set-NetFirewallRule -Profile Any
}
Step 'remoteapp allow list' {
    RegSet 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Terminal Server\TSAppAllowList' 'fDisabledAllowList' 1
}
$TSP = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services'
Step 'rdp policies' {
    RegSet $TSP 'fAllowUnlistedRemotePrograms' 1
    RegSet $TSP 'fSingleSessionPerUser' 1           # RemoteApp launches share one session
    RegSet $TSP 'MaxDisconnectionTime' 0            # never end disconnected sessions
    RegSet $TSP 'MaxIdleTime' 0
    RegSet $TSP 'fResetBroken' 0
    RegSet $TSP 'RemoteAppLogoffTimeLimit' 86400000 # keep an app-less RemoteApp session for a day
    RegSet $TSP 'fDisableAutoReconnect' 0
    RegSet $TSP 'fEnableTimeZoneRedirection' 0
    RegSet $TSP 'MaxInstanceCount' 999999
}
Step 'uac in-session prompts' {   # secure-desktop UAC prompts do not render through RAIL
    RegSet 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' 'PromptOnSecureDesktop' 0
    RegSet 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' 'EnableFirstLogonAnimation' 0
}

# ---------------------------------------------------------------- agent
Step 'agent firewall' {
    Get-NetFirewallRule -DisplayName 'winlink agent*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName 'winlink agent (program)' -Direction Inbound -Action Allow -Profile Any `
        -Program (Join-Path $Dst 'winlink-agent.exe') -Protocol TCP -LocalPort 47700 | Out-Null
    New-NetFirewallRule -DisplayName 'winlink agent (port)' -Direction Inbound -Action Allow -Profile Any `
        -Protocol TCP -LocalPort 47700 | Out-Null
}
Step 'agent autostart' {
    RegSet 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run' 'WinlinkAgent' ('"' + (Join-Path $Dst 'winlink-agent.exe') + '"') 'String'
}

# ---------------------------------------------------------------- power
Step 'power' {
    foreach ($a in @('standby-timeout-ac', 'standby-timeout-dc', 'monitor-timeout-ac', 'monitor-timeout-dc',
                     'hibernate-timeout-ac', 'hibernate-timeout-dc', 'disk-timeout-ac', 'disk-timeout-dc')) {
        & powercfg.exe /change $a 0
    }
    & powercfg.exe /hibernate off
    RegSet 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Power' 'HiberbootEnabled' 0
    RegSet 'HKLM:\SYSTEM\CurrentControlSet\Control\Power' 'HibernateEnabled' 0
}
Step 'battery and lid policy' {
    # A forwarded host battery must never make the VM sleep, hibernate or shut down, and a forwarded
    # closed lid must do nothing: critical/low battery actions = do nothing, no low-battery warnings,
    # energy saver never auto-enables, lid action = do nothing - on AC and DC, in every power scheme.
    $schemes = @(& powercfg.exe /list | Select-String -Pattern '([0-9a-f]{8}-[0-9a-f-]{27})' | ForEach-Object { $_.Matches[0].Value })
    foreach ($g in $schemes) {
        foreach ($m in '/setacvalueindex', '/setdcvalueindex') {
            & powercfg.exe $m $g SUB_BATTERY BATACTIONCRIT 0
            & powercfg.exe $m $g SUB_BATTERY BATACTIONLOW 0
            & powercfg.exe $m $g SUB_BATTERY BATFLAGSLOW 0
            & powercfg.exe $m $g SUB_BUTTONS LIDACTION 0
            # with a battery Windows treats the VM as a mobile PC (power button default: sleep,
            # which cannot happen without S3) - `winlink vm stop` relies on it shutting down
            & powercfg.exe $m $g SUB_BUTTONS PBUTTONACTION 3
            & powercfg.exe $m $g SUB_BUTTONS SBUTTONACTION 0
            & powercfg.exe $m $g SUB_ENERGYSAVER ESBATTTHRESHOLD 0
            & powercfg.exe $m $g SUB_SLEEP STANDBYIDLE 0
            & powercfg.exe $m $g SUB_SLEEP HIBERNATEIDLE 0
        }
    }
    & powercfg.exe /setactive SCHEME_CURRENT
}
Step 'no lock screen' {
    RegSet 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\Personalization' 'NoLockScreen' 1
    RegSet 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\System' 'DisableLockScreenAppNotifications' 1
}

# ---------------------------------------------------------------- VBS / Hyper-V off (nested virt + stealth)
Step 'vbs off' {
    $DG = 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard'
    RegSet $DG 'EnableVirtualizationBasedSecurity' 0
    RegSet $DG 'RequirePlatformSecurityFeatures' 0
    RegSet "$DG\Scenarios\HypervisorEnforcedCodeIntegrity" 'Enabled' 0
    RegSet "$DG\Scenarios\CredentialGuard" 'Enabled' 0
    RegSet 'HKLM:\SYSTEM\CurrentControlSet\Control\Lsa' 'LsaCfgFlags' 0
    $DGP = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\DeviceGuard'
    RegSet $DGP 'EnableVirtualizationBasedSecurity' 0
    RegSet $DGP 'HypervisorEnforcedCodeIntegrity' 0
    RegSet $DGP 'LsaCfgFlags' 0
    & bcdedit.exe /set '{current}' hypervisorlaunchtype off
}
Step 'no device encryption' {
    RegSet 'HKLM:\SYSTEM\CurrentControlSet\Control\BitLocker' 'PreventDeviceEncryption' 1
}

# ---------------------------------------------------------------- misc
Step 'windows update no auto reboot' {
    RegSet 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' 'NoAutoRebootWithLoggedOnUsers' 1
}
Step 'oobe extras off' {
    RegSet 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\OOBE' 'DisablePrivacyExperience' 1
    RegSet 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\CloudContent' 'DisableWindowsConsumerFeatures' 1
    RegSet 'HKLM:\SYSTEM\CurrentControlSet\Control\Network\NewNetworkWindowOff' '(default)' '' 'String'
}
Step 'password never expires' { & net.exe accounts /maxpwage:unlimited }
if ($FirstRun) {
    Step 'default user profile tweaks' {
        & reg.exe load 'HKU\WLDefault' 'C:\Users\Default\NTUSER.DAT'
        & reg.exe add 'HKU\WLDefault\Software\Microsoft\Windows\CurrentVersion\UserProfileEngagement' /v ScoobeSystemSettingEnabled /t REG_DWORD /d 0 /f
        & reg.exe add 'HKU\WLDefault\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager' /v SubscribedContent-310093Enabled /t REG_DWORD /d 0 /f
        & reg.exe add 'HKU\WLDefault\Software\Microsoft\Windows\CurrentVersion\ContentDeliveryManager' /v SystemPaneSuggestionsEnabled /t REG_DWORD /d 0 /f
        [gc]::Collect()
        & reg.exe unload 'HKU\WLDefault'
    }
}
if (-not $FirstRun) {
    # Not in specialize: Get-NetConnectionProfile hangs there (network list service not ready).
    Step 'network private' {
        $j = Start-Job {
            Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object { $_.NetworkCategory -ne 'DomainAuthenticated' } |
                Set-NetConnectionProfile -NetworkCategory Private
        }
        if (-not (Wait-Job $j -Timeout 60)) { Stop-Job $j; throw 'timed out' }
        Receive-Job $j; Remove-Job $j -Force
    }
}
if (-not $FirstRun) {
    # OOBE leaves a disabled 'defaultuser0' account/profile behind; remove it once OOBE is complete.
    $oobe = (Get-ItemProperty 'HKLM:\SYSTEM\Setup' -ErrorAction SilentlyContinue).OOBEInProgress
    $du = Get-LocalUser -Name 'defaultuser0' -ErrorAction SilentlyContinue
    if ($oobe -eq 0 -and $du -and -not $du.Enabled) {
        Step 'remove defaultuser0' {
            Get-CimInstance Win32_UserProfile | Where-Object { $_.LocalPath -like '*\defaultuser0' -and -not $_.Loaded } |
                Remove-CimInstance
            Remove-LocalUser -Name 'defaultuser0'
        }
    }
    Step 'local accounts never expire' {
        Get-LocalUser | Where-Object { $_.Enabled } | Set-LocalUser -PasswordNeverExpires $true
    }
}
if (-not $FirstRun) {
    Step 'extend C: to the whole disk' {
        $c = Get-Partition -DriveLetter C
        $disk = Get-Disk -Number $c.DiskNumber
        if ($disk.LargestFreeExtent -gt 1GB) {
            $after = @(Get-Partition -DiskNumber $c.DiskNumber | Where-Object { $_.Offset -gt $c.Offset })
            $moved = $false
            if ($after.Count -eq 1 -and $after[0].GptType -eq '{de94bba4-06d1-4d40-a16a-bfd50179d6ac}') {
                # only the WinRE partition is in the way: move WinRE into C:, drop the partition
                & reagentc.exe /disable | Out-Null
                Remove-Partition -DiskNumber $c.DiskNumber -PartitionNumber $after[0].PartitionNumber -Confirm:$false
                $moved = $true
            }
            $max = (Get-PartitionSupportedSize -DriveLetter C).SizeMax
            if ($max - $c.Size -gt 1GB) { Resize-Partition -DriveLetter C -Size $max; Log "C: extended to $max bytes" }
            if ($moved) { & reagentc.exe /enable | Out-Null }
        }
    }
    Step 'job task' {
        if (-not [Diagnostics.EventLog]::SourceExists('winlink')) { New-EventLog -LogName Application -Source winlink }
        $ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
        $cls = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
        $trig = New-CimInstance -CimClass $cls -ClientOnly
        $trig.Enabled = $true
        $trig.Subscription = '<QueryList><Query Id="0" Path="Application"><Select Path="Application">*[System[Provider[@Name=''winlink''] and EventID=4711]]</Select></Query></QueryList>'
        $act = New-ScheduledTaskAction -Execute $ps -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$Dst\setup.ps1`" -JobsOnly"
        $pr = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -RunLevel Highest
        $set = New-ScheduledTaskSettingsSet -MultipleInstances Queue -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName 'jobs' -TaskPath '\winlink\' -Trigger $trig -Action $act -Principal $pr -Settings $set -Force | Out-Null
    }
}
Step 'boot task' {
    # XML so the task also starts on battery power (schtasks' default is "AC only", and the VM
    # may see a forwarded host battery that is discharging).
    $ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><BootTrigger><Enabled>true</Enabled><Delay>PT30S</Delay></BootTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT4H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>$ps</Command>
    <Arguments>-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$Dst\setup.ps1"</Arguments></Exec></Actions>
</Task>
"@
    $tmp = Join-Path $env:TEMP 'winlink-task.xml'
    [IO.File]::WriteAllText($tmp, $xml, [Text.Encoding]::Unicode)
    & schtasks.exe /Create /F /TN 'winlink\setup' /XML $tmp
    Remove-Item -Force $tmp
}

# ---------------------------------------------------------------- install-time "ready" signal
# During `winlink setup` the stick carries 'notify' (= <host-ip>:<port>, the slirp gateway reaches the
# host's loopback). Wait until OOBE has really finished - Windows completes post-OOBE work in a hidden
# 'defaultuser0' console session, which blocks RDP logons of the real user - then tell the host.
$Notify = Join-Path $Dst 'notify'
if (-not $FirstRun -and (Test-Path $Notify)) {
    $target = (Get-Content $Notify -Raw).Trim()
    $nh, $np = $target.Split(':')
    Log "waiting for OOBE to complete before notifying $target"
    $deadline = (Get-Date).AddHours(3); $good = 0
    while ((Get-Date) -lt $deadline) {
        $oobe = (Get-ItemProperty 'HKLM:\SYSTEM\Setup' -ErrorAction SilentlyContinue).OOBEInProgress
        $du = @(Get-Process -IncludeUserName -ErrorAction SilentlyContinue | Where-Object { $_.UserName -like '*\defaultuser0' }).Count
        if ($oobe -eq 0 -and $du -eq 0) { $good++ } else { $good = 0 }
        if ($good -ge 3) {
            try {
                $c = New-Object Net.Sockets.TcpClient
                $c.Connect($nh, [int]$np)
                $b = [Text.Encoding]::ASCII.GetBytes("winlink-ready`n")
                $c.GetStream().Write($b, 0, $b.Length); $c.Close()
                Remove-Item $Notify -Force
                Log 'notified host: ready'
                break
            } catch { Log "notify failed: $($_.Exception.Message)" }
        }
        Start-Sleep -Seconds 15
    }
}

Set-Content -Path (Join-Path $Dst 'setup.done') -Value (Get-Date -Format s)
Log 'setup.ps1 done'
exit 0
