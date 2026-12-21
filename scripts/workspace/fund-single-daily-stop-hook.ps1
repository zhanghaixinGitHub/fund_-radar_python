param([Parameter(Mandatory=$true)][ValidatePattern('^[0-9]{6}$')][string]$FundCode)

$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$applies = $false
$knownOther = $false
$deadline = $null
$timer = [Diagnostics.Stopwatch]::StartNew()
$invocation = [guid]::NewGuid().ToString('N')
$tracked = $false
$stage = 'ENTRY'
function Write-CallbackStage([string]$Name) {
    # 只写本次已通过存储检查的回调，避免将对话正文、环境变量或子进程输出落盘。
    $entryPath = Join-Path $gate 'last-hook-invocation.json'
    if (![IO.File]::Exists($entryPath)) { return }
    $entry = ([IO.File]::ReadAllText($entryPath) | ConvertFrom-Json).payload
    if ($entry.invocation_id -cne $invocation -or $entry.session_id -cne $eventData.session_id) { return }
    $sidecar = Join-Path $gate 'last-hook-wrapper.json'
    $temp = "$sidecar.$invocation.tmp"
    $meta = @{ invocation_id=$invocation; stage=$Name; elapsed_ms=$timer.ElapsedMilliseconds
               fund_code=$FundCode; completed_at=[DateTimeOffset]::Now.ToString('o') }
    [IO.File]::WriteAllText($temp, ($meta | ConvertTo-Json -Compress))
    [IO.File]::Move($temp, $sidecar, $true)
}
function Invoke-BoundedGate {
    $config = [Diagnostics.ProcessStartInfo]::new()
    $config.FileName = Join-Path $pythonRoot '.venv/Scripts/python.exe'
    $config.WorkingDirectory = $pythonRoot
    $config.UseShellExecute = $false
    $config.CreateNoWindow = $true
    $config.WindowStyle = 'Hidden'
    foreach ($arg in @('-B','-m','app.commands.fund_daily_gate','--action','hook','--fund-code',$FundCode)) {
        $config.ArgumentList.Add($arg)
    }
    $config.Environment['FUND_DAILY_CALLBACK_ID'] = $invocation
    $config.Environment['FUND_DAILY_CALLBACK_UNTIL'] = [string]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() + 42000 - $timer.ElapsedMilliseconds)
    $config.RedirectStandardInput = $config.RedirectStandardOutput = $config.RedirectStandardError = $true
    $config.StandardInputEncoding = $config.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $child = [Diagnostics.Process]::Start($config)
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        $child.StandardInput.WriteLine(($eventData | Select-Object hook_event_name,session_id,turn_id,stop_hook_active | ConvertTo-Json -Compress))
        $child.StandardInput.Close()
        if (!$child.WaitForExit([int][Math]::Max(0L, 50000L - $timer.ElapsedMilliseconds))) {
            $child.Kill($true)
            [void]$child.WaitForExit(1500)
            throw [TimeoutException]::new('结束检查达到内部时限')
        }
        if ($child.ExitCode -ne 0 -or !$stdout.Wait(1000) -or !$stderr.Wait(1000)) { throw '子进程未正确返回' }
        return $stdout.Result.Trim()
    } finally { $child.Dispose() }
}
try {
    $eventJson = [Console]::In.ReadToEnd()
    $eventData = ConvertFrom-Json -InputObject $eventJson
    if ($eventData.hook_event_name -ne 'Stop' -or !$eventData.session_id) {
        [Console]::Out.WriteLine('{}')
        return
    }
    $gate = Join-Path $PSScriptRoot "03-python/.local-runs/daily-recovery/funds/$FundCode"
    $ticketPath = Join-Path $gate 'armed.json'
    $markerPath = Join-Path $gate 'active-session.json'
    $marker = $null
    $markerError = $false
    try {
        if (Test-Path -LiteralPath $markerPath -PathType Leaf) {
            $marker = (Get-Content -LiteralPath $markerPath -Raw -Encoding UTF8 | ConvertFrom-Json).payload
            if (!$marker.thread_id -or $marker.fund_code -cne $FundCode -or $marker.enabled -isnot [bool]) {
                throw '会话标记身份缺失'
            }
            $knownOther = $marker.thread_id -cne $eventData.session_id
            $applies = $marker.enabled -eq $true -and $marker.thread_id -ceq $eventData.session_id
            if ($applies) { $deadline = [datetimeoffset]$marker.deadline_at }
        }
    } catch { $markerError = $true }
    # 主票据与会话标记分开保存。旧票据没有标记时仍能按原会话验收。
    if (Test-Path -LiteralPath $ticketPath -PathType Leaf) {
        $ticket = (Get-Content -LiteralPath $ticketPath -Raw -Encoding UTF8 | ConvertFrom-Json).payload
        if (!$ticket.thread_id -or $ticket.fund_code -cne $FundCode -or $ticket.enabled -isnot [bool]) {
            if ($ticket.thread_id -ceq $eventData.session_id) { $applies = $true }
            throw '单基金票据身份缺失'
        }
        $matched = $ticket.enabled -eq $true -and $ticket.thread_id -ceq $eventData.session_id
        if ($applies -and !$matched) { throw '会话标记与原票据不符' }
        $applies = $matched
        if ($applies -and $ticket.armed_at) {
            $deadline = ([datetimeoffset]$ticket.armed_at).AddMinutes(120)
            if ($ticket.identity.window.deadline_at) {
                $windowEnd = [datetimeoffset]$ticket.identity.window.deadline_at
                if ($windowEnd -lt $deadline) { $deadline = $windowEnd }
            }
        }
    } elseif ($applies -or $markerError) { throw '本轮票据无法核对' }
    if (-not $applies) {
        [Console]::Out.WriteLine('{}')
        return
    }
    . (Join-Path $PSScriptRoot 'dev-env.ps1')
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $pythonRoot = Join-Path $PSScriptRoot '03-python'
    Push-Location $pythonRoot
    try {
        $tracked = $ticket.stop_protocol -ceq 'R05_V1'
        if ($tracked) {
            $stage = 'CHILD_EXIT'
            $reply = Invoke-BoundedGate
            $stage = 'INVALID_RESPONSE'
        } else {
            $output = $eventJson | & (Join-Path $pythonRoot '.venv/Scripts/python.exe') -B -m app.commands.fund_daily_gate --action hook --fund-code $FundCode
            if ($LASTEXITCODE -ne 0) { throw '结束检查进程未正常返回' }
            $reply = ($output -join [Environment]::NewLine).Trim()
        }
        if (!$reply.StartsWith('{') -or !(Test-Json -Json $reply)) { throw '结束检查响应异常' }
        $decision = ConvertFrom-Json -InputObject $reply
        if ($reply -notmatch '^\{\s*\}$' -and $decision.decision -cne 'block' -and $decision.continue -ne $false) {
            throw '结束检查响应缺少有效决定'
        }
        if ($reply -match '^\{\s*\}$') {
            $closed = (Get-Content -LiteralPath $ticketPath -Raw -Encoding UTF8 | ConvertFrom-Json).payload
            if ($closed.thread_id -cne $eventData.session_id -or $closed.enabled -ne $false -or
                !($closed.accepted_at -or $closed.skipped_at)) { throw '结束检查没有关闭原票据' }
        }
        if ($tracked -and $reply -match '^\{\s*\}$') {
            $check = ([IO.File]::ReadAllText((Join-Path $gate 'last-stop-check.json')) | ConvertFrom-Json).payload
            $response = ([IO.File]::ReadAllText((Join-Path $gate 'last-hook-response.json')) | ConvertFrom-Json).payload
            if ($check.invocation_id -cne $invocation -or $response.invocation_id -cne $invocation -or
                $check.turn_id -cne $eventData.turn_id -or $check.thread_id -cne $eventData.session_id -or
                $closed.fund_code -cne $FundCode -or $closed.armed_at -ne $ticket.armed_at -or
                $closed.run_dir -cne $ticket.run_dir -or $response.status -cne $check.status -or
                !(($check.status -ceq 'ACCEPTED' -and $check.accepted -eq $true -and $closed.accepted_at -eq $check.checked_at) -or
                  ($check.status -ceq 'SKIPPED_NO_POSITIVE_POSITION' -and $check.skipped -eq $true -and $closed.skipped_at -eq $check.checked_at))) {
                throw '本轮检查、关闭和返回记录不一致'
            }
        }
        if ($tracked -and $decision.stopReason -notmatch '存储|读写异常') { Write-CallbackStage 'RESPONSE_VALIDATED' }
        [Console]::Out.WriteLine($reply)
    } finally { Pop-Location }
} catch {
    $failure = $_.Exception
    if ($tracked -and $failure -isnot [IO.IOException]) {
        if ($failure -is [TimeoutException]) { $stage = 'CHILD_TIMEOUT' }
        try { Write-CallbackStage $stage } catch { $failure = $_.Exception }
    }
    if ($tracked -and $stage -eq 'CHILD_TIMEOUT') {
        [Console]::Out.WriteLine('{"continue":false,"stopReason":"结束检查在内部时限内未返回，本轮未通过，保留原待办。"}')
    } elseif (!$applies -and $knownOther) {
        [Console]::Out.WriteLine('{}')
    } elseif (!$applies) {
        # 不能把身份未知的异常发给其他会话续办，但必须报告异常，不能静默通过。
        [Console]::Out.WriteLine('{"systemMessage":"单基金结束检查无法核对会话身份，未登记验收。请核查原票据。"}')
    } elseif ($failure -is [System.IO.IOException] -or !$deadline -or [datetimeoffset]::Now -ge $deadline) {
        [Console]::Out.WriteLine('{"continue":false,"stopReason":"结束检查失败，已到期、无法确认时限或存储异常。保留原待办，本轮未验收。"}')
    } else {
        [Console]::Out.WriteLine('{"decision":"block","reason":"本轮单基金结束检查失败，尚未验收。请在原时限内检查原票据和执行环境，不得重置计时。存储错误立即停写。"}')
    }
}
