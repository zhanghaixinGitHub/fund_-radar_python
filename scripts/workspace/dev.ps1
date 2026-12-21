<#
基金雷达整合工作区入口。始终从脚本所在D盘工作区启动，数据库沿用既有Docker卷。
后台窗口隐藏；Stop/Restart仅处理本脚本保存且PID、创建时间、工程路径都匹配的进程。
开发启动保留手动业务接口，暂停自动分析和训练；模拟账户收益、定投下单与订单结算按开关执行。
JavaPackageMode 默认按内容复用。Restart 可选 Current 回到最近健康版，Previous 回到其上一版，Legacy 使用原时间戳副本。
#>
param([ValidateSet('Start','Stop','Restart','Status','Build','DailyArm','DailyGateStatus','DailyRoundComplete')][string]$Action = 'Status', [switch]$BackendOnly, [switch]$FrontendOnly, [switch]$CheckRemindersOnce, [switch]$DailyRerun, [ValidatePattern('^[0-9]{6}$')][string]$FundCode, [string]$DailyRunDir,
    [ValidateSet('Reuse','Current','Previous','Legacy')][string]$JavaPackageMode = 'Reuse', [switch]$Recovery,
    [switch]$JavaOnly, [switch]$PythonOnly)
$ErrorActionPreference = 'Stop'
if ($PythonOnly -and ($Action -ne 'Restart' -or $JavaOnly -or $BackendOnly -or $FrontendOnly -or
    $CheckRemindersOnce -or $Recovery -or $DailyRerun -or $FundCode -or $DailyRunDir -or
    $PSBoundParameters.ContainsKey('JavaPackageMode'))) {
    throw 'PythonOnly 只用于 Restart 单独更新受管 Python 服务。'
}
if ($JavaOnly -and ($Action -ne 'Restart' -or $BackendOnly -or $FrontendOnly -or $CheckRemindersOnce -or
    $Recovery -or $JavaPackageMode -eq 'Legacy')) {
    throw 'JavaOnly 只用于 Restart 单独切换受管 Java 版本。'
}
$explicitMode = $PSBoundParameters.ContainsKey('JavaPackageMode')
if ($Recovery -and ($Action -ne 'Start' -or $JavaPackageMode -ne 'Current')) {
    throw '自动恢复只允许使用 Start 和最近健康版本 Current。'
}
if ($explicitMode -and $Action -notin @('Start','Restart')) { throw 'JavaPackageMode 仅用于 Start 或 Restart。' }
$launchLock = $null
$javaPackage = $null
$legacyReader = $null
# 所有子进程继承D盘TEMP/缓存；脚本结束恢复调用者环境，避免影响其他项目。
$storageNames = @('TEMP','TMP','PYTHONUTF8','PYTHONIOENCODING','PYTHONPYCACHEPREFIX','PIP_CACHE_DIR',
    'RUFF_CACHE_DIR','XDG_CACHE_HOME','MPLCONFIGDIR','JOBLIB_TEMP_FOLDER','NPM_CONFIG_CACHE','MAVEN_USER_HOME','MAVEN_OPTS','Path',
    'JAVA_HOME','MAVEN_HOME','M2_HOME','PYTHONPATH','PYTHONHOME','NODE_PATH')
