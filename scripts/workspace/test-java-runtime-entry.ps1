# T05 入口演练。复制原脚本，在独立 D 盘目录替换外部命令。只使用小型 ZIP 包和模拟进程。
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'dev-env.ps1')
if ($env:TEMP -notlike 'D:\*') { throw '测试暂存必须位于 D 盘。' }
$fixture = Join-Path $env:TEMP ('java-entry-' + [guid]::NewGuid().ToString('N'))
$runtime = Join-Path $fixture '03-python\.local-runs\workspace-runtime'
$target = Join-Path $fixture '02-java\target'
$infra = Join-Path $fixture '01-vue\infra'
foreach ($path in @($target,$runtime,$infra)) { [void][IO.Directory]::CreateDirectory($path) }
foreach ($file in @('dev.ps1','dev-java-runtime.ps1')) {
    [IO.File]::Copy((Join-Path $PSScriptRoot $file), (Join-Path $fixture $file))
}
[IO.File]::WriteAllText((Join-Path $infra '.env'), 'REDIS_PASSWORD=fixture')
$entryPoint = Join-Path $fixture 'dev.ps1'
$buildPath = Join-Path $target 'fund-core-0.1.0-SNAPSHOT.jar'
$historyPath = Join-Path $runtime 'java-healthy.json'
$stateFile = Join-Path $runtime 'processes.json'
$sim = @{ next=900000; processes=@{}; sockets=@{}; stopped=@(); fault=''; builds=0; lockSeen=$false; waits=0 }
# 不提供真实 Maven、Python、Java、容器或端口。假进程由模拟状态表管理。
$stub = @'
function Invoke-FixturePython {
    if ($args -contains 'app.commands.python_restart_check') {
        $global:LASTEXITCODE=0
        if ($sim.fault -eq 'pythonBusy') { $global:LASTEXITCODE=1; return }
        if ($sim.fault -eq 'lateConnection') { $sim.fault='pythonConnection' }
        return ('a' * 64)
    }
    '200'
}
function Invoke-FixtureBuild {
    $sim.builds++
    try {
        $probe = [IO.File]::Open((Join-Path $runtime 'workspace-launch.lock'), 'Open', 'Read', 'None')
        $probe.Dispose()
    } catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
        $sim.lockSeen=$true
    }
    $global:LASTEXITCODE=0
}
Set-Alias -Name (Join-Path $PSScriptRoot '03-python\.venv\Scripts\python.exe') -Value Invoke-FixturePython
Set-Alias -Name (Join-Path $PSScriptRoot '.tools\maven\bin\mvn.cmd') -Value Invoke-FixtureBuild
function docker {
    if ($args[0] -ne 'inspect') { throw 'Unexpected container action' }
    $global:LASTEXITCODE=0
    'true'
}
function Start-Sleep { param($Milliseconds) }
function Get-NetTCPConnection { param($State,$ErrorAction)
    if (!$State -and $sim.fault -eq 'pythonConnection') {
        [pscustomobject]@{LocalPort=8000;State='Established'}
    }
    foreach ($port in $sim.sockets.Keys) {
        [pscustomobject]@{LocalPort=$port;LocalAddress='127.0.0.1';OwningProcess=$sim.sockets[$port]}
    }
}
function Get-CimInstance { param($ClassName,$Filter,$ErrorAction)
    if ($Filter -like "*winlogon.exe*") { return [pscustomobject]@{CreationDate=$sim.logon} }
    if ($Filter -eq "Name='python.exe'") {
        $sim.processes.Values | Where-Object { $_.port -eq 8000 }
        if ($sim.fault -eq 'batchCommand') { [pscustomobject]@{ProcessId=899001;CommandLine="$fixture\python.exe -m app.commands.fund_daily_gate"} }
        return
    }
    $number = [int]($Filter.Split('=')[1])
    if ($sim.cold -and $sim.processes[$number].port -eq 8080) {
        $sim.cold = $false
        return $null
    }
    $sim.processes[$number]
}
function Get-Process { param($Id,$ErrorAction)
    $sim.processes[[int]$Id]
}
function Stop-Process { param($InputObject,$ErrorAction)
    if (!$sim.processes.ContainsKey($InputObject.Id)) { throw 'Attempt to stop an unknown process' }
    $sim.stopped += $InputObject.Id
    $InputObject.HasExited = $true
    $sim.processes.Remove($InputObject.Id)
    if ($sim.sockets[$InputObject.port] -eq $InputObject.Id -and $sim.fault -ne 'stuck') {
        $sim.sockets.Remove($InputObject.port)
    }
}
function Start-Process {
    param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle,[switch]$PassThru,$RedirectStandardOutput,$RedirectStandardError)
    if ($WindowStyle -ne 'Hidden' -or !$WorkingDirectory.StartsWith($fixture)) { throw 'Invalid test launch' }
    $port = switch ([IO.Path]::GetFileName($FilePath)) {
        'python.exe' {8000}
        'java.exe' {8080}
        'node.exe' {5173}
        default {throw 'Unexpected executable'}
    }
    $sim.next++
    $id = $sim.next
    $process = [pscustomobject]@{Id=$id;ProcessId=$id;CreationDate=[datetime]::UtcNow;ParentProcessId=9
        ExecutablePath=$FilePath;CommandLine=(@($FilePath)+$ArgumentList -join ' ');HasExited=$false;port=$port}
    $process | Add-Member ScriptMethod Dispose {}
    $process | Add-Member ScriptMethod WaitForExit {param($timeout) $sim.waits++; return $this.HasExited }
    $sim.processes[$id] = $process
    $sim.sockets[$port] = $id
    if ($port -eq 8000 -and $PythonOnly) {
        $fingerprint = if ($sim.fault -eq 'pythonDrift') { 'b' * 64 } else { 'a' * 64 }
        [IO.File]::WriteAllText($RedirectStandardError, "market_runtime_sha256=$fingerprint")
    }
    if ($port -eq 8080 -and $sim.fault -eq 'wrongJar') {
        $process.CommandLine = $process.CommandLine.Replace('fund-core-sha256-', 'wrong-file-')
    }
    if ($port -eq 8080 -and $sim.fault -eq 'stateBusy') {
        $sim.heldState = [IO.File]::OpenRead($statePath)
    }
    return $process
}
function Invoke-WebRequest { param($Uri,$TimeoutSec,[switch]$UseBasicParsing,$MaximumRedirection)
    $body = '{"status":"UP"}'
    if ($Uri -like '*:8080/*') {
        if ($MaximumRedirection -ne 0) { throw 'Redirects not disabled' }
        switch ($sim.fault) {
            'down' { $body = '{"status":"DOWN"}' }
            'takeover' { $sim.sockets[8080] = 990000 }
            'recycled' { $p = $sim.processes[$sim.sockets[8080]]; $p.CreationDate = $p.CreationDate.AddSeconds(1) }
        }
    }
    [pscustomobject]@{ StatusCode=200; Content=[Text.Encoding]::UTF8.GetBytes($body) }
}
'@
[IO.File]::WriteAllText((Join-Path $fixture 'dev-env.ps1'), $stub, [Text.Encoding]::UTF8)
Add-Type -AssemblyName System.IO.Compression
function Write-JarFixture([string]$Version, [int]$Year=2020, [switch]$Incomplete) {
    $stream = [IO.File]::Open($buildPath,'Create','Write','None')
    try {
        $archive = [IO.Compression.ZipArchive]::new($stream,[IO.Compression.ZipArchiveMode]::Create)
        try {
            # 极小结构样本，仅模拟目录和清单，类条目不含可执行代码。
            $items = [ordered]@{'META-INF/MANIFEST.MF'="Manifest-Version: 1.0`r`nImplementation-Version: $Version`r`n"}
            if (!$Incomplete) {
                $items['META-INF/MANIFEST.MF'] += "Main-Class: mock.Launcher`r`nStart-Class: mock.App`r`n`r`n"
                $items['mock/Launcher.class'] = 'fixture'
                $items['BOOT-INF/classes/mock/App.class'] = 'fixture'
            }
            foreach ($name in $items.Keys) {
                $item = $archive.CreateEntry($name)
                $item.LastWriteTime=[DateTimeOffset]::new($Year,1,1,0,0,0,[TimeSpan]::Zero)
                $data = [Text.Encoding]::ASCII.GetBytes($items[$name])
                $out = $item.Open()
                try { $out.Write($data,0,$data.Length) } finally { $out.Dispose() }
            }
        } finally { $archive.Dispose() }
    } finally { $stream.Dispose() }
}
$cases = [Collections.Generic.List[string]]::new()
function Assert-Entry([bool]$Condition,[string]$Case) {
    if (!$Condition) { throw "Entry T05 failed: $Case" }
    $cases.Add($Case)
}
function Assert-EntryBlocked([scriptblock]$Call,[string]$Expected,[string]$Case) {
    $blocked = $false
    try { $null = & $Call } catch {
        if ($_.Exception.Message -notlike $Expected) { throw }
        $blocked = $true
    }
    Assert-Entry $blocked $Case
}
function Read-Healthy { [IO.File]::ReadAllText($historyPath) | ConvertFrom-Json }
function Measure-RunBytes { [long]((Get-ChildItem $runtime -Filter '*.jar' | Measure-Object Length -Sum).Sum) }
function Read-JavaWrite {
    $rows = [IO.File]::ReadAllText($stateFile) | ConvertFrom-Json
    ($rows | Where-Object name -eq 'java').packageWrite
}
function Read-EntryJava { & $entryPoint Status | Where-Object Service -eq 'java' }
$null = & $entryPoint Build -BackendOnly
Assert-Entry ($sim.builds -eq 1 -and $sim.lockSeen) 'backend packaging holds launch lock'
Write-JarFixture A
$null = & $entryPoint Start
$a = (Read-Healthy).current
$live = Read-EntryJava
$firstBytes = Measure-RunBytes
$initialWrite = Read-JavaWrite
Assert-Entry ($initialWrite.publishedBytes -eq $firstBytes -and $initialWrite.stagedBytes -eq $firstBytes) 'stage becomes final jar, no second full copy'
Assert-Entry ($live.Healthy -and $live.RuntimeJar -eq "fund-core-sha256-$a.jar" -and
    $firstBytes -eq (Get-Item $buildPath).Length -and $a -eq (Get-FileHash $buildPath).Hash) 'start binds actual jar and health'
