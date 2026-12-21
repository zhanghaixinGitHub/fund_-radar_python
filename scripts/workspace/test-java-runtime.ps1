# T05 只使用独立的小样本和内存中的 PowerShell 会话，不调用 dev.ps1、Java 或容器。
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'dev-env.ps1')
$helper = Join-Path $PSScriptRoot 'dev-java-runtime.ps1'
. $helper
if ($env:TEMP -notlike 'D:\*') { throw '测试暂存目录必须位于 D 盘。' }
$fixture = Join-Path $env:TEMP ('java-t05-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($fixture)
$build = Join-Path $fixture 'input.bin'
$history = Join-Path $fixture 'java-healthy.json'
$checks = [Collections.Generic.List[string]]::new()
function Assert-JavaFixture([bool]$Result, [string]$Case) {
    if (!$Result) { throw "T05 failed: $Case" }
    $checks.Add($Case)
}
function Assert-JavaBlocked([scriptblock]$Action, [string]$Reason, [string]$Case) {
    $blocked = $false
    try { $null = & $Action } catch {
        if ($_.Exception.Message -notlike $Reason) { throw }
        $blocked = $true
    }
    Assert-JavaFixture $blocked $Case
}
function Invoke-JavaFixture([string]$Mode = 'Reuse', [switch]$SkipHealth) {
    $lock = Enter-WorkspaceLaunchLock $fixture
    try {
        $package = Open-JavaRuntimePackage $lock $build $Mode
        try {
            if (!$SkipHealth) { Confirm-JavaRuntimePackage $package }
            return $package
        } finally { Close-JavaRuntimePackage $package }
    } finally { $lock.Dispose() }
}
Assert-JavaBlocked { Invoke-JavaFixture Previous } '*未登记*' 'no rollback without health history'
[IO.File]::WriteAllText($build, '')
Assert-JavaBlocked { Invoke-JavaFixture } '*构建产物为空*' 'empty input blocked'
[IO.File]::WriteAllText($build, 'sample-A')
$testLock = Enter-WorkspaceLaunchLock $fixture
try {
    $busy = $false
    try { $extra = Enter-WorkspaceLaunchLock $fixture 0; $extra.Dispose() } catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
        $busy = $true
    }
    Assert-JavaFixture $busy 'lock timeout does not bypass owner'
    Assert-JavaBlocked { Open-JavaRuntimePackage $testLock $build -ExistingOnly } '*Restart*' 'running service check cannot publish'
} finally { $testLock.Dispose() }
$first = Invoke-JavaFixture
$time = [IO.File]::GetLastWriteTimeUtc($first.Path)
$reuse = Invoke-JavaFixture
Assert-JavaFixture ($first.PublishedBytes -eq 8 -and $reuse.PublishedBytes -eq 0) 'same bytes only charged once'
Assert-JavaFixture ($first.Published -and !$reuse.Published -and $reuse.Path -eq $first.Path -and
    [IO.File]::GetLastWriteTimeUtc($first.Path) -eq $time -and [IO.Directory]::GetFiles($fixture,'*.jar').Count -eq 1) 'same content reused'
$inUse = [IO.File]::OpenRead($first.Path)
try {
    $same = Invoke-JavaFixture
    Assert-JavaFixture (!$same.Published -and $same.Path -eq $first.Path) 'read-shared in-use version'
    $sourceTime = [IO.File]::GetLastWriteTimeUtc($build)
    [IO.File]::WriteAllText($build, 'sample-B')
    [IO.File]::SetLastWriteTimeUtc($build, $sourceTime)
    $new = Invoke-JavaFixture -SkipHealth
    Assert-JavaFixture ($new.Published -and $new.Path -ne $first.Path -and [IO.File]::ReadAllText($first.Path) -eq 'sample-A' -and
        [IO.File]::ReadAllText($new.Path) -eq 'sample-B') 'same size and time with changed content'
    Assert-JavaFixture ((Invoke-JavaFixture Current).Path -eq $first.Path) 'failed start retains last healthy'
    $null = Invoke-JavaFixture
    $null = Invoke-JavaFixture
    $old = Invoke-JavaFixture Previous
    Assert-JavaFixture ($old.Path -eq $first.Path -and !$old.Published -and
        (Read-JavaRuntimeHistory $history).previous -eq $new.Digest) 'rollback and switch back'
} finally { $inUse.Dispose() }
$exclusive = [IO.File]::Open($first.Path, 'Open', 'Read', 'None')
try {
    $blocked = $false
    try { $null = Invoke-JavaFixture Current } catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32) { throw }
        $blocked = $true
    }
    Assert-JavaFixture $blocked 'exclusive file lock blocks reuse'
} finally { $exclusive.Dispose() }

