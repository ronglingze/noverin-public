# Shared settings for the local Windows OSWorld runner.
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$OsworldRoot = $env:NOVERIN_OSWORLD_ROOT
$WorkerPython = $env:NOVERIN_OSWORLD_PYTHON
$VmImage = $env:NOVERIN_OSWORLD_VM
if (-not $OsworldRoot -or -not $WorkerPython -or -not $VmImage) {
    throw "Set NOVERIN_OSWORLD_ROOT, NOVERIN_OSWORLD_PYTHON and NOVERIN_OSWORLD_VM before running OSWorld."
}
$ResultsRoot = Join-Path $RepoRoot "backend\evaluation\osworld2"
$WorkerArgs = @("--provider-name", "docker", "--ssh-host", "local", "--ssh-root", $OsworldRoot,
    "--ssh-python", $WorkerPython, "--path-to-vm", $VmImage)
$BudgetArgs = @("--max-actions", "500", "--context-window", "1000000",
    "--agent-timeout-seconds", "3600", "--guest-ram-size", "4G",
    "--task-workers", "1", "--api-concurrency", "1", "--headless", "--trace", "--fail-fast")

function Invoke-OsworldPython {
    param([string[]]$Arguments)
    Push-Location $RepoRoot
    try {
        & $RunnerPython -s @Arguments
        if ($LASTEXITCODE -ne 0) { throw "Python exited with code $LASTEXITCODE. Inspect the run logs before resuming." }
    } finally {
        Pop-Location
    }
}

function Initialize-Osworld {
    if (-not $env:CONDA_PREFIX -or $env:CONDA_DEFAULT_ENV -in @("base", "osworld-eval")) {
        throw "Activate the Noverin evaluation Conda environment first."
    }
    foreach ($path in @($RunnerPython, $WorkerPython, $VmImage)) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing file: $path" }
    }
    if (-not (Test-Path -LiteralPath $OsworldRoot -PathType Container)) { throw "Missing OSWorld checkout: $OsworldRoot" }
    $dirty = & git -C $RepoRoot status --porcelain --untracked-files=no
    if ($LASTEXITCODE -ne 0 -or $dirty) { throw "Commit tracked source changes before evaluating." }
    Invoke-OsworldPython -Arguments @("-c", "import sys; from noverin.config import Settings; s=Settings(); assert sys.version_info[:2]==(3,12), 'Python 3.12 required'; assert s.provider=='deepseek' and s.model=='deepseek-flash' and s.api_key and s.base_url, 'Set DeepSeek Flash provider, model, URL and API key in .env'; print('Runner: deepseek / deepseek-flash')")
    Invoke-OsworldPython -Arguments @("-m", "pip", "check")
    Invoke-OsworldPython -Arguments (@("-m", "noverin.benchmark", "osworld2") + $WorkerArgs + @("--suite", "offline50", "--check"))
}

function Read-OsworldSummary {
    param([string]$Id, [int]$Expected)
    $path = Join-Path (Join-Path $ResultsRoot $Id) "summary.json"
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing official summary: $path" }
    $summary = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
    if ($summary.suite_complete -ne $true -or $summary.scheduled_tasks -ne $Expected -or $summary.graded_tasks -ne $Expected) {
        throw "Incomplete official grading: $path. Inspect the results and logs."
    }
    return $summary
}

function Invoke-OsworldPair {
    param([string]$Prefix, [string[]]$Selection, [int]$Expected, [switch]$Resume)
    $methods = @("noverin", "react")
    foreach ($method in $methods) {
        $id = "$Prefix-$method"
        if (-not $Resume -and (Test-Path -LiteralPath (Join-Path $ResultsRoot $id))) {
            throw "Run already exists: $id. Use -Resume with the same configuration or a new RunId."
        }
    }
    foreach ($method in $methods) {
        $id = "$Prefix-$method"
        $cli = @("-m", "noverin.benchmark", "osworld2") + $WorkerArgs + $BudgetArgs +
            $Selection + @("--method", $method, "--run-id", $id)
        if ($Resume) { $cli += "--resume" }
        Write-Host "Running $id"
        Invoke-OsworldPython -Arguments $cli
        $summary = Read-OsworldSummary -Id $id -Expected $Expected
        Write-Host "$id : graded $($summary.graded_tasks)/$Expected; mean score $($summary.mean_score)"
    }
}

$RunnerPython = if ($env:CONDA_PREFIX) { Join-Path $env:CONDA_PREFIX "python.exe" } else { "" }
