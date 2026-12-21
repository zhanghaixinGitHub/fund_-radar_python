# 原生Stop回调：先使用D盘环境，再把完整事件通过标准输入交给验收器。
param([Parameter(Mandatory=$true)][string]$ThreadId)
$ErrorActionPreference = 'Stop'
$applies = $false
$deadline = $null
try {
    # Codex按UTF-8发送事件，Windows默认输入代码页可能把中文误解成JSON控制字符。
    [Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $eventJson = [Console]::In.ReadToEnd()
    $eventData = ConvertFrom-Json -InputObject $eventJson
    # 旧总任务只处理指定会话。其他任务即使在 Python 启动失败时也不受影响。
    if ($eventData.hook_event_name -ne 'Stop' -or $eventData.session_id -cne $ThreadId) {
        [Console]::Out.WriteLine('{}')
        return
    }
    $applies = $true
    $ticketPath = Join-Path $PSScriptRoot '03-python/.local-runs/daily-recovery/armed.json'
    $ticket = (Get-Content -LiteralPath $ticketPath -Raw -Encoding UTF8 | ConvertFrom-Json).payload
    if ($ticket.thread_id -cne $ThreadId) { throw '总任务票据与会话不符' }
    if ($ticket.enabled -eq $false) {
        [Console]::Out.WriteLine('{}')
        return
    }
    if ($ticket.enabled -ne $true -or !$ticket.armed_at) { throw '总任务票据不完整' }
    $deadline = ([datetimeoffset]$ticket.armed_at).AddMinutes(300)
    if ($ticket.identity.window.deadline_at) {
        $windowEnd = [datetimeoffset]$ticket.identity.window.deadline_at
        if ($windowEnd -lt $deadline) { $deadline = $windowEnd }
    }
    . (Join-Path $PSScriptRoot 'dev-env.ps1')
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    Push-Location (Join-Path $PSScriptRoot '03-python')
    try {
        $output = $eventJson | & (Join-Path $PSScriptRoot '03-python/.venv/Scripts/python.exe') -B -m app.commands.fund_daily_gate --action hook --thread-id $ThreadId
        if ($LASTEXITCODE -ne 0) { throw '结束检查进程未正常返回' }
        $reply = ($output -join [Environment]::NewLine).Trim()
        if (!$reply.StartsWith('{') -or !(Test-Json -Json $reply)) { throw '结束检查响应异常' }
        $decision = ConvertFrom-Json -InputObject $reply
        if ($reply -notmatch '^\{\s*\}$' -and $decision.decision -cne 'block' -and $decision.continue -ne $false) {
            throw '结束检查响应缺少有效决定'
        }
        if ($reply -match '^\{\s*\}$') {
            $closed = (Get-Content -LiteralPath $ticketPath -Raw -Encoding UTF8 | ConvertFrom-Json).payload
            if ($closed.thread_id -cne $ThreadId -or $closed.enabled -ne $false -or
                !$closed.accepted_at) { throw '总任务结束检查没有关闭原票据' }
        }
        [Console]::Out.WriteLine($reply)
    } finally { Pop-Location }
} catch {
    # 返回有效Stop JSON，禁止因脚本异常被Codex默认为可结束；不输出环境和错误正文。
    if (!$applies) {
        [Console]::Out.WriteLine('{"systemMessage":"总任务结束事件身份异常，未登记验收。"}')
    } elseif ($_.Exception -is [System.IO.IOException] -or !$deadline -or [datetimeoffset]::Now -ge $deadline) {
        [Console]::Out.WriteLine('{"continue":false,"stopReason":"总任务结束检查异常，时限已到或原票据不可核查，未验收。"}')
    } else {
        [Console]::Out.WriteLine('{"decision":"block","reason":"每日总指挥结束检查入口异常，请核查D盘环境与检查器并在原时限内续办，不能登记完成。"}')
    }
}