# 两个独立会话争用同一把锁并发布同一新版，只有一个获准写完整包。
[IO.File]::WriteAllText($build, 'sample-C')
$workers = @()
$barrier = [Threading.Barrier]::new(2)
try {
    foreach ($index in 1..2) {
        $worker = [PowerShell]::Create()
        [void]$worker.AddScript({
            param($helper,$root,$source,$barrier)
            $ErrorActionPreference = 'Stop'
            . $helper
            if (!$barrier.SignalAndWait(10000)) { throw '并发会话未就绪。' }
            $lock = Enter-WorkspaceLaunchLock $root
            try {
                $item = Open-JavaRuntimePackage $lock $source
                try { Confirm-JavaRuntimePackage $item; $item.Published } finally { Close-JavaRuntimePackage $item }
            } finally { $lock.Dispose() }
        }).AddArgument($helper).AddArgument($fixture).AddArgument($build).AddArgument($barrier)
        $workers += [pscustomobject]@{ Worker=$worker; Handle=$worker.BeginInvoke() }
    }
    $results = @(foreach ($run in $workers) {
        $run.Worker.EndInvoke($run.Handle)
        if ($run.Worker.HadErrors) { throw $run.Worker.Streams.Error[0] }
    })
    Assert-JavaFixture ($results.Count -eq 2 -and ($results -contains $true) -and ($results -contains $false) -and
        [IO.Directory]::GetFiles($fixture,'*.jar').Count -eq 3 -and [IO.Directory]::GetFiles($fixture,'*.tmp').Count -eq 0) 'two concurrent publishers one new package'
} finally {
    foreach ($run in $workers) { $run.Worker.Dispose() }
    $barrier.Dispose()
}
$current = Invoke-JavaFixture Current
[IO.File]::WriteAllText($current.Path, 'tampered')
foreach ($mode in @('Reuse','Current')) {
    $blocked = $false
    try { $null = Invoke-JavaFixture $mode } catch {
        if ($_.Exception.Message -notlike '*运行包内容与摘要不符*') { throw }
        $blocked = $true
    }
    Assert-JavaFixture ($blocked -and [IO.File]::ReadAllText($current.Path) -eq 'tampered') "corrupt package blocked ($mode)"
}
Assert-JavaFixture ((Invoke-JavaFixture Previous).Path -eq $first.Path) 'recover from damaged newer version'
Assert-JavaFixture ($null -eq (Read-JavaRuntimeHistory $history).previous) 'damaged version not re-registered'
Assert-JavaBlocked { Invoke-JavaFixture Previous } '*未登记*' 'cannot switch back to corrupt version'
$saved = [IO.File]::ReadAllText($history)
[IO.File]::WriteAllText($history, "[$saved]")
Assert-JavaBlocked { Invoke-JavaFixture } '*单个对象*' 'array cannot masquerade as history'
[IO.File]::WriteAllText($history, '{"current":"../other"}')
Assert-JavaBlocked { Invoke-JavaFixture Current } '*记录损坏*' 'invalid digest cannot select path'
$missingDigest = '0' * 64
Write-WorkspaceJson $history @{current=$missingDigest;previous=$first.Digest}
Assert-JavaBlocked { Invoke-JavaFixture Current } '*回切包缺失*' 'missing current cannot be launched'
$restored = Invoke-JavaFixture Previous
Assert-JavaFixture ($restored.Digest -eq $first.Digest -and $null -eq (Read-JavaRuntimeHistory $history).previous) 'missing version not re-registered'
$testLock = Enter-WorkspaceLaunchLock $fixture
try {
    [IO.File]::WriteAllText($build, 'sample-B')
    $pending = Open-JavaRuntimePackage $testLock $build
    try {
        Write-WorkspaceJson $history @{current=$new.Digest;previous=$first.Digest}
        Assert-JavaBlocked { Confirm-JavaRuntimePackage $pending } '*记录发生变化*' 'stale health confirmation blocked'
        Assert-JavaFixture ((Read-JavaRuntimeHistory $history).current -eq $new.Digest) 'newer history still readable'
    } finally { Close-JavaRuntimePackage $pending }
    Assert-JavaBlocked { Confirm-JavaRuntimePackage $pending } '*已释放*' 'released package cannot be confirmed'
    $pending = Open-JavaRuntimePackage $testLock $build
    try {
        $testLock.Dispose()
        Assert-JavaBlocked { Confirm-JavaRuntimePackage $pending } '*已释放*' 'released lock cannot confirm'
    } finally { Close-JavaRuntimePackage $pending }
} finally { $testLock.Dispose() }
Assert-JavaFixture ([IO.Directory]::GetFiles($fixture,'*.tmp').Count -eq 0) 'no transfer files after normal publication'
$report = [ordered]@{ fixture=$fixture; passed=$checks.Count; cases=$checks; bytesPerSample=([IO.FileInfo]$build).Length
    packageCount=[IO.Directory]::GetFiles($fixture,'*.jar').Count; javaStarted=$false
    firstBytes=$first.PublishedBytes; repeatBytes=$reuse.PublishedBytes; differentBytes=$new.PublishedBytes
    concurrentPublishers=@($results | Where-Object { $_ }).Count; engine=$PSVersionTable.PSVersion.ToString() }
$json = ConvertTo-Json -InputObject $report
[IO.File]::WriteAllText((Join-Path $fixture 't05.json'), $json)
$json