$firstId = $sim.sockets[8080]
$null = & $entryPoint Start
Assert-Entry ($firstId -eq $sim.sockets[8080] -and $sim.stopped.Count -eq 0) 'repeated Start does not replace a healthy process'
$null = & $entryPoint Restart
$repeatBytes = (Measure-RunBytes) - $firstBytes
$repeatWrite = Read-JavaWrite
Assert-Entry ($repeatWrite.publishedBytes -eq 0 -and $repeatWrite.stagedBytes -eq 0) 'same restart writes no staging jar'
Assert-Entry ($repeatBytes -eq 0 -and $firstId -ne $sim.sockets[8080] -and $sim.waits -eq 3 -and
    (Read-Healthy).current -eq $a -and $null -eq (Read-Healthy).previous) 'same build restart waits for old processes and reuses jar'
$stopsBeforeBadBuild = $sim.stopped.Count
Write-JarFixture A -Incomplete
Assert-EntryBlocked { & $entryPoint Restart } '*缺少启动项*' 'incomplete build cannot be activated'
Assert-Entry ($sim.stopped.Count -eq $stopsBeforeBadBuild -and (Measure-RunBytes) -eq $firstBytes -and
    (Read-EntryJava).Healthy) 'unfinished archive rejected before publication or stop'
Write-JarFixture B
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Reuse } '*Restart*' 'explicit mode never silently uses different running build'
Assert-Entry ((Measure-RunBytes) -eq $firstBytes) 'mode check cannot publish'
$oldJar = Join-Path $runtime $live.RuntimeJar
$lease = [IO.File]::OpenRead($oldJar)
try { $null = & $entryPoint Restart } finally { $lease.Dispose() }
$b = (Read-Healthy).current
$newBytes = (Measure-RunBytes) - $firstBytes
Assert-Entry ($b -ne $a -and (Read-Healthy).previous -eq $a -and (Get-FileHash $oldJar).Hash -eq $a -and
    $newBytes -eq (Get-Item $buildPath).Length) 'version B keeps running version A intact'
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Previous } '*Restart*' 'Start cannot claim a rollback'
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Legacy } '*Restart*' 'explicit timestamp mode cannot silently reuse managed jar'
$before = $sim.stopped.Count
$exclusive = [IO.File]::Open($oldJar,'Open','Read','None')
try {
    $busy = $false
    try { $null = & $entryPoint Restart -JavaPackageMode Previous } catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
        $busy = $true
    }
    Assert-Entry ($busy -and $sim.stopped.Count -eq $before -and (Read-EntryJava).Healthy) 'locked rollback target fails before stopping'
} finally { $exclusive.Dispose() }
$null = & $entryPoint Restart -JavaPackageMode Previous
Assert-Entry ((Read-Healthy).current -eq $a -and (Read-Healthy).previous -eq $b -and
    (Read-EntryJava).RuntimeJar -eq $live.RuntimeJar) 'Previous rolls back to verified A'
