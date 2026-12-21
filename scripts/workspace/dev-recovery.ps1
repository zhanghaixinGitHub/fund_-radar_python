<# 当前用户登录后恢复工作区。Install 仅登记，Disable 仅撤销登记并通知监控退出。 #>
param([ValidateSet('Install','Disable','Status','Watch','Once','Reload')][string]$Action = 'Status')

$ErrorActionPreference = 'Stop'
$recoveryName = 'FundRadar-Workspace01-Recovery'
$recoverySid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$recoveryLock = "Local\$recoveryName-$recoverySid"
$recoveryShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$watchArgs = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -WindowStyle Hidden -File "' + $PSCommandPath + '" -Action Watch'
$runCommand = '"' + $recoveryShell + '" ' + $watchArgs
$runKey = 'Software\Microsoft\Windows\CurrentVersion\Run'
$approvedKey = 'Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run'
$recoveryRoot = Join-Path $PSScriptRoot '03-python'
$recoveryPython = Join-Path $recoveryRoot '.venv\Scripts\python.exe'
$recoveryRuntime = Join-Path $recoveryRoot '.local-runs\workspace-runtime'
$recoveryLog = Join-Path $recoveryRuntime 'recovery-watch.log'
$manualStop = Join-Path $recoveryRuntime 'recovery-manual-stop.txt'
$devEntry = Join-Path $PSScriptRoot 'dev.ps1'
. (Join-Path $PSScriptRoot 'dev-close-recovery.ps1')

function Get-RecoveryScheduler {
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    return $scheduler
}

