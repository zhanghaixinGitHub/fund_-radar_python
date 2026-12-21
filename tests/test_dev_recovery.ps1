<# 在内存中构造任务定义，替换所有注册、启动、停机及落盘操作。 #>
$ErrorActionPreference = 'Stop'
$workspacePath = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
. (Join-Path $workspacePath 'dev-recovery.ps1')
$assertions = 0
function Assert-Recovery($condition, [string]$message) {
    if (!$condition) { throw "检查失败 $message" }
    $script:assertions++
}
function Assert-RecoveryRefused([scriptblock]$operation, [string]$message) {
    $refused = $false
    try { $null = & $operation } catch { $refused = $true }
    Assert-Recovery $refused $message
}

# 创建未保存的真实 COM 定义，确保 Windows PowerShell 5.1 可识别全部属性。
$definition = New-RecoveryTaskDefinition (Get-RecoveryScheduler)
Assert-Recovery (Test-RecoveryTask $definition) '任务定义必须能被自身识别'
Assert-Recovery ($definition.Settings.MultipleInstances -eq 2 -and $definition.Settings.ExecutionTimeLimit -eq 'PT0S') '新实例忽略，监控不受三天默认时限影响'
Assert-Recovery ($definition.Settings.StartWhenAvailable -and !$definition.Settings.DisallowStartIfOnBatteries -and !$definition.Settings.StopIfGoingOnBatteries) '登录补跑及电池模式'
Assert-Recovery ($definition.Triggers.Item(1).Delay -eq 'PT30S' -and $definition.Triggers.Item(1).Enabled) '登录后延迟'
Assert-Recovery ($runCommand.Length -le 260 -and $runCommand.Contains($workspacePath) -and $runCommand.EndsWith('-Action Watch')) 'Run 是完整且长度受限的固定命令'
$definition.Actions.Item(1).Arguments = '-File other.ps1'
Assert-Recovery (!(Test-RecoveryTask $definition)) '拒绝同名异物'
$definition.Actions.Item(1).Arguments = $watchArgs

# 随机命名的会话信号，与已安装的真实任务完全隔离。
$recoveryLock = 'Local\FundRadar-test-' + [guid]::NewGuid().ToString('N')
$testSignal = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, "$recoveryLock-stop")
try {
    Assert-Recovery ((Test-RecoveryWatcher) -and !$testSignal.WaitOne(0)) '状态探测不影响监控'
    Assert-Recovery ((Test-RecoveryWatcher -RequestStop) -and $testSignal.WaitOne(0)) '原生安全退出信号'
} finally { $testSignal.Dispose() }
Assert-Recovery (!(Test-RecoveryWatcher)) '信号销毁即视为退出'

# 以下所有登记读写都接入内存。状态回读和停机信号也不触碰真实监控。
$recoveryLog = Join-Path $workspacePath ('nonexistent-' + [guid]::NewGuid().ToString('N'))
$memory = [pscustomobject]@{Task=$null; Run=$null; Denied=$false; OtherError=$false; Allowed=$true; Requests=0; Stops=0}
$memory | Add-Member ScriptMethod GetFolder { param($path) return $this }
$memory | Add-Member ScriptMethod DeleteTask { param($name,$flags) $this.Task = $null }
function Get-RecoveryScheduler { return $memory }
function Get-RecoveryTask($scheduler) { return $memory.Task }
function Get-RecoveryRun { return $memory.Run }
function Test-RecoveryRunAllowed { return $memory.Allowed }
function Register-RecoveryTask($scheduler) {
    $memory.Requests++
    if ($memory.Denied) { throw [UnauthorizedAccessException]::new() }
    if ($memory.OtherError) { throw '与权限无关的失败' }
    $memory.Task = [pscustomobject]@{Definition=$definition; Enabled=$true}
}
function Register-RecoveryRun { $memory.Run = $runCommand }
function Remove-RecoveryRun { $memory.Run = $null }
function Test-RecoveryWatcher([switch]$RequestStop) {
    if ($RequestStop) { $memory.Stops++ }
    return $false
}
Assert-Recovery ((Set-RecoveryRegistration Status).Mode -eq 'None') '初始空状态'
Assert-Recovery ((Set-RecoveryRegistration Install).Mode -eq 'Task') '优先计划任务'
Assert-Recovery ((Set-RecoveryRegistration Install).Enabled -and $memory.Requests -eq 1) '重复登记幂等'
$memory.Run = 'other'
Assert-RecoveryRefused { Set-RecoveryRegistration Disable } '同名 Run 拒绝整体撤销'
Assert-Recovery ($memory.Task -and $memory.Run -eq 'other' -and !$memory.Stops) '拒绝时无副作用'
$memory.Run = $null
$definition.Actions.Item(1).Arguments = 'other'
Assert-RecoveryRefused { Set-RecoveryRegistration Install } '同名任务不得接管'
Assert-RecoveryRefused { Set-RecoveryRegistration Disable } '同名任务不得删除'
$definition.Actions.Item(1).Arguments = $watchArgs
Assert-Recovery ((Set-RecoveryRegistration Disable).Mode -eq 'None' -and $memory.Stops -eq 1) '注销任务并发出退出信号'
$memory.OtherError = $true
Assert-RecoveryRefused { Set-RecoveryRegistration Install } '普通错误不得回退 Run'
Assert-Recovery (!$memory.Run) '意外失败后无登记'
$memory.OtherError = $false
$memory.Denied = $true
Assert-Recovery ((Set-RecoveryRegistration Install).Mode -eq 'Run') '仅登记权限不足时回退'
Assert-Recovery ((Set-RecoveryRegistration Install).Enabled -and $memory.Requests -eq 3) 'Run 重复登记幂等'
$memory.Allowed = $false
Assert-Recovery (!(Set-RecoveryRegistration Status).Enabled) 'Windows 禁用状态不得误报'
Assert-Recovery ((Set-RecoveryRegistration Disable).Mode -eq 'None') '注销 Run'
Assert-Recovery ((Set-RecoveryRegistration Disable).Mode -eq 'None') '重复注销幂等'

