# 独立验证。真实 Python 子进程只打印固定测试数据，所有业务、通知、登记和重载均使用替身。
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'dev-env.ps1')
. (Join-Path $PSScriptRoot 'dev-recovery.ps1')
$recoveryLock = 'Local\FundRadar-test-' + [guid]::NewGuid().ToString('N')
$count = 0
function Assert-CloseTest($Result, [string]$Name) {
    if (!$Result) { throw "验证失败 $Name" }
    $script:count++
}
function Assert-CloseTestRejected([scriptblock]$Operation, [string]$Name) {
    $blocked = $false
    try { $null = & $Operation } catch { $blocked = $true }
    Assert-CloseTest $blocked $Name
}
function Get-CloseRecoveryTime { return $script:clock }
function Set-CloseTestTime([string]$DayTime) { $script:clock = [DateTimeOffset]::Parse($DayTime + '+08:00') }

Set-CloseTestTime '2026-12-18T16:59:48'
$later = $clock.AddDays(2)
Assert-CloseTest ((Get-CloseRecoveryNext $clock $later) -eq $clock.AddSeconds(12)) '白天的远期结果不跨过 17 点'
Assert-CloseTest ((Get-CloseRecoveryDelay ($clock.AddSeconds(12)) 300) -eq 12) '临近窗口缩短等待'
Assert-CloseTest ((Get-CloseRecoveryDelay $later 300) -eq 300) '收盘完成不延误普通账户巡检'
Assert-CloseTest ((Get-CloseRecoveryDelay ($clock.AddSeconds(-60)) 300) -eq 1) '长轮次跨过应查时点及时恢复'
Set-CloseTestTime '2026-12-18T17:00:00'
Assert-CloseTest ((Get-CloseRecoveryNext $clock $later) -eq $clock.AddMinutes(450)) '17 点后截点为次日 00:30'
Assert-CloseTest ((Get-CloseRecoveryNext $clock $null) -eq $clock.AddMinutes(5)) '无下一时刻五分钟复查'
Assert-CloseTest ((Get-CloseRecoveryNext $clock $clock) -eq $clock.AddMinutes(5)) '过时计划不密集重发'
Set-CloseTestTime '2026-12-19T00:25:00'
Assert-CloseTest ((Get-CloseRecoveryNext $clock $later) -eq $clock.AddMinutes(5)) '跨日继续前一收盘窗口'
Set-CloseTestTime '2026-12-19T00:30:00'
Assert-CloseTest ((Get-CloseRecoveryNext $clock $later) -eq $clock.AddMinutes(990)) '截点后等下一窗口'

$payload = '{"status":"WAITING","next_check_at":"2026-12-19T00:41:18.228727+08:00","message":"待补","notify":false}'
$parsed = ConvertFrom-CloseRecoveryReply $payload
Assert-CloseTest ($parsed.Code -eq 0 -and !$parsed.Notify -and $parsed.Next.Offset.TotalHours -eq 8) '保留时区和小数秒'
Assert-CloseTest ((ConvertFrom-CloseRecoveryReply "$payload`n$payload").Code -eq 2) '拒绝多行输出'
Assert-CloseTest ((ConvertFrom-CloseRecoveryReply ($payload.Replace('false','"false"'))).Code -eq 2) '通知必须为布尔值'
Assert-CloseTest ((ConvertFrom-CloseRecoveryReply ($payload.Replace('+08:00','+07:00'))).Code -eq 2) '拒绝错时区'
Assert-CloseTest ((ConvertFrom-CloseRecoveryReply ($payload.Replace('WAITING','invalid text'))).Code -eq 2) '限制状态内容'

