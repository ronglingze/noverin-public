param(
    [Parameter(Mandatory=$true)]
    [ValidatePattern("^[A-Za-z0-9][A-Za-z0-9._-]{0,59}$")][string]$RunId,
    [switch]$Resume
)
. (Join-Path $PSScriptRoot "osworld-common.ps1")

Initialize-Osworld
$commit = & git -C $RepoRoot rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw "Cannot identify the current commit." }
$smokeTask = $null
foreach ($method in @("noverin", "react")) {
    $id = "$RunId-smoke-$method"
    $null = Read-OsworldSummary -Id $id -Expected 1
    $config = Get-Content -Raw (Join-Path (Join-Path $ResultsRoot $id) "run_config.json") | ConvertFrom-Json
    if ($config.git.commit -ne $commit -or $config.git.tracked_dirty -or
        $config.method -ne $method -or $config.runner_settings.provider -ne "deepseek" -or
        $config.runner_settings.model -ne "deepseek-flash" -or $config.ablation -ne "full" -or
        $config.max_actions -ne 500 -or $config.context_window_override -ne 1000000 -or
        $config.agent_timeout_seconds -ne 3600 -or $config.task_workers -ne 1 -or
        $config.api_concurrency -ne 1 -or $config.guest_ram_size -ne "4G" -or
        $config.ssh_root -ne $OsworldRoot -or $config.ssh_python -ne $WorkerPython -or $config.vm -ne $VmImage) {
        throw "Smoke configuration differs: $id. Run smoke with a new RunId."
    }
    if ($config.instance_ids.Count -ne 1 -or ($smokeTask -and $smokeTask -ne $config.instance_ids[0])) {
        throw "Both smoke tests must use the same single instance."
    }
    $smokeTask = $config.instance_ids[0]
}
Invoke-OsworldPair -Prefix "$RunId-offline50" -Selection @("--suite", "offline50") -Expected 50 -Resume:$Resume
