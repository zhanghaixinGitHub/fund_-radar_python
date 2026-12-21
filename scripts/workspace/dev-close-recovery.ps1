# 由 dev-recovery.ps1 加载。交易日、许可、补取次数、证据和漏采记录归 Python 入口核验。
function Test-CloseWatcher {
    try { $marker = [Threading.EventWaitHandle]::OpenExisting("$recoveryLock-close-v1") }
    catch [Threading.WaitHandleCannotBeOpenedException] { return $false }
    try { return $marker.WaitOne(0) } finally { $marker.Dispose() }
}

function Restart-RecoveryWatcher {
    # 沿用原登记的普通用户、目录和登录触发器。只通知自己的旧监控在当前步骤结束后退出。
    $mutex = [Threading.Mutex]::new($false, "$recoveryLock-reload")
    $owned = $false
    try {
        try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
        if (!$owned) { throw '监控正在重新加载，请勿重复操作。' }
        $scheduler = Get-RecoveryScheduler
        $registration = Get-RecoveryRegistration $scheduler
        if (!$registration.Enabled) { throw '原登录监控未启用或登记重复。' }
        foreach ($file in @($recoveryPython, (Join-Path $recoveryRoot 'app\commands\fund_close_recovery.py'))) {
            if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw '收盘巡检入口不完整，保留旧监控。' }
        }
        if ($registration.Mode -eq 'Task' -and !(Get-RecoveryTask $scheduler).Definition.Settings.AllowDemandStart) {
            throw '原计划任务不允许按需启动，保留旧监控。'
        }
        $null = Test-RecoveryWatcher -RequestStop
        $timer = [Diagnostics.Stopwatch]::StartNew()
        do {
            if ($timer.Elapsed.TotalSeconds -gt 1100) { throw '原监控尚未退出，未启动第二个实例。' }
            $running = Test-RecoveryWatcher
            if (!$running -and $registration.Mode -eq 'Task') {
                $running = (Get-RecoveryTask $scheduler).State -in @(2,4)
            }
            if ($running) { Start-Sleep -Milliseconds 400 }
        } while ($running)
        $current = Get-RecoveryRegistration $scheduler
        if (!$current.Enabled -or $current.Mode -ne $registration.Mode) { throw '监控登记已变化，未启动。' }
        if ($current.Mode -eq 'Task') {
            $task = Get-RecoveryTask $scheduler
            if (!(Test-RecoveryTask $task.Definition) -or !$task.Enabled -or $task.State -ne 3) {
                throw '原计划任务状态不符，未启动。'
            }
            $null = $task.Run($null)
        } elseif ($current.Mode -eq 'Run') {
            Start-Process -FilePath $recoveryShell -ArgumentList $watchArgs -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
        }
        $timer.Restart()
        while (!(Test-CloseWatcher)) {
            if ($timer.Elapsed.TotalSeconds -gt 60) { throw '未确认新监控已载入收盘巡检，请核查登录监控状态。' }
            Start-Sleep -Milliseconds 400
        }
        $status = Set-RecoveryRegistration Status
        if (!$status.Enabled -or !$status.Watching -or !$status.CloseWatcher) { throw '新版监控尚未稳定运行。' }
        return $status
    } finally {
        if ($owned) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

function Get-CloseRecoveryTime {
    return [DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8))
}

function Get-CloseRecoveryNext([DateTimeOffset]$At, $Requested) {
    $start = [DateTimeOffset]::new($At.Date, $At.Offset)
    $bound = $start.AddMinutes(30)
    if ($At -ge $bound) { $bound = $start.AddHours(17) }
    if ($At -ge $bound) { $bound = $start.AddDays(1).AddMinutes(30) }
    # 即使子进程未给出有效计划，最多也只等到下一轮。跨过边界后优先重查。
    $next = $At.AddMinutes(5)
    if ($Requested) {
        $candidate = [DateTimeOffset]$Requested
        if ($candidate -gt $At) { $next = $candidate }
    }
    if ($next -lt $bound) { return $next }
    return $bound
}

function Get-CloseRecoveryDelay([DateTimeOffset]$Next, [int]$Maximum) {
    $remaining = [Math]::Ceiling(($Next - (Get-CloseRecoveryTime)).TotalSeconds)
    return [int][Math]::Min([double]$Maximum, [Math]::Max(1.0, $remaining))
}

