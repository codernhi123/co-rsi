#Requires -Version 5.1
<#
.SYNOPSIS
    构建并运行 Java 版 DeepAgent 的 CO-RSI 评测 / 演进示例。

.DESCRIPTION
    1. 读取 .env 或当前进程的模型环境变量；
    2. 打包 deep-agent-rsi uber-jar；
    3. 设置 PYTHONPATH，执行 corsi doctor / prepare / run / report。

.PARAMETER Mode
    evaluate 只评测基线；evolve 评测并演进系统提示词；both 依次执行两者。

.PARAMETER CorsiHome
    CO-RSI 仓库根目录，默认按脚本位置推导（examples/deep_agent_java_rsi/scripts 的上三级目录）。

.PARAMETER Output
    运行目录，默认 examples/deep_agent_java_rsi/runs/<mode>。

.PARAMETER EnvFile
    模型配置文件，默认 examples/deep_agent_java_rsi/.env。

.PARAMETER PythonExe
    运行 corsi 的 Python 解释器，默认优先用 <CorsiHome>\.venv\Scripts\python.exe，否则用 PATH 中的 python。

.PARAMETER Counts
    SearchQA 抽样数量（train,val,test），默认 12,6,8。

.PARAMETER DatasetMirror
    HuggingFace 镜像前缀，默认 https://hf-mirror.com；直连可用 https://huggingface.co。

.PARAMETER RebuildDataset
    删除并重建 corsi/datasets/searchqa。

.PARAMETER SkipBuild
    跳过 Maven 打包，直接使用 target 下已有 jar。

.PARAMETER SetupCorsi
    先准备 CO-RSI 的 Python 环境（有 uv 则 uv sync --locked，否则 pip install -e）。
#>
[CmdletBinding()]
param(
    [ValidateSet('evaluate', 'evolve', 'both')]
    [string]$Mode = 'evaluate',
    [string]$CorsiHome = '',
    [string]$Output = '',
    [string]$EnvFile = '',
    [string]$PythonExe = '',
    [string]$Counts = '12,6,8',
    [string]$DatasetMirror = 'https://hf-mirror.com',
    [switch]$RebuildDataset,
    [switch]$SkipBuild,
    [switch]$SetupCorsi
)

$ErrorActionPreference = 'Stop'
$ExampleRoot = Split-Path -Parent $PSScriptRoot
$CorsiDir = Join-Path $ExampleRoot 'corsi'
if (-not $CorsiHome) {
    $CorsiHome = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
}
$script:CorsiExe = 'python'
$script:CorsiPre = @('-m', 'corsi')

# corsi 以 UTF-8 输出中文进度；Windows PowerShell 5.1 默认按 GBK 解码会乱码。
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8
    [Console]::InputEncoding = $utf8
    $OutputEncoding = $utf8
} catch {
    # 非交互宿主可能不允许改编码，忽略即可。
}
$env:PYTHONIOENCODING = 'utf-8'

function Write-Step([string]$Message) {
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

# 统一调用外部命令：stderr 落到临时文件后再输出，避免 Windows PowerShell 5.1
# 把原生命令的 stderr 当成终止性错误。
function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    $stdout = [System.IO.Path]::GetTempFileName()
    $stderr = [System.IO.Path]::GetTempFileName()
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Arguments > $stdout 2> $stderr
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    Get-Content -LiteralPath $stdout | ForEach-Object { Write-Host $_ }
    Get-Content -LiteralPath $stderr | ForEach-Object {
        if ($_ -ne '') { Write-Host $_ -ForegroundColor DarkGray }
    }
    Remove-Item -LiteralPath $stdout, $stderr -Force -ErrorAction SilentlyContinue
    return $code
}

function Invoke-Corsi {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    $command = @($script:CorsiPre) + $Arguments
    $code = Invoke-Native -FilePath $script:CorsiExe -Arguments $command
    if ($code -ne 0) {
        throw "corsi 执行失败（退出码 $code）：corsi $($Arguments -join ' ')"
    }
}

function Import-ModelEnv([string]$Path) {
    if (-not (Test-Path $Path)) {
        return
    }
    foreach ($line in Get-Content $Path) {
        $trimmed = $line.Trim()
        if ($trimmed -eq '' -or $trimmed.StartsWith('#')) {
            continue
        }
        $parts = $trimmed.Split('=', 2)
        if ($parts.Count -ne 2) {
            continue
        }
        $name = $parts[0].Trim()
        $value = $parts[1].Trim().Trim('"').Trim("'")
        if (-not [Environment]::GetEnvironmentVariable($name, 'Process')) {
            [Environment]::SetEnvironmentVariable($name, $value, 'Process')
        }
    }
}

function Assert-ModelEnv {
    $baseUrl = $env:OPENAI_BASE_URL
    $apiKey = $env:OPENAI_API_KEY
    $model = $env:MODEL_NAME
    if (-not $baseUrl -or -not $apiKey -or -not $model) {
        throw '缺少模型配置：请在 .env 中填写 OPENAI_BASE_URL / OPENAI_API_KEY / MODEL_NAME，或先导出同名环境变量。'
    }
    Write-Host "模型服务: $baseUrl" -ForegroundColor DarkGray
    Write-Host "模型名称: $model" -ForegroundColor DarkGray
}