function Get-WorkspaceLogonStamp { return [long]1000000 }
function Get-RecoveryStopStamp { return $script:stamp }
$parentStamp = $env:FUND_RECOVERY_LOGON
$childInfo = New-RecoveryChildInfo $recoveryPython '--apply' $recoveryRoot
Assert-Recovery ($childInfo.EnvironmentVariables['FUND_RECOVERY_LOGON'] -ceq '1000000') '巡检使用登录秒数'
Assert-Recovery ($childInfo.Arguments -ceq '--apply' -and $env:FUND_RECOVERY_LOGON -ceq $parentStamp) '不写命令行及父环境'
$otherInfo = New-RecoveryChildInfo $recoveryShell 'example' $workspacePath
Assert-Recovery ($otherInfo -is [Diagnostics.ProcessStartInfo] -and !$otherInfo.EnvironmentVariables.ContainsKey('FUND_RECOVERY_LOGON')) '不传递给服务启动进程'
$stamp = '1000010'
Assert-Recovery (Test-RecoveryManualStop) '人工停机同一会话含十秒容差'
$stamp = '999989'
Assert-Recovery (!(Test-RecoveryManualStop)) '新登录不沿用旧停机'
$stamp = '???'
Assert-RecoveryRefused { Test-RecoveryManualStop } '损坏的停机标记不可当作未停机'
$stamp = '0'
$devEntry = {
    param($Action)
    if ($Action -ne 'Status') { throw '意外调用' }
    foreach ($name in @('python','java','vue')) {
        [pscustomobject]@{Service=$name; Running=$true; Healthy=($name -ne $script:offline)}
    }
}
$offline = 'java'
Assert-Recovery (!(Get-RecoveryHealth).Backend) 'Java 不健康'
$offline = 'python'
Assert-Recovery (!(Get-RecoveryHealth).Backend) 'Python 不健康'
$offline = 'vue'
$partial = Get-RecoveryHealth
Assert-Recovery ($partial.Backend -and !$partial.Frontend) '独立判断前端故障'
$offline = ''
$all = Get-RecoveryHealth
Assert-Recovery ($all.Backend -and $all.Frontend) '三端健康'
$devEntry = Join-Path $workspacePath 'dev.ps1'

