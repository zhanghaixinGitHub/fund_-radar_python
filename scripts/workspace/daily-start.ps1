# Short start for a dispatched Codex fund task. All decisions remain with the original gate.
param([Parameter(Mandatory)][ValidateSet('002112','008888','017437')][string]$FundCode)

$ErrorActionPreference = 'Stop'
$pythonRoot = Join-Path $PSScriptRoot '03-python'
$pythonExe = Join-Path $pythonRoot '.venv\Scripts\python.exe'
$workspaceEntry = Join-Path $PSScriptRoot 'dev.ps1'

function Invoke-FundLaunchStep {
    param([string]$Step, [string[]]$Parameters)
    $script:stage = $Step
    $script:diagnostic = @{}
    if ($Step -eq 'arm') {
        $lines = & $workspaceEntry DailyArm -FundCode $FundCode 2>&1
    } else {
        $lines = & $pythonExe -B -m "app.commands.fund_daily_$Step" @Parameters 2>&1
    }
    $rc = $LASTEXITCODE
    $line = $lines | Where-Object { $_ -is [string] -and $_.StartsWith('{') } | Select-Object -Last 1
    if (!$line) {
        $script:diagnostic.exit_code = $rc
        throw 'DAILY_START_NO_RESPONSE'
    }
    $result = ConvertFrom-Json -InputObject $line
    # Commander status returns 2 for a valid but incomplete batch.
    if ($rc -ne 0 -and !($Step -eq 'commander' -and $rc -eq 2 -and $result.can_finish -is [bool] -and !$result.can_finish)) {
        $script:diagnostic.exit_code = $rc
        # Only forward safe diagnostic fields. Never echo external responses, credentials or stack traces.
        if ($result.cause -cmatch '\A(F03|DAILY|READY|NAV|RATING|MARKET|EXPOSURE)_[A-Z0-9_]{1,80}\z') {
            $script:diagnostic.cause = [string]$result.cause
        }
        if ($result.exception -cmatch '\A[A-Za-z_][A-Za-z0-9_]{0,63}\z') {
            $script:diagnostic.exception = [string]$result.exception
        }
        if ($result.location -cmatch '\A[a-z0-9_]{1,80}\.py:[0-9]{1,6}\z') {
            $script:diagnostic.location = [string]$result.location
        }
        if ($result.guard.stop_new_work -eq $true -or $result.guard.supplement_closed -eq $true) {
            if ($result.guard.status -cmatch '\A[A-Z_]{1,64}\z') { $script:diagnostic.guard = $result.guard.status }
            throw 'DAILY_START_GUARD_STOP'
        }
        if ($result.error -cmatch '\A(DAILY_START|FOCUS)_[A-Z0-9_]{1,80}\z') { throw $result.error }
        throw 'DAILY_START_STEP_FAILED'
    }
    return $result
}

function Read-FundArmResult {
    $ticket = Invoke-FundLaunchStep -Step arm
    if ($ticket.enabled -ne $true -or $ticket.fund_code -ne $FundCode -or $ticket.run_dir -ne $expected.run_dir -or
        $ticket.day -ne $expected.day -or $ticket.thread_id -cne $env:CODEX_THREAD_ID -or
        $ticket.guard.stop_new_work -isnot [bool]) { throw 'DAILY_START_TICKET_MISMATCH' }
    return $ticket
}

function Test-FundSupplementClosed {
    param($Guard)
    return ($Guard.supplement_closed -eq $true -or $Guard.supplement_allowed -eq $false)
}

function Write-FundLaunchResult {
    param($Result, [string]$Reason)
    if ($FundCode -eq '008888' -and $Result.before_new_work -eq 'STOP' -and $locked) {
        # A memory receipt cannot change the gate decision or expose the raw error.
        $Result['startup_memory'] = 'UNCONFIRMED'
        try {
            if ($Reason -cmatch '\A[A-Z0-9_]{1,90}\z' -and $stage -ne 'session') {
                $receipt = & $pythonExe -B -m app.commands.fund_daily_start_memory --stage $stage --reason $Reason 2>&1
                if ($LASTEXITCODE -eq 0 -and $receipt -is [string] -and
                    $receipt -cin @('RECORDED','ALREADY_RECORDED')) {
                    $Result['startup_memory'] = $receipt
                }
            }
        } catch {
            $Result['startup_memory'] = 'UNCONFIRMED'
        }
    }
    $Result | ConvertTo-Json -Depth 12 -Compress
}