function Get-RecoveryTask($scheduler) {
    try { return $scheduler.GetFolder('\').GetTask($recoveryName) }
    catch {
        if ($_.Exception.GetBaseException().HResult -eq -2147024894) { return $null } # 文件不存在
        throw
    }
}

function Test-RecoveryIdentity([string]$User) {
    if ($User -eq $recoverySid) { return $true }
    try { return ([Security.Principal.NTAccount]::new($User).Translate([Security.Principal.SecurityIdentifier]).Value -eq $recoverySid) }
    catch { return $false }
}

function Test-RecoveryTask($definition) {
    if ($definition.Actions.Count -ne 1 -or $definition.Triggers.Count -ne 1) { return $false }
    $command = $definition.Actions.Item(1)
    $trigger = $definition.Triggers.Item(1)
    return ($command.Type -eq 0 -and $command.Path -eq $recoveryShell -and
        $command.Arguments -ceq $watchArgs -and $command.WorkingDirectory -eq $PSScriptRoot -and
        $trigger.Type -eq 9 -and (Test-RecoveryIdentity $trigger.UserId) -and
        $definition.Principal.LogonType -eq 3 -and $definition.Principal.RunLevel -eq 0 -and
        (Test-RecoveryIdentity $definition.Principal.UserId))
}

function New-RecoveryTaskDefinition($scheduler) {
    $definition = $scheduler.NewTask(0)
    $definition.RegistrationInfo.Description = '基金雷达工作区登录恢复与模拟账户漏执行检查'
    $definition.Principal.UserId = $recoverySid
    $definition.Principal.LogonType = 3 # 当前用户交互会话，无需保存密码
    $definition.Principal.RunLevel = 0
    $trigger = $definition.Triggers.Create(9)
    $trigger.UserId = $recoverySid
    $trigger.Delay = 'PT30S'
    $command = $definition.Actions.Create(0)
    $command.Path = $recoveryShell
    $command.Arguments = $watchArgs
    $command.WorkingDirectory = $PSScriptRoot
    $definition.Settings.StartWhenAvailable = $true
    $definition.Settings.DisallowStartIfOnBatteries = $false
    $definition.Settings.StopIfGoingOnBatteries = $false
    $definition.Settings.MultipleInstances = 2 # IgnoreNew
    $definition.Settings.ExecutionTimeLimit = 'PT0S'
    return $definition
}

function Register-RecoveryTask($scheduler) {
    $definition = New-RecoveryTaskDefinition $scheduler
    # TASK_CREATE 拒绝覆盖检查与登记之间出现的同名任务。
    $null = $scheduler.GetFolder('\').RegisterTaskDefinition($recoveryName, $definition, 2, $recoverySid, $null, 3)
}

function Get-RecoveryRun {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($runKey)
    if (!$key) { return $null }
    try {
        $value = $key.GetValue($recoveryName, $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        if ($null -ne $value -and $key.GetValueKind($recoveryName) -ne [Microsoft.Win32.RegistryValueKind]::String) {
            throw '同名登录项类型不符，未修改。'
        }
        return $value
    } finally { $key.Dispose() }
}

function Test-RecoveryRunAllowed {
    $flag = [Microsoft.Win32.Registry]::GetValue("HKEY_CURRENT_USER\$approvedKey", $recoveryName, $null)
    return ($null -eq $flag -or $flag[0] -in @(0,2,6))
}

function Register-RecoveryRun {
    if ($runCommand.Length -gt 260) { throw '登录命令过长，未写入注册表。' }
    if (!(Test-RecoveryRunAllowed)) { throw 'Windows 已禁用此登录项，请先检查启动应用设置。' }
    if ($null -ne (Get-RecoveryRun)) { throw '同名登录项已存在，未覆盖。' }
    [Microsoft.Win32.Registry]::SetValue("HKEY_CURRENT_USER\$runKey", $recoveryName, $runCommand, [Microsoft.Win32.RegistryValueKind]::String)
}

function Remove-RecoveryRun {
    if ((Get-RecoveryRun) -cne $runCommand) { throw '登录项已变化，未移除。' }
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($runKey, $true)
    try { $key.DeleteValue($recoveryName) } finally { $key.Dispose() }
}

function Get-RecoveryRegistration($scheduler) {
    $task = Get-RecoveryTask $scheduler
    $run = Get-RecoveryRun
    if ($task -and !(Test-RecoveryTask $task.Definition)) { throw '计划任务同名但内容不符，未修改。' }
    if ($null -ne $run -and $run -cne $runCommand) { throw '登录项同名但内容不符，未修改。' }
    $mode = if ($task -and $run) { 'Duplicate' } elseif ($task) { 'Task' } elseif ($run) { 'Run' } else { 'None' }
    $enabled = ($mode -eq 'Task' -and $task.Enabled -and $task.Definition.Triggers.Item(1).Enabled) -or
        ($mode -eq 'Run' -and (Test-RecoveryRunAllowed))
    return [pscustomobject]@{Mode=$mode; Enabled=[bool]$enabled}
}

function Test-RecoveryWatcher([switch]$RequestStop) {
    try { $signal = [Threading.EventWaitHandle]::OpenExisting("$recoveryLock-stop") }
    catch [Threading.WaitHandleCannotBeOpenedException] { return $false }
    try {
        if ($RequestStop) { $null = $signal.Set() }
        return $true
    } finally { $signal.Dispose() }
}

function Set-RecoveryRegistration([string]$Operation) {
    $scheduler = Get-RecoveryScheduler
    $registration = Get-RecoveryRegistration $scheduler
    if ($Operation -eq 'Install') {
        if ($registration.Mode -eq 'None') {
            try { Register-RecoveryTask $scheduler }
            catch {
                # 仅在确认计划任务创建权限不足且仍无同名登记时回退。
                if ($_.Exception.GetBaseException().HResult -ne -2147024891) { throw }
                if ((Get-RecoveryRegistration $scheduler).Mode -ne 'None') { throw '登记状态已变化，未覆盖。' }
                Register-RecoveryRun
            }
        }
        $registration = Get-RecoveryRegistration $scheduler
        if (!$registration.Enabled) { throw '登记重复、已被禁用或未能读回，请检查登录项。' }
    } elseif ($Operation -eq 'Disable') {
        if ($registration.Mode -in @('Task','Duplicate')) { $scheduler.GetFolder('\').DeleteTask($recoveryName, 0) }
        if ($registration.Mode -in @('Run','Duplicate')) { Remove-RecoveryRun }
        $null = Test-RecoveryWatcher -RequestStop
        $registration = Get-RecoveryRegistration $scheduler
        if ($registration.Mode -ne 'None') { throw '注销后仍存在登录项。' }
    }
    $last = $null
    if (Test-Path -LiteralPath $recoveryLog -PathType Leaf) {
        $line = Get-Content -LiteralPath $recoveryLog -Tail 1 -Encoding UTF8
        if ($line -cmatch '^[0-9T:Z-]{20} [a-z_]+ -?[0-9]+$') { $last = $line }
    }
    return [pscustomobject]@{Mode=$registration.Mode; Enabled=$registration.Enabled; Watching=(Test-RecoveryWatcher); CloseWatcher=(Test-CloseWatcher); LastEvent=$last}
}

function Write-RecoveryEvent([ValidateSet('start_failed','started','service_offline','vue_offline','manual_stop','apply_complete','apply_failed','apply_busy','close_checked','close_failed','close_notice','close_notice_failed')][string]$EventName, [int]$Code) {
    $stamp = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
    $line = "$stamp $EventName $Code" + [Environment]::NewLine
    if ([IO.File]::Exists($recoveryLog) -and [IO.FileInfo]::new($recoveryLog).Length + $line.Length -gt 65536) {
        [IO.File]::WriteAllText($recoveryLog, $line, [Text.Encoding]::ASCII)
    } else {
        [IO.File]::AppendAllText($recoveryLog, $line, [Text.Encoding]::ASCII)
    }
}

function New-RecoveryChildInfo([string]$Exe, [string]$Arguments, [string]$Directory) {
    $info = [Diagnostics.ProcessStartInfo]::new($Exe, $Arguments)
    $info.WorkingDirectory = $Directory
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    # 仅给本次巡检 Python 进程传登录时间，避免写入父进程环境、命令行或日志。
    if ($Exe -eq $recoveryPython) {
        $stamp = [long](Get-WorkspaceLogonStamp)
        if ($stamp -le 0) { throw '无法核实本次登录。' }
        $info.EnvironmentVariables['FUND_RECOVERY_LOGON'] = $stamp.ToString([Globalization.CultureInfo]::InvariantCulture)
    } else { $info.EnvironmentVariables.Remove('FUND_RECOVERY_LOGON') }
    return $info
}

function Invoke-RecoveryChild([string]$Exe, [string]$Arguments, [string]$Directory, [int]$TimeoutSeconds) {
    $process = [Diagnostics.Process]::new()
    try {
        $process.StartInfo = New-RecoveryChildInfo $Exe $Arguments $Directory
        $null = $process.Start()
        # 异步排空两路输出，既不保留凭据，也不等后台服务关闭继承的管道。
        $process.BeginOutputReadLine()
        $process.BeginErrorReadLine()
        if (!$process.WaitForExit($TimeoutSeconds * 1000)) {
            if (!$process.HasExited) { $process.Kill() }
            return 2
        }
        return $process.ExitCode
    } catch { return 2 }
    finally { $process.Dispose() }
}

function Get-RecoveryHealth {
    $health = @{Backend=$false; Frontend=$false}
    try {
        $services = @(& $devEntry -Action Status 2>$null)
        $ready = @{}
        foreach ($service in @('python','java','vue')) {
            $matching = @($services | Where-Object { $_.Service -eq $service -and $_.Running -and $_.Healthy })
            $ready[$service] = $matching.Count -eq 1
        }
        $health.Backend = $ready.python -and $ready.java
        $health.Frontend = $ready.vue
    } catch { return $health }
    return $health
}

function Get-RecoveryStopStamp {
    if (!(Test-Path -LiteralPath $manualStop -PathType Leaf)) { return '0' }
    return [IO.File]::ReadAllText($manualStop).Trim()
}

function Test-RecoveryManualStop {
    $stamp = Get-RecoveryStopStamp
    if ($stamp -notmatch '^[0-9]{1,12}$') { throw '人工停机记录无法核实。' }
    return ([long]$stamp -ne 0 -and [Math]::Abs([long]$stamp - (Get-WorkspaceLogonStamp)) -le 10)
}

function Invoke-RecoveryCloseStep($state, $signal) {
    if ($signal.WaitOne(0) -or (Test-RecoveryManualStop)) { return 4 }
    $code = Invoke-CloseRecovery $state.Close
    $state.CloseChecked = $true
    if ($code -eq 3) { return 3 }
    if ($signal.WaitOne(0) -or (Test-RecoveryManualStop)) { return 4 }
    return $code
}

function Invoke-RecoveryCycle($state, $signal) {
    $state.CloseChecked = $false
    $closeCode = 0
    $pythonArgs = '-B -X utf8 -m app.commands.simulation_recovery'
    $storage = Invoke-RecoveryChild $recoveryPython "$pythonArgs --storage-check" $recoveryRoot 90
    if ($storage -ne 0) { return $storage }
    if ($signal.WaitOne(0)) { return 4 }
    if (Test-RecoveryManualStop) {
        $state.Ready = $true
        Write-RecoveryEvent 'manual_stop' 4
        return 4
    }
    $health = Get-RecoveryHealth
    # 仅前端失联时，收盘取件已经可用，不能为等待前端重启而错过 00:30。
    if ($state.Close -and $health.Backend -and !$health.Frontend) {
        $closeCode = Invoke-RecoveryCloseStep $state $signal
        if ($closeCode -in @(3,4)) { return $closeCode }
    }
    if (!$health.Backend -or !$health.Frontend) {
        $state.Ready = $false
        Write-RecoveryEvent 'service_offline' 2
        if ($signal.WaitOne(0)) { return 4 }
        # Start 在工作区启动锁内再次核实人工停机标记，不抢占已有服务。
        $startArgs = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -WindowStyle Hidden -File "' + $devEntry + '" -Action Start -JavaPackageMode Current -Recovery'
        $start = Invoke-RecoveryChild $recoveryShell $startArgs $PSScriptRoot 600
        $health = Get-RecoveryHealth
        if (!$health.Backend -or ($start -ne 0 -and $health.Frontend)) {
            Write-RecoveryEvent 'start_failed' $start
            return 2
        }
        # 前端异常不影响账户巡检。后续五分钟一轮照常尝试恢复前端。
        if (!$health.Frontend) { Write-RecoveryEvent 'vue_offline' $start }
        else { Write-RecoveryEvent 'started' 0 }
    }
    $state.Ready = $true
    # 先检查收盘窗口，避免账户补数耗时跨过截点。普通取件异常不阻断账户检查。
    if ($state.Close -and !$state.CloseChecked) {
        $closeCode = Invoke-RecoveryCloseStep $state $signal
        if ($closeCode -in @(3,4)) { return $closeCode }
    } elseif ($signal.WaitOne(0) -or (Test-RecoveryManualStop)) {
        return 4
    }
    $code = Invoke-RecoveryChild $recoveryPython "$pythonArgs --apply" $recoveryRoot 900
    if ($code -eq 3) { return 3 }
    $eventName = switch ($code) { 0 { 'apply_complete' } 4 { 'apply_busy' } default { 'apply_failed' } }
    Write-RecoveryEvent $eventName $code
    if ($code -eq 0 -and $closeCode -ne 0) { return $closeCode }
    return $code
}

function Invoke-RecoveryWatch($signal, [switch]$Once, $Close) {
    $state = @{Ready=$false; Close=$Close}
    $attempt = 0
    $delays = @(15,30,60,120)
    while (!$signal.WaitOne(0)) {
        try { $code = Invoke-RecoveryCycle $state $signal }
        catch [IO.IOException] { return 3 }
        catch { $code = 2 }
        if ($Once -or $code -eq 3) { return $code }
        # 登录初始化及意外失联先短暂重试，随后回到每五分钟一次。
        $delay = 300
        if ($state.Ready) { $attempt = 0 }
        elseif ($attempt -lt $delays.Count) { $delay = $delays[$attempt]; $attempt++ }
        if ($state.CloseChecked -and $Close.Next) {
            $delay = Get-CloseRecoveryDelay $Close.Next $delay
        }
        if ($signal.WaitOne($delay * 1000)) { break }
    }
    return 0
}

function Start-RecoveryWatcher([switch]$Once) {
    $mutex = [Threading.Mutex]::new($false, "$recoveryLock-watch")
    $owned = $false
    $signal = $null
    $closeReady = $null
    $close = @{}
    try {
        if (!$Once) {
            try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
            if (!$owned) { return 4 }
        }
        if ($Once) { $signal = [Threading.ManualResetEvent]::new($false) }
        else { $signal = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, "$recoveryLock-stop") }
        if (!$Once -and !(Get-RecoveryRegistration (Get-RecoveryScheduler)).Enabled) { return 2 }
        . (Join-Path $PSScriptRoot 'dev-env.ps1')
        . (Join-Path $PSScriptRoot 'dev-java-runtime.ps1')
        if (!$Once) {
            $closeReady = [Threading.EventWaitHandle]::new($true, [Threading.EventResetMode]::ManualReset, "$recoveryLock-close-v1")
        }
        return Invoke-RecoveryWatch $signal -Once:$Once -Close $close
    } finally {
        if ($close.Icon) { $close.Icon.Dispose() }
        if ($closeReady) { $closeReady.Dispose() }
        if ($signal) { $signal.Dispose() }
        if ($owned) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

# 测试只加载函数，用替身隔离登记、服务及磁盘写入。
if ($MyInvocation.InvocationName -eq '.') { return }
if ($Action -in @('Watch','Once')) { exit (Start-RecoveryWatcher -Once:($Action -eq 'Once')) }
if ($Action -eq 'Reload') { Restart-RecoveryWatcher; return }
Set-RecoveryRegistration $Action
