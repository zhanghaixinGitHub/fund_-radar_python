# 仅由统一入口或隔离测试加载。启动锁覆盖选包、进程登记和健康检查，锁文件保留，退出即释放。
function Get-WorkspaceLogonStamp {
    # Windows 快速启动可能跨多天保留内核启动时间。人工停机只在当前交互会话有效。
    $number = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $login = @(Get-CimInstance Win32_Process -Filter "Name='winlogon.exe' and SessionId=$number" -ErrorAction Stop)
    if ($number -le 0 -or $login.Count -ne 1 -or !$login[0].CreationDate) { throw '无法核实当前登录会话。' }
    return [DateTimeOffset]::new($login[0].CreationDate).ToUnixTimeSeconds()
}

function Enter-WorkspaceLaunchLock([string]$Runtime, [int]$TimeoutMs = 30000) {
    $path = Join-Path $Runtime 'workspace-launch.lock'
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try { return [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            # 只等待 Windows 的文件共享冲突。磁盘等其他错误立即上报。
            if (($_.Exception.GetBaseException().HResult -band 65535) -ne 32 -or $timer.ElapsedMilliseconds -ge $TimeoutMs) { throw }
            Start-Sleep -Milliseconds 80
        }
    }
}

# 进程表与健康记录都在各自目录原子替换。旧记录存在时不先清空，失败保留现场。
function Write-WorkspaceJson([string]$Path, $Value) {
    $json = ConvertTo-Json -InputObject $Value -Depth 6 -Compress
    $stage = $Path + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    $bytes = [Text.Encoding]::UTF8.GetBytes($json)
    $writer = [IO.File]::Open($stage, 'CreateNew', 'Write', 'None')
    try {
        $writer.Write($bytes, 0, $bytes.Length)
        $writer.Flush($true)
    } finally { $writer.Dispose() }
    if ([IO.File]::ReadAllText($stage) -cne $json) { throw '工作区临时记录读回不符。' }
    if ([IO.File]::Exists($Path)) {
        if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) { throw '工作区记录路径不可重定向。' }
        [IO.File]::Replace($stage, $Path, [NullString]::Value)
    } else {
        [IO.File]::Move($stage, $Path)
    }
    if ([IO.File]::ReadAllText($Path) -cne $json) { throw '工作区记录发布后读回不符。' }
}

function Read-JavaRuntimeHistory([string]$Path) {
    if (![IO.File]::Exists($Path)) {
        if ([IO.Directory]::Exists($Path)) { throw 'Java 健康版本记录路径被目录占用。' }
        return $null
    }
    if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Java 健康版本记录路径不可重定向。' }
    $raw = [IO.File]::ReadAllText($Path)
    if ($raw -notmatch '^\s*\{') { throw 'Java 健康版本记录应为单个对象。' }
    $record = ConvertFrom-Json -InputObject $raw
    foreach ($key in @('current','previous')) {
        $value = $record.$key
        if ($key -eq 'previous' -and $null -eq $value) { continue }
        if ($value -isnot [string] -or $value -cnotmatch '\A[0-9a-f]{64}\z') {
            throw 'Java 健康版本记录损坏，已停止选包。'
        }
    }
    if ($record.current -eq $record.previous) { throw 'Java 健康版和回切版不能相同。' }
    return $record
}

# 停机前检查回切候选。缺失或损坏的版本不再登记。独占冲突及磁盘错误直接拦截本次切换。
function Open-JavaFallback($History, [string]$Directory, [string]$Selected) {
    if ($Selected -eq $History.current) { return $null }
    foreach ($digest in @($History.current, $History.previous)) {
        if (!$digest -or $digest -eq $Selected) { continue }
        $path = Join-Path $Directory "fund-core-sha256-$digest.jar"
        try { $attributes = [IO.File]::GetAttributes($path) }
        catch [IO.FileNotFoundException] { continue }
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Java 回切包路径不可重定向。' }
        $reader = [IO.File]::OpenRead($path)
        try {
            if ((Get-FileHash -InputStream $reader -Algorithm SHA256).Hash -eq $digest) {
                $item = [pscustomobject]@{ Digest=$digest; Reader=$reader }
                $reader = $null
                return $item
            }
        } finally { if ($reader) { $reader.Dispose() } }
    }
    return $null
}

function Close-JavaRuntimePackage($Package) {
    if ($Package.Fallback) { $Package.Fallback.Reader.Dispose() }
    if ($Package) { $Package.Reader.Dispose() }
}