$null = & $entryPoint Restart -JavaPackageMode Previous
Assert-Entry ((Read-Healthy).current -eq $b -and (Read-Healthy).previous -eq $a -and
    (Measure-RunBytes) -eq $firstBytes+$newBytes) 'reverse switch B adds zero bytes'
$untouched = @($sim.sockets[8000],$sim.sockets[5173])
$beforeJavaOnly = $sim.stopped.Count
Assert-EntryBlocked { & $entryPoint Stop -JavaOnly } '*JavaOnly*' 'single Java mode cannot stop other services'
Assert-EntryBlocked { & $entryPoint Restart -JavaOnly -JavaPackageMode Legacy } '*JavaOnly*' 'single Java requires managed package'
$sim.sockets[8000] = 990000
Assert-EntryBlocked { & $entryPoint Restart -JavaOnly -JavaPackageMode Previous } '*JavaOnly*' 'unowned Python blocks single switch'
$sim.sockets[8000] = $untouched[0]
Assert-Entry ($sim.stopped.Count -eq $beforeJavaOnly) 'failed preflight did not stop a service'
foreach ($expected in @($a,$b)) {
    $javaPid = $sim.sockets[8080]
    $null = & $entryPoint Restart -JavaOnly -JavaPackageMode Previous
    $complete = @(& $entryPoint Status | Where-Object { $_.Healthy -and $_.Running })
    Assert-Entry ($complete.Count -eq 3 -and $sim.sockets[8000] -eq $untouched[0] -and
        $sim.sockets[5173] -eq $untouched[1] -and $sim.sockets[8080] -ne $javaPid -and
        (Read-Healthy).current -eq $expected) 'isolated Java switch keeps both other listeners'
}
Assert-Entry ($sim.stopped.Count -eq $beforeJavaOnly+2 -and (Measure-RunBytes) -eq $firstBytes+$newBytes) 'two single Java switches touched only Java'
$beforePythonOnly = $sim.stopped.Count
$keepJava = $sim.sockets[8080]
$keepVue = $sim.sockets[5173]
$beforePythonHistory = (Get-FileHash $historyPath).Hash
Assert-EntryBlocked { & $entryPoint Stop -PythonOnly } '*PythonOnly*' 'Python only cannot stop other services'
Assert-EntryBlocked { & $entryPoint Restart -PythonOnly -JavaOnly } '*PythonOnly*' 'only one single service allowed'
Assert-EntryBlocked { & $entryPoint Restart -PythonOnly -JavaPackageMode Current } '*PythonOnly*' 'cannot select a jar when replacing Python'
foreach ($fault in @('pythonBusy','pythonConnection','lateConnection','batchCommand','down')) {
    $sim.fault=$fault
    Assert-EntryBlocked { & $entryPoint Restart -PythonOnly } '*PythonOnly*' "Python preflight blocks $fault"
}
$sim.fault=''
$originalPython=$sim.processes[$sim.sockets[8000]]
$originalCommand=$originalPython.CommandLine
$originalPython.CommandLine=$originalCommand.Replace('uvicorn','other')
Assert-EntryBlocked { & $entryPoint Restart -PythonOnly } '*PythonOnly*' 'cannot stop an unexpected Python command'
$originalPython.CommandLine=$originalCommand
Assert-Entry ($sim.stopped.Count -eq $beforePythonOnly) 'all failed preflights preserved running services'
Write-JarFixture A -Incomplete
$null = & $entryPoint Restart -PythonOnly
Assert-Entry ($sim.stopped.Count -eq $beforePythonOnly+1 -and $sim.stopped[-1] -eq $originalPython.Id -and
    $sim.sockets[8000] -ne $originalPython.Id -and $sim.sockets[8080] -eq $keepJava -and $sim.sockets[5173] -eq $keepVue -and
    (Get-FileHash $historyPath).Hash -eq $beforePythonHistory -and (Measure-RunBytes) -eq $firstBytes+$newBytes -and
    @(& $entryPoint Status | Where-Object { $_.Healthy -and $_.Running }).Count -eq 3) 'Python restart leaves Java, Vue, jars and release history unchanged'
