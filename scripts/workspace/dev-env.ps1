<# 基金雷达项目进程的日志、缓存及临时文件统一使用D盘；仅修改当前进程环境，不改系统配置。 #>
$ErrorActionPreference = 'Stop'
$projectCache = Join-Path $PSScriptRoot '03-python\.local-runs\dev-cache'
$projectNode = Join-Path $PSScriptRoot '.tools\node'
$projectMavenBin = Join-Path $PSScriptRoot '.tools\maven\bin'
$projectPythonDlls = Join-Path $PSScriptRoot '03-python\.tools\python313\DLLs'
$projectPythonScripts = Join-Path $PSScriptRoot '03-python\.venv\Scripts'
$projectJava = Join-Path $PSScriptRoot '02-java\.tools\jdk17\jdk-17.0.20.1+1'
# 本项目终端不再通过PATH回落C盘的旧基础工具；保留Windows及其他无关系统工具。
$projectSystemPath = @($env:Path -split ';' | Where-Object { $_ -and $_ -notlike 'C:\anaconda3' -and $_ -notlike 'C:\anaconda3\*' -and $_ -notlike 'C:\nvm4w' -and $_ -notlike 'C:\nvm4w\*' -and $_ -notlike 'C:\maven-3.9.11' -and $_ -notlike 'C:\maven-3.9.11\*' }) -join ';'
$env:Path = "$projectPythonScripts;$projectNode;$projectMavenBin;$projectJava\bin;$projectPythonDlls;$projectSystemPath"
$env:JAVA_HOME = $projectJava
$env:MAVEN_HOME = Join-Path $PSScriptRoot '.tools\maven'
$env:M2_HOME = $env:MAVEN_HOME
$env:PYTHONPATH = Join-Path $PSScriptRoot '03-python'
[Environment]::SetEnvironmentVariable('PYTHONHOME', $null, 'Process')
[Environment]::SetEnvironmentVariable('NODE_PATH', $null, 'Process')
$projectTemp = Join-Path $projectCache 'tmp'
New-Item -ItemType Directory -Path $projectTemp -Force | Out-Null
$env:TEMP = $projectTemp
$env:TMP = $projectTemp
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONPYCACHEPREFIX = Join-Path $projectCache 'pycache'
$env:PIP_CACHE_DIR = Join-Path $projectCache 'pip'
$env:RUFF_CACHE_DIR = Join-Path $projectCache 'ruff'
$env:XDG_CACHE_HOME = Join-Path $projectCache 'xdg'
$env:MPLCONFIGDIR = Join-Path $projectCache 'matplotlib'
$env:JOBLIB_TEMP_FOLDER = Join-Path $projectCache 'joblib'
$env:NPM_CONFIG_CACHE = Join-Path $projectCache 'npm'
$projectMaven = Join-Path $PSScriptRoot '02-java\.m2'
$env:MAVEN_USER_HOME = $projectMaven
$env:MAVEN_OPTS = "$env:MAVEN_OPTS -Dmaven.repo.local=$projectMaven\repository -Djava.io.tmpdir=$projectTemp".Trim()