function New-TestRecoverySignal([int]$Limit = 1) {
    $signal = [pscustomobject]@{Timers=@(); Limit=$Limit; Cancelled=$false}
    $signal | Add-Member ScriptMethod WaitOne {
        param($ms)
        if ($ms -gt 0) { $this.Timers += $ms }
        return ($this.Cancelled -or $this.Timers.Count -ge $this.Limit)
    }
    return $signal
}
function Reset-TestRecovery {
    $script:scenario = @{ Storage=0; Start=0; Apply=0; Online=$false; Calls=@(); Events=@(); StopAfterStart=$false; FailHealth=$false; VueOffline=$false }
    $script:stamp = '0'
}
function Get-RecoveryHealth { return @{Backend=$scenario.Online; Frontend=($scenario.Online -and !$scenario.VueOffline)} }
function Write-RecoveryEvent([string]$EventName, [int]$Code) { $scenario.Events += "$EventName/$Code" }
function Invoke-RecoveryChild([string]$Exe, [string]$Arguments, [string]$Directory, [int]$TimeoutSeconds) {
    if ($Exe -eq $recoveryPython -and $Directory -eq $recoveryRoot) {
        if ($Arguments -ceq '-B -X utf8 -m app.commands.simulation_recovery --storage-check' -and $TimeoutSeconds -eq 90) {
            $scenario.Calls += 'storage'
            return $scenario.Storage
        }
        if ($Arguments -ceq '-B -X utf8 -m app.commands.simulation_recovery --apply' -and $TimeoutSeconds -eq 900) {
            $scenario.Calls += 'apply'
            return $scenario.Apply
        }
    }
    if ($Exe -eq $recoveryShell -and $Directory -eq $workspacePath -and $TimeoutSeconds -eq 600 -and
        $Arguments.EndsWith('"' + $devEntry + '" -Action Start -JavaPackageMode Current -Recovery')) {
        $scenario.Calls += 'start'
        $scenario.Online = ((!$scenario.Start -or $scenario.VueOffline) -and !$scenario.FailHealth)
        if ($scenario.StopAfterStart) { $script:stamp = '1000000' }
        return $scenario.Start
    }
    $scenario.Calls += 'invalid'
    throw '出现未预期的子进程'
}

Reset-TestRecovery
$scenario.Storage = 3
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal)) -eq 3 -and ($scenario.Calls -join ',') -eq 'storage' -and !$scenario.Events) '存储异常不启动、不写日志并停止监控'
Reset-TestRecovery
$scenario.Storage = 2
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 2 -and ($scenario.Calls -join ',') -eq 'storage') '验盘非零一律拒绝'
Reset-TestRecovery
$stamp = '1000000'
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 4 -and ($scenario.Calls -join ',') -eq 'storage') '人工停机不启动、不补数'
Reset-TestRecovery
$scenario.StopAfterStart = $true
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 4 -and ($scenario.Calls -join ',') -eq 'storage,start') '启动与补数之间再次核对停机'
Reset-TestRecovery
$scenario.FailHealth = $true
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 2 -and ($scenario.Calls -join ',') -eq 'storage,start') 'Start 返回成功但未恢复不可补数'
Reset-TestRecovery
$scenario.Online = $true
$scenario.VueOffline = $true
$scenario.Start = 1
$signal = New-TestRecoverySignal 2
Assert-Recovery ((Invoke-RecoveryWatch $signal) -eq 0 -and ($scenario.Calls -join ',') -eq 'storage,start,apply,storage,start,apply') 'Vue 未恢复时后台巡检继续'
Assert-Recovery (($signal.Timers -join ',') -eq '300000,300000' -and $scenario.Events -contains 'vue_offline/1') '前端持续失联使用平常周期并留痕'
$scenario.FailHealth = $true
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 2 -and $scenario.Calls[-1] -eq 'start') '前端故障期间后台也失联则不补数'
Reset-TestRecovery
$scenario.Start = 2
$signal = New-TestRecoverySignal 6
Assert-Recovery ((Invoke-RecoveryWatch $signal) -eq 0 -and ($signal.Timers -join ',') -eq '15000,30000,60000,120000,300000,300000') 'Docker 延迟退避有界'
Assert-Recovery (($scenario.Calls -join ',') -eq ('storage,start,' * 6).TrimEnd(',')) '每次重试均重新验盘'
Reset-TestRecovery
$scenario.Apply = 2
$signal = New-TestRecoverySignal 2
Assert-Recovery ((Invoke-RecoveryWatch $signal) -eq 0 -and ($scenario.Calls -join ',') -eq 'storage,start,apply,storage,apply') '数据失败继续下一轮，健康服务不重复启动'
Assert-Recovery (($signal.Timers -join ',') -eq '300000,300000') '周期五分钟'
$scenario.Apply = 4
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal) -Once) -eq 4 -and $scenario.Events[-1] -eq 'apply_busy/4') '并发返回码'
$scenario.Apply = 3
Assert-Recovery ((Invoke-RecoveryWatch (New-TestRecoverySignal)) -eq 3 -and $scenario.Events[-1] -eq 'apply_busy/4') '补数发现存储异常立即停止写入'
Reset-TestRecovery
$state = @{Ready=$true}
Assert-Recovery ((Invoke-RecoveryCycle $state (New-TestRecoverySignal)) -eq 0 -and ($scenario.Calls -join ',') -eq 'storage,start,apply') '同次登录意外失联自动恢复再补数'
Assert-Recovery (($scenario.Events -join ',') -eq 'service_offline/2,started/0,apply_complete/0') '受限的事件日志'
Write-Output "PASS $assertions"
