# Read one JSON line from the same 008888 scheduled conversation. No arbitrary paths or reruns.
param([ValidateSet('008888')][string]$FundCode)
$ErrorActionPreference = 'Stop'
if ($FundCode -ne '008888') { throw 'JOINT_FUND_CODE' }
$answer = @($input)
if ($answer.Count -ne 1 -or ([string]$answer[0]).Length -gt 27000) { throw 'JOINT_ANSWER_SIZE' }
$pythonRoot = Join-Path $PSScriptRoot '03-python'
$pythonExe = Join-Path $pythonRoot '.venv\Scripts\python.exe'
$encoding = [Console]::OutputEncoding
$saveOutput = $OutputEncoding
Push-Location $pythonRoot
try {
    . (Join-Path $PSScriptRoot 'dev-env.ps1')
    $OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    [string]$answer[0] | & $pythonExe -B -m app.commands.fund_daily_joint --action submit --fund-code $FundCode
    if ($LASTEXITCODE -ne 0) { exit 2 }
} finally {
    $OutputEncoding = $saveOutput
    [Console]::OutputEncoding = $encoding
    Pop-Location
}