& {
    $probe = @{Seen=0; ExitCode=0}
    function New-RecoveryChildInfo($Exe,$Arguments,$Directory) {
        Assert-CloseTest ($Exe -eq $recoveryPython -and $Directory -eq $recoveryRoot -and
            $Arguments -ceq '-B -X utf8 -m app.commands.fund_close_recovery --run --fund-code 008888') '仅限项目和指定基金'
        $probe.Seen++
        $info = [Diagnostics.ProcessStartInfo]::new($Exe, ('-B -X utf8 -c "import os,sys;print(os.environ[''PROBE'']);sys.exit(' + $probe.ExitCode + ')"'))
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $info.EnvironmentVariables['PROBE'] = $payload
        return $info
    }
    $close = @{}
    $got = Get-CloseRecoveryReply $close
    Assert-CloseTest ($got.Code -eq 0 -and $got.Status -ceq 'WAITING' -and !$close.Process) '子进程输出可读，完成后释放句柄'
    $probe.ExitCode = 3
    Assert-CloseTest ((Get-CloseRecoveryReply $close).Code -eq 3) '存储返回码不被有效输出淹没'
    $probe.ExitCode = 2
    Assert-CloseTest ((Get-CloseRecoveryReply $close).Code -eq 2) '普通错误返回码'
    $close.Process = [pscustomobject]@{HasExited=$false}
    Assert-CloseTest ((Get-CloseRecoveryReply $close).Code -eq 2 -and $probe.Seen -eq 3) '迟到子进程仍执行时不重发'
}

$fake = @{Calls=@(); Events=@(); Notices=0; Next=$later; Code=0; Notify=$false; Stopped=$false; Storage=0}
function Get-CloseRecoveryReply($Close) {
    $fake.Calls += 'close'
    if ($fake.StopDuringClose) { $fake.Stopped = $true }
    $fake.Received = $clock
    return @{Code=$fake.Code; Status='WAITING'; Next=$fake.Next; Notify=$fake.Notify}
}
function Write-RecoveryEvent($EventName,$Code) { $fake.Events += "$EventName/$Code" }
function Show-CloseRecoveryNotice($Close,$Failed) { $fake.Notices++; return $true }
function Get-RecoveryHealth { return @{Backend=(!$fake.BackendOffline); Frontend=(!$fake.VueOffline)} }
function Test-RecoveryManualStop { return $fake.Stopped }
function Invoke-RecoveryChild($Exe,$Arguments,$Directory,$TimeoutSeconds) {
    if ($Arguments.EndsWith(' --storage-check')) { $fake.Calls += 'storage'; return [int]$fake.Storage }
    if ($Arguments.EndsWith(' --apply')) { $fake.Calls += 'account'; return 0 }
    if ($Exe -eq $recoveryShell -and $Arguments.EndsWith(' -Action Start -JavaPackageMode Current -Recovery')) {
        $fake.Calls += 'start'
        $script:clock = $clock.AddSeconds($TimeoutSeconds)
        $fake.BackendOffline = $false
        $fake.VueOffline = $fake.KeepVueOffline
        return [int]$fake.VueOffline
    }
    throw '意外的调用'
}
$signal = [Threading.ManualResetEvent]::new($false)
try {
    $state = @{Ready=$false; Close=@{}}
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and ($fake.Calls -join ',') -eq 'storage,close,account') '开机首次优先核查收盘，再查账户'
    $fake.Calls = @()
    $clock = $clock.AddMinutes(5)
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and ($fake.Calls -join ',') -eq 'storage,account') '未到期不启动收盘子进程'
    Set-CloseTestTime '2026-12-19T17:00:00'
    $fake.Calls = @()
    $fake.Next = $clock.AddHours(1)
    $fake.Notify = $true
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and $fake.Notices -eq 1 -and $state.Close.Next -eq $fake.Next) '17 点取件及保留允许重试时刻'
    $clock = $fake.Next
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and $fake.Notices -eq 1) '同日同一提醒不重复'
    $fake.Calls = @()
    $clock = $clock.AddMinutes(6)
    $fake.Code = 2
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 2 -and ($fake.Calls -join ',') -eq 'storage,close,account') '收盘异常仍完整检查账户'
    Assert-CloseTest ($fake.Notices -eq 2 -and $fake.Events -contains 'close_failed/2') '错误单列，不写敏感信息'
    $clock = $clock.AddMinutes(6)
    $fake.Code = 3
    $fake.Calls = @()
    $fake.Events = @()
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 3 -and !$fake.Events -and ($fake.Calls -join ',') -eq 'storage,close') '存储异常停止本轮写入'
    $fake.Stopped = $true
    $fake.Calls = @()
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 4 -and ($fake.Calls -join ',') -eq 'storage') '人工停机不触发自动补取'
    $fake.Stopped = $false
    $fake.Storage = 3
    $fake.Calls = @()
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 3 -and ($fake.Calls -join ',') -eq 'storage') '未通过存储检查不调用业务'

    Set-CloseTestTime '2026-12-19T00:25:00'
    $fake = @{Calls=@(); Events=@(); Code=0; VueOffline=$true; Notify=$false}
    $state = @{Ready=$false; Close=@{}}
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and ($fake.Calls -join ',') -eq 'storage,close,start,account') '仅前端离线先取件，同轮不重复'
    Assert-CloseTest ($fake.Received.Minute -eq 25 -and $clock.Minute -eq 35) '前端启动跨过 00:30 时已经完成收盘检查'
    $fake = @{Calls=@(); Events=@(); Code=2; VueOffline=$true; KeepVueOffline=$true}
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 2 -and ($fake.Calls -join ',') -eq 'storage,close,start,account') '前端持续离线及普通收盘异常均不阻断账户'
    $fake = @{Calls=@(); Events=@(); Code=0; VueOffline=$true; BackendOffline=$true}
    Assert-CloseTest ((Invoke-RecoveryCycle $state $signal) -eq 0 -and ($fake.Calls -join ',') -eq 'storage,start,close,account') '后端也离线时必须先恢复后端'
    $fake = @{Calls=@(); Events=@(); Code=3; VueOffline=$true}
    Assert-CloseTest ((Invoke-RecoveryCycle @{Close=@{}} $signal) -eq 3 -and !$fake.Events -and ($fake.Calls -join ',') -eq 'storage,close') '收盘发现存储异常时不重启前端、不写日志'
    $fake = @{Calls=@(); Events=@(); Code=0; VueOffline=$true; StopDuringClose=$true}
    Assert-CloseTest ((Invoke-RecoveryCycle @{Close=@{}} $signal) -eq 4 -and ($fake.Calls -join ',') -eq 'storage,close') '收盘期间人工停机后不重启前端'
} finally { $signal.Dispose() }