$sim.fault='pythonDrift'
Assert-EntryBlocked { & $entryPoint Restart -PythonOnly } '*版本不符*' 'health alone cannot confirm a mismatched Python release'
$sim.fault=''
Write-JarFixture B 2021
$null = & $entryPoint Restart
$c = (Read-Healthy).current
Assert-Entry ($c -ne $b -and (Read-Healthy).previous -eq $b -and
    (Get-ChildItem $runtime -Filter '*.jar').Count -eq 3) 'archive timestamp alone changes full digest and is not merged'
$historyHash = (Get-FileHash $historyPath).Hash
$sim.fault = 'takeover'
$oldPid = $sim.sockets[8080]
$badStatus = Read-EntryJava
Assert-Entry (!$badStatus.Healthy -and !$badStatus.Running) 'Status rejects port takeover after HTTP response'
$sim.fault = ''
Assert-EntryBlocked { & $entryPoint Restart } '*归属不符*' 'foreign port blocks restart before stop'
$sim.sockets[8080] = $oldPid
foreach ($fault in @('down','wrongJar','takeover','recycled')) {
    $sim.fault = $fault
    $expected = switch ($fault) {
        'down' {'*健康检查未通过*'}
        'wrongJar' {'*启动进程与所选运行包不符*'}
        default {'*健康检查期间监听进程已变更*'}
    }
    Assert-EntryBlocked { & $entryPoint Restart -JavaPackageMode Previous } $expected "failed restart blocked ($fault)"
    Assert-Entry ((Get-FileHash $historyPath).Hash -eq $historyHash -and $sim.stopped -contains $sim.next -and
        $sim.stopped -notcontains 990000) "only new Java stopped and history intact ($fault)"
    if ($fault -eq 'takeover') { $sim.sockets.Remove(8080) }
    $sim.fault = ''
    $null = & $entryPoint Start -JavaPackageMode Current
}
Write-JarFixture A
Assert-Entry ((Get-FileHash $buildPath).Hash -eq $a) 'comparison uses identical final archive bytes'
$beforeLegacy = Measure-RunBytes
$null = & $entryPoint Restart -JavaPackageMode Legacy
$legacyFirst = (Measure-RunBytes) - $beforeLegacy
$null = & $entryPoint Restart -JavaPackageMode Legacy
$legacyRepeat = (Measure-RunBytes) - $beforeLegacy - $legacyFirst
$legacyWrite = Read-JavaWrite
$legacy = Read-EntryJava
Assert-Entry ($legacyFirst -eq $firstBytes -and $legacyRepeat -eq $firstBytes -and
    $legacyWrite.publishedBytes -eq $legacyRepeat -and $legacyWrite.stagedBytes -eq 0) 'timestamp mode duplicates full package on repeated launch'