$storageBefore = @{}
foreach ($storageName in $storageNames) { $storageBefore[$storageName] = [Environment]::GetEnvironmentVariable($storageName, 'Process') }
try {
. (Join-Path $PSScriptRoot 'dev-env.ps1')
$workspace = $PSScriptRoot
$pythonRoot = Join-Path $workspace '03-python'
$javaRoot = Join-Path $workspace '02-java'
$vueRoot = Join-Path $workspace '01-vue'
$pythonExe = Join-Path $pythonRoot '.venv\Scripts\python.exe'
if ($Action -in @('DailyArm','DailyGateStatus','DailyRoundComplete')) {
    Push-Location $pythonRoot
    try {
        $gateAction = switch ($Action) { 'DailyArm' {'arm'}; 'DailyRoundComplete' {'round-complete'}; default {'status'} }
        $gateArgs = @('--action', $gateAction)
        if ($FundCode) {
            $gateArgs += @('--fund-code', $FundCode)
        } else {
            $gateArgs += @('--thread-id', '01a1d3cd-9d09-7a71-8111-f65243d7963b')
        }
        if ($DailyRerun -and !$FundCode) { $gateArgs += '--rerun-current-window' }
        if ($DailyRerun -and $FundCode -and !$DailyRunDir) { throw '单基金原批次重跑必须用 DailyRunDir 指定已初始化的独立目录' }
        if ($DailyRunDir) {
            if (!$FundCode) { throw 'DailyRunDir仅用于单基金原批次重跑' }
            $gateArgs += @('--run-dir', $DailyRunDir)
        }
        & $pythonExe -B -m app.commands.fund_daily_gate @gateArgs
        exit $LASTEXITCODE
    } finally { Pop-Location }
}
$jdk = Join-Path $javaRoot '.tools\jdk17\jdk-17.0.20.1+1'
$runtime = Join-Path $pythonRoot '.local-runs\workspace-runtime'
$statePath = Join-Path $runtime 'processes.json'
[IO.Directory]::CreateDirectory($runtime) | Out-Null
. (Join-Path $workspace 'dev-java-runtime.ps1')

function Read-State {
    if (Test-Path -LiteralPath $statePath) { return @(Get-Content -LiteralPath $statePath -Raw -Encoding UTF8 | ConvertFrom-Json | ForEach-Object { $_ }) }
    return @()
}
function Process-Record([int]$ProcessNumber) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessNumber" -ErrorAction SilentlyContinue
    if ($p -and $p.CommandLine -and $p.CommandLine.IndexOf($workspace, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        $identity = [pscustomobject]@{ pid=$p.ProcessId; created=$p.CreationDate.ToUniversalTime().Ticks; parentPid=$p.ParentProcessId }
        # 旧记录可能没有 runtimeJar，按实际监听者的 -jar 参数核实，只留本工作区文件名。
        if ($p.ExecutablePath -eq (Join-Path $jdk 'bin\java.exe') -and
            $p.CommandLine -match '(?:^|\s)-jar\s+(?:"([^"]+)"|(\S+))(?=\s|$)') {
            $actual = if ($Matches[1]) { $Matches[1] } else { $Matches[2] }
            $leaf = [IO.Path]::GetFileName($actual)
            if ($actual -eq (Join-Path $runtime $leaf) -and
                $leaf -cmatch '^fund-core-(?:sha256-[0-9a-f]{64}|[0-9]{8}-[0-9]{6}-[0-9]{3})\.jar$') {
                $identity | Add-Member -NotePropertyName runtimeJar -NotePropertyValue $leaf
            }
        }
        return $identity
    }
    return $null
}
function Test-Owned($entry) {
    if (!$entry) { return $false }
    $current = Process-Record $entry.pid
    return $current -and $current.created -eq $entry.created
}
function Listener([int]$Port) {
    return Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | Where-Object {$_.LocalPort -eq $Port -and $_.LocalAddress -in @('127.0.0.1','0.0.0.0','::')} | Select-Object -First 1
}
function Get-OwnedListener($service, $entry) {
    if (!$entry.listener) { return $null }
    $socket = Listener $service.port
    if (!$socket -or $socket.OwningProcess -ne $entry.listener.pid) { return $null }
    $owner = Process-Record $socket.OwningProcess
    if (!$owner -or $owner.created -ne $entry.listener.created) { return $null }
    if ($service.name -eq 'java' -and (!$owner.runtimeJar -or ($entry.runtimeJar -and $entry.runtimeJar -ne $owner.runtimeJar))) { return $null }
    return $owner
}
function Test-WorkspaceHealth($service, $entry) {
    # 在请求两侧核对实际监听者，拒绝旧进程退出后其他进程返回的 200。
    return ((Get-OwnedListener $service $entry) -and (Test-Health $service) -and (Get-OwnedListener $service $entry))
}
function Assert-PythonRestart($entry) {
    # Windows venv 的父进程可能只是启动器，实际监听由基础解释器子进程承担。
    $parent = $entry.parent
    $listener = $entry.listener
    if (!$parent -or !$listener -or !(Test-Owned $parent) -or !(Get-OwnedListener $services[0] $entry)) {
        throw 'PythonOnly 未核实原 Python 进程身份，未停止服务。'
    }
    $invocation = '^"?' + [regex]::Escape($pythonExe) + '"?\s+-B\s+-m\s+uvicorn\s+app\.main:app\s+--host\s+127\.0\.0\.1\s+--port\s+8000\s*$'
    $processes = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction Stop)
    $launcher = $processes | Where-Object ProcessId -eq $parent.pid
    $server = $processes | Where-Object ProcessId -eq $listener.pid
    if (!$launcher -or !$server -or $launcher.ExecutablePath -ne $pythonExe -or
        $launcher.CreationDate.ToUniversalTime().Ticks -ne $parent.created -or $launcher.CommandLine -notmatch $invocation -or
        $server.CreationDate.ToUniversalTime().Ticks -ne $listener.created -or $server.CommandLine -notmatch $invocation -or
        ($server.ProcessId -ne $launcher.ProcessId -and ($server.ParentProcessId -ne $launcher.ProcessId -or
         $server.ExecutablePath -ne (Join-Path $pythonRoot '.tools\python313\python.exe')))) {
        throw 'PythonOnly 原进程不属于本工作区的 Uvicorn 服务，未停止服务。'
    }
    if ($processes | Where-Object { $_.CommandLine -like "*$workspace*" -and $_.CommandLine -match '\s-m\s+app\.commands\.' }) {
        throw 'PythonOnly 工作区仍有批次命令在执行，未停止服务。'
    }
    if (Get-NetTCPConnection -ErrorAction Stop | Where-Object { $_.LocalPort -eq 8000 -and $_.State -eq 'Established' }) {
        throw 'PythonOnly 服务仍有活动连接，未停止服务。'
    }
}
function Stop-WorkspaceProcess($owned) {
    if (!$owned) { return }
    $process = Get-Process -Id $owned.pid -ErrorAction SilentlyContinue
    if (!$process) { return }
    try {
        if (!(Test-Owned $owned)) { return }
        if (!$process.HasExited) { Stop-Process -InputObject $process -ErrorAction Stop }
        if (!$process.WaitForExit(10000)) { throw "工作区进程 $($owned.pid) 未按时退出。" }
    } finally { $process.Dispose() }
}
function Test-Health($service) {
    try {
        if ($service.name -eq 'python') {
            # 令牌只在Python进程内读取，不经命令行、状态文件或控制台传递。
            $previousPreference = $ErrorActionPreference
            Push-Location $pythonRoot
            try {
                $ErrorActionPreference = 'Continue'
                # Python 使用单引号，兼容新旧 PowerShell 的参数传递，避免反斜线导致检查脚本语法错误。
                $healthCode = "import sys,httpx; from app.core.config import get_settings; s=get_settings(); r=httpx.get('http://127.0.0.1:8000/internal/v1/health',headers={'X-Service-Token':s.ai_service_token.get_secret_value()},timeout=3,trust_env=False); print(r.status_code); sys.exit(0 if r.status_code==200 else 1)"
                $healthStatus = & $pythonExe -B -c $healthCode 2>$null
                return $healthStatus -eq '200'
            } finally {
                $ErrorActionPreference = $previousPreference
                Pop-Location
            }
        }
        if ($service.name -eq 'java') {
            $response = Invoke-WebRequest -Uri $service.health -TimeoutSec 3 -UseBasicParsing -MaximumRedirection 0
            # Actuator 的 +json 媒体类型在 Windows PowerShell 和新版 PowerShell 中都可能返回字节。
            $body = if ($response.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($response.Content) } else { $response.Content }
            $health = ConvertFrom-Json -InputObject $body
            return ($response.StatusCode -eq 200 -and $health.status -is [string] -and $health.status -ceq 'UP')
        }
        return (Invoke-WebRequest -Uri $service.health -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200
    } catch { return $false }
}
$services = @(
    @{name='python';port=8000;cwd=$pythonRoot;exe=$pythonExe;args=@('-B','-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000')},
    @{name='java';port=8080;cwd=$javaRoot;exe=(Join-Path $jdk 'bin\java.exe');health='http://127.0.0.1:8080/actuator/health'},
    @{name='vue';port=5173;cwd=$vueRoot;exe=(Join-Path $workspace '.tools\node\node.exe');health='http://127.0.0.1:5173/';args=@((Join-Path $vueRoot 'node_modules\vite\bin\vite.js'),'--host','127.0.0.1','--port','5173','--strictPort')}
)

if ($CheckRemindersOnce -and $Action -ne 'Restart') { throw '执行一次提醒检查请使用 Restart -CheckRemindersOnce。' }
if ($FrontendOnly -and ($Action -ne 'Build' -or $BackendOnly)) { throw 'FrontendOnly仅用于独立前端构建，不能同时指定BackendOnly。' }
if ($Action -eq 'Build') {
    $previousJava = $env:JAVA_HOME; $previousPath = $env:Path
    try {
        $env:JAVA_HOME = $jdk; $env:Path = "$jdk\bin;$env:Path"
        if (!$FrontendOnly) {
            # 覆盖 Maven 生成普通包到替换为最终可启动包的整个窗口。
            $buildLock = Enter-WorkspaceLaunchLock $runtime
            try {
                Push-Location $javaRoot
                try { & (Join-Path $workspace '.tools\maven\bin\mvn.cmd') -o -DskipTests package; if ($LASTEXITCODE -ne 0) { throw 'Java构建失败' } } finally { Pop-Location }
            } finally { $buildLock.Dispose() }
        }
        if (!$BackendOnly) {
            Push-Location $vueRoot
            try { & (Join-Path $workspace '.tools\node\npm.cmd') run build; if ($LASTEXITCODE -ne 0) { throw '前端构建失败' } } finally { Pop-Location }
        }
    } finally { $env:JAVA_HOME=$previousJava; $env:Path=$previousPath }
    exit 0
}
if ($Action -in @('Start','Stop','Restart')) {
    $launchLock = Enter-WorkspaceLaunchLock $runtime
    $manualStopPath = Join-Path $runtime 'recovery-manual-stop.txt'
    if ($Action -eq 'Stop') {
        Write-WorkspaceJson $manualStopPath (Get-WorkspaceLogonStamp)
    } elseif (!$JavaOnly -and !$PythonOnly -and (Test-Path -LiteralPath $manualStopPath)) {
        if ($Recovery) {
            # 自动检查与人工停机可能同时到达，在启动锁内再判断一次。
            $stamp = [long]::Parse([IO.File]::ReadAllText($manualStopPath))
            if ([Math]::Abs($stamp - (Get-WorkspaceLogonStamp)) -le 10) {
                throw '本次登录已手动停止，等待人工启动或下次登录。'
            }
        } else { Write-WorkspaceJson $manualStopPath 0 }
    }
    $jar = Join-Path $javaRoot 'target\fund-core-0.1.0-SNAPSHOT.jar'
    # 重启前先核对候选包，回切不依赖 target。已有监听时 Start 仍沿用下方原进程检查。
    if (!$PythonOnly -and ($Action -eq 'Restart' -or ($Action -eq 'Start' -and ($explicitMode -or !(Listener 8080))))) {
        if ($JavaPackageMode -in @('Reuse','Legacy') -and !(Test-Path -LiteralPath $jar -PathType Leaf)) {
            throw '缺少Java构建产物，请先运行 .\dev.ps1 Build。'
        }
        if ($JavaPackageMode -eq 'Legacy') {
            $legacyReader = [IO.File]::OpenRead($jar)
            Assert-JavaBootArchive $legacyReader
        } else {
            $checkOnly = $Action -eq 'Start' -and [bool](Listener 8080)
            $javaPackage = Open-JavaRuntimePackage -Lock $launchLock -BuildPath $jar -Mode $JavaPackageMode -ExistingOnly:$checkOnly -VerifyBoot
        }
    }
}
if ($Action -in @('Stop','Restart')) {
    $oldState = @(Read-State)
    if ($JavaOnly -or $PythonOnly) {
        # 只筛选本次要停止和启动的服务。写回仍以全量状态为基础，保留其余进程身份。
        $selected = if ($PythonOnly) { 'python' } else { 'java' }
        $singleMode = if ($PythonOnly) { 'PythonOnly' } else { 'JavaOnly' }
        foreach ($other in @($services | Where-Object { $_.name -ne $selected })) {
            $existing = @($oldState | Where-Object { $_.name -eq $other.name })
            if ($existing.Count -ne 1 -or !(Test-WorkspaceHealth $other $existing[0])) {
                throw "$singleMode 需要现有 $($other.name) 健康，未停止服务。"
            }
        }
        foreach ($container in @('fund-radar-postgres-1','fund-radar-redis-1')) {
            $running = & docker inspect --format '{{.State.Running}}' $container 2>$null
            if ($LASTEXITCODE -ne 0 -or $running -ne 'true') { throw "$singleMode 需要现有容器正在运行，未停止服务。" }
        }
        $services = @($services | Where-Object { $_.name -eq $selected })
        $oldState = @($oldState | Where-Object { $_.name -eq $selected })
        if ($PythonOnly) {
            if ($oldState.Count -ne 1) { throw 'PythonOnly 缺少唯一的运行记录。' }
            Assert-PythonRestart $oldState[0]
            # 先用同一解释器导入新代码，检查存储、只读同步状态、工单及活跃批次。失败不触碰原进程。
            Push-Location $pythonRoot
            try {
                $release = & $pythonExe -B -m app.commands.python_restart_check $oldState[0].listener.created
                if ($LASTEXITCODE -ne 0 -or @($release).Count -ne 1 -or $release -cnotmatch '^[a-f0-9]{64}$') {
                    throw 'PythonOnly 存储、代码或任务空闲检查未通过，未停止服务。'
                }
            } finally { Pop-Location }
            Assert-PythonRestart $oldState[0]
        } elseif ($oldState.Count -ne 1 -or !$oldState[0].parent.runtimeJar -or
                $oldState[0].parent.runtimeJar -ne $oldState[0].runtimeJar -or
                ($oldState[0].listener -and ($oldState[0].parent.pid -ne $oldState[0].listener.pid -or
                  $oldState[0].parent.created -ne $oldState[0].listener.created))) {
            throw 'JavaOnly 未核实原 Java 进程身份，未停止服务。'
        }
    }
    if ($Action -eq 'Restart') {
        foreach ($service in $services) {
            $entry = $oldState | Where-Object {$_.name -eq $service.name} | Select-Object -First 1
            if ((Listener $service.port) -and !(Get-OwnedListener $service $entry)) {
                throw "端口$($service.port)归属不符，未停止服务。"
            }
        }
    }
    foreach ($entry in $oldState) {
        foreach ($owned in @($entry.listener,$entry.parent)) {
            Stop-WorkspaceProcess $owned
        }
    }
    if ($Action -eq 'Stop') { Write-Output '已停止本工作区入口记录的服务。'; exit 0 }
    foreach ($service in $services) {
        if (Listener $service.port) { throw "端口$($service.port)仍被占用，已停止重启。" }
    }
}
if ($Action -eq 'Status') {
    $state = @(Read-State)
    foreach ($service in $services) {
        $entry = $state | Where-Object {$_.name -eq $service.name} | Select-Object -First 1
        $owner = Get-OwnedListener $service $entry
        $healthy = $owner -and (Test-Health $service)
        if ($owner) { $owner = Get-OwnedListener $service $entry }
        [pscustomobject]@{Service=$service.name;Port=$service.port;Running=[bool]$owner;Healthy=[bool]($owner -and $healthy);RuntimeJar=$owner.runtimeJar}
    }
    exit 0
}

# 只恢复已有容器，不创建、初始化或替换现有数据卷。
foreach ($container in @('fund-radar-postgres-1','fund-radar-redis-1')) {
    $running = & docker inspect --format '{{.State.Running}}' $container 2>$null
    if ($LASTEXITCODE -ne 0) { throw "未找到现有容器$container，未创建替代数据库。" }
    if ($running -ne 'true') {
        if ($JavaOnly -or $PythonOnly) { throw '切换期间已有容器状态发生改变，未更改容器。' }
        & docker start $container | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "现有容器$container未能恢复。" }
    }
}
$state = @(Read-State)
$previousRedis = $env:FUND_REDIS_PASSWORD
$previousPythonUtf8 = $env:PYTHONUTF8
$previousPythonIoEncoding = $env:PYTHONIOENCODING
$reminderCheckEnabled = $CheckRemindersOnce.IsPresent.ToString().ToLowerInvariant()
try {
    # Windows重定向日志也使用UTF-8，避免中文按系统代码页写入后被误读。
    $env:PYTHONUTF8 = '1'
    $env:PYTHONIOENCODING = 'utf-8'
    # 沿用infra现有Redis凭据，仅注入子进程环境；不重建容器或数据卷。
    $redis = Get-Content -LiteralPath (Join-Path $vueRoot 'infra\.env') -Encoding UTF8 | Where-Object {$_ -match '^REDIS_PASSWORD='} | Select-Object -First 1
    if (!$redis) { throw '现有infra配置缺少Redis凭据。' }
    $env:FUND_REDIS_PASSWORD = $redis.Substring($redis.IndexOf('=')+1).Trim().Trim('"').Trim("'")
    foreach ($service in $services) {
        $entry = $state | Where-Object {$_.name -eq $service.name} | Select-Object -First 1
        $listening = Listener $service.port
        if ($listening) {
            if ($Action -eq 'Start' -and (Test-WorkspaceHealth $service $entry)) {
                if ($service.name -eq 'java' -and $explicitMode) {
                    $activeJar = (Get-OwnedListener $service $entry).runtimeJar
                    $matchesRequest = $false
                    if ($javaPackage) {
                        $matchesRequest = $activeJar -eq [IO.Path]::GetFileName($javaPackage.Path)
                    } elseif ($activeJar -and $activeJar -notlike 'fund-core-sha256-*') {
                        $selected = (Get-FileHash -InputStream $legacyReader -Algorithm SHA256).Hash
                        $matchesRequest = $selected -eq (Get-FileHash -LiteralPath (Join-Path $runtime $activeJar) -Algorithm SHA256).Hash
                    }
                    if (!$matchesRequest) { throw '运行中的 Java 不是指定版本，请使用 Restart 切换。' }
                }
                continue
            }
            throw "端口$($service.port)已占用，未接管已有进程。"
        }
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        if ($service.name -eq 'java') {
            if ($JavaPackageMode -eq 'Legacy') {
                $runJar = Join-Path $runtime "fund-core-$stamp.jar"
                [IO.File]::Copy($jar, $runJar, $false)
            } else {
                if (!$javaPackage) {
                    $javaPackage = Open-JavaRuntimePackage -Lock $launchLock -BuildPath $jar -Mode $JavaPackageMode -VerifyBoot
                }
                $runJar = $javaPackage.Path
            }
            $calendarManifest = Join-Path $pythonRoot 'app\data\calendars\verified_extensions.json'
            $service.args = @('-Dfile.encoding=UTF-8',"-Djava.io.tmpdir=$env:TEMP","-Dfund.calendar.manifest=$calendarManifest",'-jar',$runJar,'--server.address=127.0.0.1','--server.port=8080',
                '--ai.service.base-url=http://127.0.0.1:8000','--portfolio.advice.enabled=false','--analysis.delivery.enabled=false',
                '--direction1d.review-enabled=false','--direction1d.training-enabled=false',
                "--notification.review.enabled=$reminderCheckEnabled","--notification.rules.enabled=$reminderCheckEnabled",
                '--simulation.settlement.enabled=true','--simulation.initial-delay=PT15S','--simulation.valuation.enabled=true',
                "--simulation.valuation.owner-file=$(Join-Path $pythonRoot '.local-runs\automation-owner\account.json')")
        }
        if ($service.name -eq 'java' -and $CheckRemindersOnce) {
            $service.args += '--notification.rules.run-once-on-start=true'
        }
        $launched = Start-Process -WindowStyle Hidden -FilePath $service.exe -ArgumentList $service.args -WorkingDirectory $service.cwd -PassThru `
            -RedirectStandardOutput (Join-Path $runtime "$($service.name)-$stamp.out.log") `
            -RedirectStandardError (Join-Path $runtime "$($service.name)-$stamp.err.log")
        try {
            # 冷启动时 Windows 可能暂时还查不到新进程的命令行。只重查本次启动的进程，
            # 一旦确知身份便立即校验。既有进程、运行包不符和超时均不接管。
            $seen = [Diagnostics.Stopwatch]::StartNew()
            do {
                $parent = Process-Record $launched.Id
                if ($launched.HasExited -or ($parent -and ($service.name -ne 'java' -or $parent.runtimeJar))) {
                    break
                }
                Start-Sleep -Milliseconds 200
            } while ($seen.ElapsedMilliseconds -lt 5000)
            $entry = [pscustomobject]@{name=$service.name;port=$service.port;parent=$parent;listener=$null}
            if ($service.name -eq 'java') {
                $leaf = [IO.Path]::GetFileName($runJar)
                if (!$parent -or $parent.runtimeJar -ne $leaf) { throw 'Java 启动进程与所选运行包不符。' }
                $entry | Add-Member -NotePropertyName runtimeJar -NotePropertyValue $leaf
                $publication = if ($javaPackage) {
                    @{ mode=$JavaPackageMode; publishedBytes=$javaPackage.PublishedBytes; stagedBytes=$javaPackage.StagedBytes }
                } else {
                    @{ mode='Legacy'; publishedBytes=$legacyReader.Length; stagedBytes=0L }
                }
                $entry | Add-Member -NotePropertyName packageWrite -NotePropertyValue $publication
            }
            $state = @($state | Where-Object {$_.name -ne $service.name}) + @($entry)
            Write-WorkspaceJson $statePath $state
            $ready = $false
            for ($attempt=0; $attempt -lt 60; $attempt++) {
                $listening = Listener $service.port
                if ($listening) {
                    $owner = Process-Record $listening.OwningProcess
                    if (!$owner) { throw "端口$($service.port)被其他工程占用。" }
                    $sameProcess = $parent -and $owner.pid -eq $parent.pid -and $owner.created -eq $parent.created
                    $pythonChild = $service.name -eq 'python' -and $parent -and $owner.parentPid -eq $parent.pid -and $owner.created -ge $parent.created
                    if ((!$sameProcess -and !$pythonChild) -or ($service.name -eq 'java' -and $owner.runtimeJar -ne $entry.runtimeJar)) {
                        throw "$($service.name) 监听进程与本次启动的进程不符，未接管或登记健康版本。"
                    }
                    if (!$entry.listener -or $entry.listener.pid -ne $owner.pid -or $entry.listener.created -ne $owner.created) {
                        $entry.listener = $owner
                        Write-WorkspaceJson $statePath $state
                    }
                    if (Test-Health $service) {
                        if (!(Get-OwnedListener $service $entry) -or ($service.name -eq 'java' -and $launched.HasExited)) {
                            throw '健康检查期间监听进程已变更，未登记健康版本。'
                        }
                        $ready = $true
                        break
                    }
                }
                if ($launched.HasExited) { break }
                Start-Sleep -Milliseconds 1000
            }
            if (!$ready) { throw "$($service.name)健康检查未通过，日志位于$runtime。" }
            if ($PythonOnly) {
                $logPath = Join-Path $runtime "python-$stamp.err.log"
                if (!(Select-String -LiteralPath $logPath -Pattern "market_runtime_sha256=$release" -SimpleMatch -Quiet)) {
                    throw 'Python 服务健康，但本次启动的行情代码与重启前核验版本不符，请核对启动日志。'
                }
                Write-Output "Python 行情代码 $release 已由新进程加载。"
            }
            if ($service.name -eq 'java' -and $javaPackage) {
                Confirm-JavaRuntimePackage $javaPackage
                Write-Output "Java 运行包 $($entry.runtimeJar)，本次新增 $($javaPackage.PublishedBytes) 字节。"
            }
        } catch {
            # 只用本次 Start-Process 返回的进程对象，不按端口或事后查到的进程号清场。
            if ($service.name -eq 'java' -and !$launched.HasExited) {
                Stop-Process -InputObject $launched -ErrorAction Stop
                if (!$launched.WaitForExit(10000)) { throw '本次启动失败的 Java 进程未按时退出。' }
            }
            throw
        } finally { $launched.Dispose() }
        Write-Output "$($service.name)已从D盘工程启动，端口$($service.port)。"
    }
} finally {
    $env:FUND_REDIS_PASSWORD = $previousRedis
    $env:PYTHONUTF8 = $previousPythonUtf8
    $env:PYTHONIOENCODING = $previousPythonIoEncoding
}
} finally {
    if ($javaPackage) { Close-JavaRuntimePackage $javaPackage }
    if ($legacyReader) { $legacyReader.Dispose() }
    if ($launchLock) { $launchLock.Dispose() }
    foreach ($storageName in $storageNames) { [Environment]::SetEnvironmentVariable($storageName, $storageBefore[$storageName], 'Process') }
}