function Get-CloseRecoveryReply($Close) {
    if (!$Close.Process) {
        $argsText = '-B -X utf8 -m app.commands.fund_close_recovery --run --fund-code 008888'
        $info = New-RecoveryChildInfo $recoveryPython $argsText $recoveryRoot
        $info.StandardOutputEncoding = [Text.UTF8Encoding]::new($false, $true)
        $process = [Diagnostics.Process]::new()
        $process.StartInfo = $info
        try { $null = $process.Start() } catch { $process.Dispose(); throw }
        $Close.Process = $process
        $process.BeginErrorReadLine()
        $Close.Output = $process.StandardOutput.ReadToEndAsync()
        # 正常请求预算由 Python 控制。超时不强杀写证据中的子进程，迟到的结果留给下一轮。
        if (!$process.WaitForExit(90000)) { return @{Code=2} }
    }
    if (!$Close.Process.HasExited) { return @{Code=2} }
    try {
        $code = $Close.Process.ExitCode
        if ($code -eq 3) { return @{Code=3} }
        if ($code -ne 0 -or !$Close.Output -or !$Close.Output.Wait(1500)) { return @{Code=2} }
        return ConvertFrom-CloseRecoveryReply $Close.Output.Result
    } finally {
        $Close.Process.Dispose()
        $Close.Process = $null
        $Close.Output = $null
    }
}

function ConvertFrom-CloseRecoveryReply([string]$Line) {
    if ($Line.Length -gt 8192 -or $Line.Trim() -match '[\r\n]' -or !$Line.Trim().StartsWith('{')) { return @{Code=2} }
    $reply = ConvertFrom-Json -InputObject $Line
    if ($reply.status -isnot [string] -or $reply.status -cnotmatch '^[A-Z][A-Z0-9_]{0,63}$' -or
        $reply.notify -isnot [bool] -or $reply.message -isnot [string]) { return @{Code=2} }
    # Windows PowerShell 5.1 和 PowerShell 7 对 ISO 日期的自动转换不同，统一按原时区解析。
    $next = $null
    if ($reply.next_check_at) {
        if ($Line -cnotmatch '"next_check_at"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d\d:\d\d:\d\d(?:\.\d{1,7})?\+08:00)"') { return @{Code=2} }
        $next = [DateTimeOffset]::Parse($Matches[1], [Globalization.CultureInfo]::InvariantCulture)
    }
    return @{Code=0; Status=$reply.status; Notify=$reply.notify; Next=$next}
}

function Show-CloseRecoveryNotice($Close, [bool]$Failed) {
    # 屏幕和日志都不输出接口返回、配置、账号或命令错误详情。Windows 可能隐藏通知。
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $Close.Icon = New-Object System.Windows.Forms.NotifyIcon
        $Close.Icon.Icon = [Drawing.SystemIcons]::Information
        $Close.Icon.Visible = $true
        $body = if ($Failed) { '008888 收盘巡检执行异常，请查看本机巡检记录。' }
                else { '008888 有收盘资料需要核对，请查看本机收盘巡检摘要。' }
        $Close.Icon.ShowBalloonTip(8000, '基金雷达 · 收盘资料', $body, 'Info')
        return $true
    } catch { return $false }
}

function Invoke-CloseRecovery($Close) {
    if ($Close.Icon) { $Close.Icon.Dispose(); $Close.Icon = $null }
    $at = Get-CloseRecoveryTime
    if ($Close.Next -and $at -lt $Close.Next -and $at -ge $Close.Last) { return 0 }
    $Close.Last = $at
    try { $reply = Get-CloseRecoveryReply $Close }
    catch [IO.IOException] { return 3 }
    catch { $reply = @{Code=2} }
    if ($reply.Code -eq 3) { return 3 }
    $Close.Next = Get-CloseRecoveryNext $at $reply.Next
    $failed = ($reply.Code -ne 0)
    $status = if ($failed) { 'ERROR' } else { $reply.Status }
    $changed = ($Close.Status -cne $status)
    if ($changed) {
        $eventName = if ($failed) { 'close_failed' } else { 'close_checked' }
        Write-RecoveryEvent $eventName $reply.Code
        $Close.Status = $status
    }
    if ($reply.Notify -or $failed) {
        $day = $at.ToString('yyyyMMdd')
        if ($Close.NoticeDay -ne $day) { $Close.NoticeDay = $day; $Close.Notices = @{} }
        if (!$Close.Notices[$status]) {
            $shown = Show-CloseRecoveryNotice $Close $failed
            $eventName = if ($shown) { 'close_notice' } else { 'close_notice_failed' }
            Write-RecoveryEvent $eventName $reply.Code
            $Close.Notices[$status] = $true
        }
    }
    return $reply.Code
}