Assert-CloseTest (!(Test-CloseWatcher)) '新监控标志初始不存在'
$marker = [Threading.EventWaitHandle]::new($true, [Threading.EventResetMode]::ManualReset, "$recoveryLock-close-v1")
try { Assert-CloseTest (Test-CloseWatcher) '新监控能被独立识别' } finally { $marker.Dispose() }
Assert-CloseTest (!(Test-CloseWatcher)) '监控退出后标志自动销毁'

$testTask = [pscustomobject]@{State=4; Enabled=$true; Starts=0; Definition=@{Settings=@{AllowDemandStart=$true}}}
$testTask | Add-Member ScriptMethod Run { param($unused) $this.Starts++; $this.State=4 }
$reload = @{Enabled=$true; Stops=0; Ready=$true; Valid=$true}
function Get-RecoveryScheduler { return 'mock' }
function Get-RecoveryTask($scheduler) { return $testTask }
function Test-RecoveryTask($definition) { return $reload.Valid }
function Get-RecoveryRegistration($scheduler) { return @{Mode='Task'; Enabled=$reload.Enabled} }
function Set-RecoveryRegistration($Operation) {
    if ($Operation -ne 'Status') { throw '测试不允许更改登记' }
    return @{Watching=$true; CloseWatcher=$true; Enabled=$true}
}
function Test-RecoveryWatcher([switch]$RequestStop) {
    if ($RequestStop) { $reload.Stops++; $testTask.State = 3 }
    return $false
}
function Test-CloseWatcher { return $testTask.Starts -gt 0 }
function Test-Path { return $reload.Ready }
function Start-Process { throw '不允许另起监控' }
$reload.Enabled = $false
Assert-CloseTestRejected { Restart-RecoveryWatcher } '未启用不得重新加载'
$reload.Enabled = $true
$reload.Ready = $false
Assert-CloseTestRejected { Restart-RecoveryWatcher } '入口缺失保留原监控'
$reload.Ready = $true
$testTask.Definition.Settings.AllowDemandStart = $false
Assert-CloseTestRejected { Restart-RecoveryWatcher } '不允许按需启动时保留旧实例'
Assert-CloseTest ($reload.Stops -eq 0 -and $testTask.Starts -eq 0) '拒绝时没有启停行为'
$testTask.Definition.Settings.AllowDemandStart = $true
Assert-CloseTest ((Restart-RecoveryWatcher).CloseWatcher -and $testTask.Starts -eq 1 -and $reload.Stops -eq 1) '先安全退出再启动原登记'
Write-Output "PASS $count"