Assert-Entry ($legacy.Healthy -and $legacy.RuntimeJar -match '^fund-core-\d{8}-\d{6}-\d{3}\.jar$' -and
    (Get-FileHash $historyPath).Hash -eq $historyHash) 'legacy path keeps managed history unchanged'
$null = & $entryPoint Start -JavaPackageMode Legacy
Write-JarFixture B
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Legacy } '*Restart*' 'explicit legacy mode also compares build bytes'
# 旧记录没有包名且 parent 可以已退出，仍须按真实 listener 核对。
$oldState = @([IO.File]::ReadAllText($stateFile) | ConvertFrom-Json | ForEach-Object { $_ })
$javaRow = $oldState | Where-Object name -eq 'java'
$javaRow.psobject.Properties.Remove('runtimeJar')
$javaRow.listener.psobject.Properties.Remove('runtimeJar')
$javaRow.parent = $null
[IO.File]::WriteAllText($stateFile, (ConvertTo-Json -InputObject $oldState -Depth 6))
Assert-Entry ((Read-EntryJava).RuntimeJar -eq $legacy.RuntimeJar) 'pre-migration state reads jar from actual listener'
$null = & $entryPoint Restart -JavaPackageMode Current
Assert-Entry ((Read-EntryJava).RuntimeJar -eq "fund-core-sha256-$c.jar") 'Current returns from Legacy'
$sim.fault='stuck'
Assert-EntryBlocked { & $entryPoint Restart } '*仍被占用*' 'stale port cannot be reported as a successful restart'
Assert-Entry ((Get-FileHash $historyPath).Hash -eq $historyHash -and [IO.Directory]::GetFiles($runtime,'*.tmp').Count -eq 0) 'no false confirmation or extra transfer file'
$sim.sockets.Clear()
$sim.fault = 'stateBusy'
$blocked = $false
try { $null = & $entryPoint Start -JavaPackageMode Previous } catch {
    if (!$sim.heldState -or ($_.Exception.GetBaseException().HResult -band 65535) -notin @(5,32)) { throw }
    $blocked = $true
} finally { if ($sim.heldState) { $sim.heldState.Dispose() } }
Assert-Entry ($blocked -and $sim.stopped -contains $sim.next -and !$sim.sockets.ContainsKey(8080) -and
    (Get-FileHash $historyPath).Hash -eq $historyHash) 'state write conflict stops new Java and preserves history'
