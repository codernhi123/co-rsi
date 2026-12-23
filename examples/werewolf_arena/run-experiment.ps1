param(
    [ValidateRange(1, 50)][int]$Rounds = 1,
    [ValidateRange(6, 120)][int]$Games = 6,
    [ValidateRange(5, 3600)][int]$OptimizeSeconds = 1800,
    [ValidateRange(1, 120)][int]$DecisionSeconds = 120,
    [ValidateRange(10, 3600)][int]$GameSeconds = 3600,
    [ValidateRange(1, 8)][int]$MatchWorkers = 2,
    [ValidateRange(1, 8)][int]$OptimizerWorkers = 2,
    [ValidateRange(1, 32)][int]$Cpus = 8,
    [ValidateRange(1, 64)][int]$MemoryGiB = 8,
    [string]$ModelEnv = '',
    [string]$WarmupFrom = '',
    [string]$Name = '',
    [string]$Image = 'corsi-werewolf-three-backends:local'
)
$ErrorActionPreference = 'Stop'
if ($Games % 6) { throw 'Games must be a multiple of six.' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
if (-not $ModelEnv) { $ModelEnv = Join-Path $repo 'local_runs/.rsi_lab/model.env' }
if (-not (Test-Path -LiteralPath $ModelEnv -PathType Leaf)) {
    throw 'ModelEnv must be an existing file; the current layout uses local_runs at the repository root.'
}
$modelFile = (Resolve-Path -LiteralPath $ModelEnv).Path
if ($WarmupFrom) { $WarmupFrom = (Resolve-Path -LiteralPath $WarmupFrom).Path }
if (-not $Name) { $Name = 'corsi-werewolf-' + (Get-Date -Format 'yyyyMMdd-HHmmss') }
if ($Name -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]+$') { throw 'Invalid container name.' }
$imageId = & docker image inspect $Image --format '{{.Id}}'
if ($LASTEXITCODE -ne 0) { throw 'The selected backend image must already exist.' }
$output = Join-Path $repo "logs/$Name"
if (Test-Path -LiteralPath $output) { throw 'Output already exists; choose a new Name.' }
New-Item -ItemType Directory -Path $output | Out-Null
$launchScript = @'
set -eu
mkdir -p /runtime/examples
cp -R /source/src /runtime/src
cp -R /source/library /source/adapters /runtime/
cp -R /source/config /runtime/config
cp /source/pyproject.toml /runtime/pyproject.toml
cp /source/examples/__init__.py /runtime/examples/__init__.py
cp -R /source/examples/werewolf_arena /runtime/examples/werewolf_arena
export PYTHONPATH=/runtime/src:/runtime
cd /runtime
/opt/corsi-env/bin/python -c 'from examples.werewolf_arena.src.arena import schedule; from corsi.harness.liteagent import LiteAgent; from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter; assert len(schedule(1,6)) == 6; print("Frozen source preflight passed",flush=True)'
warmup="${8:-}"
set -- --output /out/run --rounds "$1" --games "$2" --optimize-seconds "$3" --decision-seconds "$4" --game-seconds "$5" --match-workers "$6" --optimizer-workers "$7"
if [ -n "$warmup" ]; then set -- "$@" --warmup-from "$warmup"; fi
exec /opt/corsi-env/bin/python -u -m examples.werewolf_arena.cli evolve "$@"
'@
[IO.File]::WriteAllText((Join-Path $output 'start.sh'), $launchScript.Replace("`r`n", "`n"), [Text.UTF8Encoding]::new($false))
$launch = [ordered]@{container=$Name; image=$imageId; rounds=$Rounds; evaluation_games=$Games;
    optimize_seconds_per_lane=$OptimizeSeconds; decision_seconds=$DecisionSeconds; game_seconds=$GameSeconds;
    match_workers=$MatchWorkers; optimizer_workers=$OptimizerWorkers; cpus=$Cpus; memory_gib=$MemoryGiB;
    warmup_from=$WarmupFrom;
    mode='native'; source_commit=(& git -C $repo rev-parse HEAD); frozen_runtime_volume="$Name-runtime";
    archive_volume="$Name-archive"}
$launch | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $output 'launch.json') -Encoding utf8
$dockerArgs = @('run', '-d', '--init', '--name', $Name, '--cpus', "$Cpus", '--memory', "${MemoryGiB}g",
    '--mount', "type=bind,source=$repo,target=/source,readonly",
    '--mount', "type=bind,source=$output,target=/out",
    # Durable process admission and checkpoint IO require a Linux filesystem.
    # RSI Lab reads this archive through the owning container, not a host path.
    '--mount', "type=volume,source=$Name-archive,target=/out/run",
    '--mount', "type=volume,source=$Name-runtime,target=/runtime",
    '--mount', "type=bind,source=$modelFile,target=/model.env,readonly",
    '--env', 'CORSI_MODEL_ENV=/model.env', '--env', 'PYTHONPATH=/source/src:/source',
    '--env', 'CORSI_WEREWOLF_PLAYER_MAX_TOKENS=none', '--env', 'CORSI_WEREWOLF_OPTIMIZER_MAX_TOKENS=none')
if ($WarmupFrom) { $dockerArgs += @('--mount', "type=bind,source=$WarmupFrom,target=/history,readonly") }
$dockerArgs += @(
    '--workdir', '/source', '--entrypoint', '/bin/sh', $imageId,
    '/out/start.sh', "$Rounds", "$Games", "$OptimizeSeconds", "$DecisionSeconds", "$GameSeconds", "$MatchWorkers", "$OptimizerWorkers",
    $(if ($WarmupFrom) { '/history' } else { '' }))
& docker @dockerArgs
if ($LASTEXITCODE -ne 0) { throw 'Experiment container did not start; inspect the output above.' }
Write-Host "Experiment: $Name"
Write-Host "Archive: Docker volume $Name-archive (/out/run in $Name)"
