param(
    [ValidatePattern("^[A-Za-z0-9][A-Za-z0-9._-]{0,59}$")][string]$RunId,
    [ValidatePattern("^[0-9]{3}$")][string]$InstanceId = "019",
    [switch]$CheckOnly,
    [switch]$Resume
)
. (Join-Path $PSScriptRoot "osworld-common.ps1")

if (-not $CheckOnly -and -not $RunId) { throw "Specify -RunId for the smoke test." }
Initialize-Osworld
if ($CheckOnly) { return }

$suite = Get-Content -Raw (Join-Path $RepoRoot "backend\evaluation\suites\offline50.json") | ConvertFrom-Json
if ($InstanceId -notin $suite.tasks) { throw "Select an instance from Offline50." }
Invoke-OsworldPair -Prefix "$RunId-smoke" -Selection @("--instance-id", $InstanceId) -Expected 1 -Resume:$Resume