$stage = 'session'
$diagnostic = @{}
$workspaceKey = $PSScriptRoot.ToUpperInvariant() -replace '[^A-Z0-9]', '_'
$mutex = [System.Threading.Mutex]::new($false, "Local\FundRadar-DailyStart-$FundCode-$workspaceKey")
$locked = $false
$encoding = [Console]::OutputEncoding
$environmentBefore = @{}
foreach ($name in @('Path','JAVA_HOME','MAVEN_HOME','M2_HOME','PYTHONPATH','PYTHONHOME','NODE_PATH','TEMP','TMP',
        'PYTHONUTF8','PYTHONIOENCODING','PYTHONPYCACHEPREFIX','PIP_CACHE_DIR','RUFF_CACHE_DIR','XDG_CACHE_HOME',
        'MPLCONFIGDIR','JOBLIB_TEMP_FOLDER','NPM_CONFIG_CACHE','MAVEN_USER_HOME','MAVEN_OPTS')) {
    $environmentBefore[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
Push-Location $pythonRoot
try {
    $locked = $mutex.WaitOne(0)
    if (!$locked) { throw 'DAILY_START_ALREADY_RUNNING' }
    . (Join-Path $PSScriptRoot 'dev-env.ps1')
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $fundArgs = @('--fund-code', $FundCode)
    $expected = Invoke-FundLaunchStep start_check $fundArgs
    $runArgs = @('--run-dir', $expected.run_dir) + $fundArgs
    $ticket = Read-FundArmResult
    if ($expected.initialize) {
        if ($ticket.guard.stop_new_work -or (Test-FundSupplementClosed $ticket.guard)) {
            $reason = if ($ticket.guard.stop_new_work) { $ticket.guard.status } else { 'SUPPLEMENT_CLOSED' }
            Write-FundLaunchResult @{fund_code=$FundCode; stage='arm'; guard=$ticket.guard.status; prior=$expected.prior;
              before_new_work='STOP'; initialized=$false} $reason
            return
        }
        if ($ticket.identity -or (Test-Path -LiteralPath (Join-Path $expected.run_dir 'run.json'))) {
            throw 'DAILY_START_STATE_CHANGED'
        }
        $result = Invoke-FundLaunchStep prediction @('--initialize-only', '--single-fund', $FundCode)
        if ($result.run_dir -ne $expected.run_dir -or $result.status -notin @('READY_FOR_DISPATCH', 'NO_POSITIVE_POSITION')) {
            throw 'DAILY_START_INITIALIZATION_FAILED'
        }
        $expected.no_position = $result.status -eq 'NO_POSITIVE_POSITION'
        $firstArm = $ticket.armed_at
        $ticket = Read-FundArmResult
        if ($ticket.armed_at -ne $firstArm) { throw 'DAILY_START_CLOCK_CHANGED' }
    }
    if (!$ticket.identity) { throw 'DAILY_START_NOT_BOUND' }
    if ($expected.no_position) {
        Write-FundLaunchResult @{fund_code=$FundCode; status='NO_POSITIVE_POSITION';
            before_new_work='STOP'} 'NO_POSITIVE_POSITION'
        return
    }
    if (!$ticket.guard.stop_new_work) {
        $status = Invoke-FundLaunchStep commander ($runArgs + @('--action','status','--details'))
        if ($status.identity.job_id -ne $ticket.identity.job_id -or @($status.funds).Count -ne 1 -or
            $status.funds[0].fund_code -ne $FundCode) { throw 'DAILY_START_STATUS_MISMATCH' }
    }
    $focus = Invoke-FundLaunchStep focus $runArgs
    if ($focus.fund_code -ne $FundCode -or $focus.day -ne $expected.day -or $focus.ticket -ne 'BOUND' -or
        $focus.read_only -ne $true) { throw 'DAILY_START_FOCUS_MISMATCH' }
    $short = [ordered]@{run_dir=$expected.run_dir; initialized=$expected.initialize; focus=$focus}
    if ($expected.prior) { $short.prior = $expected.prior }
    # The two bounded views share one model request. Only eligible new 008888 tickets get the second view.
    if ($FundCode -eq '008888' -and $expected.initialize -and $focus.guard.reserve_tokens -gt 0 -and
        !$ticket.guard.stop_new_work -and !(Test-FundSupplementClosed $ticket.guard) -and
        !$focus.guard.stop_new_work -and !(Test-FundSupplementClosed $focus.guard) -and
        $focus.before_new_work -notin @('STOP','EXISTING_ONLY')) {
        $round = Invoke-FundLaunchStep focus ($runArgs + @('--section','local','--field','round'))
        if ($round.fund_code -ne $FundCode -or $round.day -ne $expected.day -or $round.ticket -ne 'BOUND' -or
            $round.read_only -ne $true -or $round.cutoff -ne $focus.cutoff) { throw 'DAILY_START_FOCUS_MISMATCH' }
        $focus.guard = $round.guard
        $focus.before_new_work = $round.before_new_work
        if ($round.before_new_work -ne 'STOP') { $short.round = $round.local }
        if ($round.before_new_work -in @('STOP','EXISTING_ONLY')) { $focus.PSObject.Properties.Remove('last_commander') }
    }
    if ($ticket.guard.stop_new_work -or $focus.guard.stop_new_work -or $focus.before_new_work -eq 'STOP') {
        $focus.PSObject.Properties.Remove('local')
        $focus.PSObject.Properties.Remove('last_commander')
        $short.Remove('round')
        $short.before_new_work = 'STOP'
    } elseif ((Test-FundSupplementClosed $ticket.guard) -or (Test-FundSupplementClosed $focus.guard) -or
              $focus.before_new_work -eq 'EXISTING_ONLY') {
        $focus.PSObject.Properties.Remove('last_commander')
        $short.before_new_work = 'EXISTING_ONLY'
    } else {
        $focus.PSObject.Properties.Remove('last_commander')
        $short.commander = @{status=$status.status; action=$status.funds[0].action; counts=$status.funds[0].counts;
                             next_action=$status.next_action}
    }
    # A fresh single-fund dispatch prepares the four horizons in this process chain.
    # Return just the frozen request, never the ledger, source files or old instructions.
    if ($FundCode -eq '008888' -and $expected.joint_review -eq $true -and $expected.initialize -and
        $short.round.summary -and !$short.before_new_work) {
        $stage = 'joint'
        $packet = & $pythonExe -B -m app.commands.fund_daily_joint --action prepare --fund-code 008888
        $rc = $LASTEXITCODE
        $parsed = $packet | ConvertFrom-Json
        $ready = [ordered]@{}
        foreach ($property in $parsed.PSObject.Properties) { $ready[$property.Name] = $property.Value }
        if ($rc -ne 0 -or $ready.status -ne 'REVIEW_ONCE') {
            $reason = if ($ready.reason -cmatch '\A[A-Za-z0-9_]{1,96}\z') { $ready.reason } else { 'DAILY_START_JOINT_FAILED' }
            Write-FundLaunchResult @{stage='joint'; before_new_work='STOP'; error=$reason; location=$ready.location} $reason
            exit 1
        }
        if ($ready.fund_code -ne '008888' -or $ready.day -ne $expected.day -or !$ready.review) {
            throw 'DAILY_START_JOINT_MISMATCH'
        }
        $ready['documents'] = $focus.local.documents
        $ready['receipts'] = $short.round.summary.receipts
        $ready['before_new_work'] = 'SUBMIT_ONCE'
        Write-FundLaunchResult $ready ''
        return
    }
    $reason = if ($ticket.guard.stop_new_work) { $ticket.guard.status } else { $focus.guard.status }
    Write-FundLaunchResult $short $reason
} catch {
    $code = $_.Exception.Message
    if ($code -cnotmatch '\A(DAILY_START|FOCUS)_[A-Z0-9_]{1,80}\z') { $code = 'DAILY_START_FAILED' }
    $reason = if ($diagnostic.guard) { $diagnostic.guard } else { $code }
    Write-FundLaunchResult (@{stage=$stage; error=$code; before_new_work='STOP'} + $diagnostic) $reason
    exit 1
} finally {
    [Console]::OutputEncoding = $encoding
    Pop-Location
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
    foreach ($name in $environmentBefore.Keys) {
        [Environment]::SetEnvironmentVariable($name, $environmentBefore[$name], 'Process')
    }
}