$envFileResolved = if ($EnvFile) { $EnvFile } else { Join-Path $ExampleRoot '.env' }
Import-ModelEnv $envFileResolved
Assert-ModelEnv

if (-not $SkipBuild) {
    Write-Step '打包 deep-agent-rsi'
    Push-Location $ExampleRoot
    try {
        $code = Invoke-Native -FilePath 'mvn' -Arguments @('-q', 'package', '-DskipTests')
        if ($code -ne 0) {
            throw 'Maven 打包失败。'
        }
    } finally {
        Pop-Location
    }
}

$jar = Join-Path $ExampleRoot 'target\deep-agent-rsi-0.1.0.jar'
if (-not (Test-Path $jar)) {
    throw "未找到 $jar，请先执行 mvn package。"
}

if (-not (Test-Path $CorsiHome)) {
    throw "CO-RSI 目录不存在: $CorsiHome"
}

$paths = @(
    (Join-Path $CorsiHome 'src')
    $CorsiHome
    $CorsiDir
)
if ($env:PYTHONPATH) {
    $paths += $env:PYTHONPATH
}
$env:PYTHONPATH = ($paths | Where-Object { $_ }) -join ';'

# 选择运行 corsi 的 Python：显式参数 > CO-RSI 的 .venv > PATH 中的 python。
if ($PythonExe) {
    $python = $PythonExe
} elseif (Test-Path (Join-Path $CorsiHome '.venv\Scripts\python.exe')) {
    $python = Join-Path $CorsiHome '.venv\Scripts\python.exe'
} else {
    $python = 'python'
}
$script:CorsiExe = $python

if ($SetupCorsi) {
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        Write-Step '准备 CO-RSI Python 环境（uv sync --locked）'
        Push-Location $CorsiHome
        try {
            $code = Invoke-Native -FilePath 'uv' -Arguments @('sync', '--locked')
            if ($code -ne 0) {
                throw 'uv sync 失败。'
            }
        } finally {
            Pop-Location
        }
        $venvPython = Join-Path $CorsiHome '.venv\Scripts\python.exe'
        if (Test-Path $venvPython) {
            $python = $venvPython
            $script:CorsiExe = $python
        }
    } else {
        Write-Step '准备 CO-RSI Python 环境（pip install -e）'
        $code = Invoke-Native -FilePath $python -Arguments @('-m', 'pip', 'install', '--quiet', '-e', $CorsiHome)
        if ($code -ne 0) {
            throw 'pip install -e 失败。'
        }
    }
}

$probeCode = Invoke-Native -FilePath $python -Arguments @('-c', "import importlib.metadata as m; print(m.version('corsi'))")
if ($probeCode -ne 0) {
    throw "corsi 未安装到 $python（需要包元数据）：请在 $CorsiHome 执行 uv sync --locked 或 python -m pip install -e .，或用 -PythonExe 指定已安装 corsi 的解释器。"
}

# SearchQA 清单只构建一次；数据缓存与清单都由 CO-RSI 数据模块生成并校验。
$manifest = Join-Path $CorsiDir 'datasets\searchqa\manifest.json'
if ($RebuildDataset -or -not (Test-Path $manifest)) {
    Write-Step '准备 SearchQA 数据集清单'
    $env:CORSI_DATASET_MIRROR = $DatasetMirror
    $datasetArgs = @(
        (Join-Path $PSScriptRoot 'prepare_qa_dataset.py'),
        '--benchmark', 'searchqa',
        '--corsi-home', $CorsiHome,
        '--counts', $Counts,
        '--seed', '7'
    )
    if ($RebuildDataset) {
        $datasetArgs += '--force'
    }
    $code = Invoke-Native -FilePath $python -Arguments $datasetArgs
    if ($code -ne 0 -or -not (Test-Path $manifest)) {
        throw 'SearchQA 数据集清单生成失败；可设置 -DatasetMirror 或改用本地 JSONL。'
    }
}

$modes = if ($Mode -eq 'both') { @('evaluate', 'evolve') } else { @($Mode) }
foreach ($current in $modes) {
    $recipe = if ($current -eq 'evaluate') {
        Join-Path $CorsiDir 'recipe-evaluate.yaml'
    } else {
        Join-Path $CorsiDir 'recipe-evolve.yaml'
    }
    $runDir = if ($Output) { Join-Path $Output $current } else { Join-Path $ExampleRoot "runs\$current" }

    Write-Step "corsi doctor --components ($current)"
    Invoke-Corsi doctor --recipe $recipe --components --format json

    if ((Test-Path $runDir) -and (Get-ChildItem $runDir -Force)) {
        Write-Host "复用已存在的运行目录: $runDir（需要全新运行请换一个 -Output 目录）" -ForegroundColor Yellow
    } else {
        Write-Step "corsi prepare ($current)"
        Invoke-Corsi prepare --recipe $recipe --output $runDir
    }

    Write-Step "corsi run ($current)"
    Invoke-Corsi run --resume --output $runDir --audit-final

    Write-Step "corsi report ($current)"
    Invoke-Corsi report --output $runDir --format json

    Write-Host "运行目录: $runDir" -ForegroundColor Yellow
}