$sim.fault = ''
$null = & $entryPoint Start -JavaPackageMode Current
Assert-Entry ((Read-EntryJava).Healthy -and (Read-Healthy).current -eq $c) 'state remains readable after failed atomic replacement'
$sim.logon = [datetime]::UtcNow.AddHours(-2)
$null = & $entryPoint Stop
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Current -Recovery } '*手动停止*' 'manual stop survives automatic recovery'
Assert-EntryBlocked { & $entryPoint Start -JavaPackageMode Previous -Recovery } '*Current*' 'recovery cannot change release'
$sim.logon = $sim.logon.AddHours(1)
$sim.cold = $true
$null = & $entryPoint Start -JavaPackageMode Current -Recovery
Assert-Entry (!$sim.cold -and (Read-EntryJava).Healthy -and (Read-Healthy).current -eq $c) 'new login and delayed process identity recover the healthy release'
$report = [ordered]@{fixture=$fixture;engine=$PSVersionTable.PSVersion.ToString();passed=$cases.Count;cases=$cases
    firstBytes=$firstBytes;repeatBytes=$repeatBytes;differentBytes=$newBytes;runtimeBytes=(Measure-RunBytes)
    managedCount=[IO.Directory]::GetFiles($runtime,'fund-core-sha256-*.jar').Count
    legacyCount=[IO.Directory]::GetFiles($runtime,'fund-core-2*.jar').Count; legacyFirst=$legacyFirst; legacyRepeat=$legacyRepeat
    firstStagedBytes=$initialWrite.stagedBytes;repeatStagedBytes=$repeatWrite.stagedBytes;sampleSha256=$a
    realJavaStarted=$false;realBuild=$false;realContainersAccessed=$false}
$json = ConvertTo-Json -InputObject $report
[IO.File]::WriteAllText((Join-Path $fixture 't05-entry.json'), $json)
$json