# Maven 失败后可能留下普通 JAR。仅检查启动清单和入口是否存在，不能代替启动后的健康检查。
function Assert-JavaBootArchive([IO.FileStream]$Reader) {
    Add-Type -AssemblyName System.IO.Compression
    $Reader.Position = 0
    $archive = [IO.Compression.ZipArchive]::new($Reader, [IO.Compression.ZipArchiveMode]::Read, $true)
    try {
        $manifest = $archive.GetEntry('META-INF/MANIFEST.MF')
        if (!$manifest) { throw 'Java 包缺少启动清单。' }
        $text = [IO.StreamReader]::new($manifest.Open())
        try { $body = $text.ReadToEnd() -replace '\r?\n ', '' } finally { $text.Dispose() }
        foreach ($key in @('Main-Class','Start-Class')) {
            if ($body -cnotmatch "(?m)^$($key): ([\w.$]+)\r?$") { throw "Java 包缺少启动项 $key。" }
            $path = $Matches[1].Replace('.', '/') + '.class'
            if ($key -eq 'Start-Class') { $path = 'BOOT-INF/classes/' + $path }
            if (!$archive.GetEntry($path)) { throw "Java 包缺少启动类 $key。" }
        }
    } finally {
        $archive.Dispose()
        $Reader.Position = 0
    }
}

function Open-JavaRuntimePackage {
    param([IO.FileStream]$Lock, [string]$BuildPath,
        [ValidateSet('Reuse','Current','Previous')][string]$Mode = 'Reuse', [switch]$ExistingOnly, [switch]$VerifyBoot)
    if (!$Lock.CanWrite) { throw '未持有启动锁。' }
    $directory = [IO.Path]::GetDirectoryName($Lock.Name)
    $historyPath = Join-Path $directory 'java-healthy.json'
    $history = Read-JavaRuntimeHistory $historyPath
    $source = $null
    $reader = $null
    $published = $false
    $stagedBytes = 0L
    try {
        if ($Mode -eq 'Reuse') {
            # 同一个只读句柄贯穿摘要和复制，阻止构建工具在两者之间替换源文件。
            $source = [IO.File]::OpenRead($BuildPath)
            if (!$source.Length) { throw 'Java 构建产物为空。' }
            if ($VerifyBoot) { Assert-JavaBootArchive $source }
            $digest = (Get-FileHash -InputStream $source -Algorithm SHA256).Hash.ToLowerInvariant()
        } else {
            $digest = $history.$Mode
            if (!$digest) { throw "未登记可回切的 Java 健康版本 ($Mode)。" }
        }
        $path = Join-Path $directory "fund-core-sha256-$digest.jar"
        if (![IO.File]::Exists($path)) {
            if (!$source) { throw '回切包缺失，已停止启动。' }
            if ($ExistingOnly) { throw '指定构建没有已发布的运行包，请使用 Restart 切换。' }
            $stage = Join-Path $directory ("java-" + [guid]::NewGuid().ToString('N') + '.tmp')
            $writer = [IO.File]::Open($stage, 'CreateNew', 'Write', 'None')
            try {
                $source.Position = 0
                $source.CopyTo($writer)
                $writer.Flush($true)
                $stagedBytes = $writer.Length
            } finally { $writer.Dispose() }
            if ((Get-FileHash -LiteralPath $stage -Algorithm SHA256).Hash -ne $digest) {
                throw 'Java 临时副本校验失败，保留现场。'
            }
            # 同目录原子发布，目标存在即失败，绝不覆盖在用包。
            [IO.File]::Move($stage, $path)
            $published = $true
        }
        if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Java 运行包路径不可重定向。' }
        $reader = [IO.File]::OpenRead($path)
        if ($VerifyBoot -and !$source) { Assert-JavaBootArchive $reader }
        if ((Get-FileHash -InputStream $reader -Algorithm SHA256).Hash -ne $digest) {
            throw 'Java 运行包内容与摘要不符，保留原包并停止启动。'
        }
        $package = [pscustomobject]@{ Path=$path; Digest=$digest; Published=$published; Reader=$reader
            PublishedBytes=if ($published) { $reader.Length } else { 0L }
            StagedBytes=$stagedBytes
            Lock=$Lock; HistoryPath=$historyPath; History=$history
            Fallback=Open-JavaFallback $history $directory $digest }
        $reader = $null  # 调用方在健康检查结束后释放
        return $package
    } finally {
        if ($reader) { $reader.Dispose() }
        if ($source) { $source.Dispose() }
    }
}

# 仅在 Java 进程归属及健康检查通过后调用。启动失败时 Current 仍为最近一次成功版。
function Confirm-JavaRuntimePackage($Package) {
    if (!$Package.Lock.CanWrite -or !$Package.Reader.CanRead) { throw 'Java 包或启动锁已释放。' }
    $history = Read-JavaRuntimeHistory $Package.HistoryPath
    if ($history.current -ne $Package.History.current -or $history.previous -ne $Package.History.previous) {
        throw '选包后健康版本记录发生变化，已停止登记。'
    }
    if ($Package.Digest -eq $history.current) { return }
    if ($Package.Fallback -and !$Package.Fallback.Reader.CanRead) { throw 'Java 回切包已释放。' }
    Write-WorkspaceJson $Package.HistoryPath ([ordered]@{ current=$Package.Digest; previous=$Package.Fallback.Digest })
}
