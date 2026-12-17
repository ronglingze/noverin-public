param(
    [ValidateSet("runtime", "test", "evaluation", "memory")]
    [string]$Profile = "evaluation"
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $env:CONDA_PREFIX -or $env:CONDA_DEFAULT_ENV -in @("base", "osworld-eval")) {
    throw "Activate a dedicated Noverin Conda environment (not base or osworld-eval)."
}
function Invoke-Checked {
    param([string]$Exe, [string[]]$ArgsList)
    & $Exe @ArgsList
    if ($LASTEXITCODE -ne 0) { throw "$Exe failed with exit code $LASTEXITCODE" }
}
$env:PYTHONNOUSERSITE = "1"
$env:PYTHONUTF8 = "1"
$Python = Join-Path $env:CONDA_PREFIX "python.exe"
Invoke-Checked $Python @("-s", "-c", "import sys; assert sys.version_info[:2] == (3,12), 'Python 3.12 required'")
Invoke-Checked "node" @("-e", "const [a,b]=process.versions.node.split('.').map(Number); if(a!==22||b<19) throw Error('Node.js 22.19+ (22.x) required')")
Invoke-Checked "conda" @("env", "config", "vars", "set", "-p", $env:CONDA_PREFIX, "PYTHONNOUSERSITE=1", "PYTHONUTF8=1")
$rg = Get-Command rg -ErrorAction SilentlyContinue
if (-not $rg -or ((& rg --version | Select-Object -First 1) -notmatch '^ripgrep 15\.1\.0(\s|$)')) {
    Invoke-Checked "conda" @("install", "-p", $env:CONDA_PREFIX, "-c", "conda-forge", "--freeze-installed", "-y", "ripgrep=15.1.0")
}
$Npm = (Get-Command npm.cmd -ErrorAction Stop).Source
Invoke-Checked $Npm @("install", "-g", "@earendil-works/pi-coding-agent@1.6.0")
$NpmPrefix = (& $Npm prefix -g).Trim()
if ($LASTEXITCODE -ne 0) { throw "npm prefix failed" }
$env:Path = "$NpmPrefix;$env:Path"
$Package = Join-Path $Root "backend"
switch ($Profile) {
    "test"       { $Package += "[test,check]" }
    "evaluation" { $Package += "[test,check,evaluation]" }
    "memory"     { $Package += "[test,check,evaluation-memory]" }
}
Invoke-Checked $Python @("-s", "-m", "pip", "install", "--no-user", "-c", (Join-Path $Root "backend/constraints.txt"), "-e", $Package)
Invoke-Checked $Python @("-s", "-m", "pip", "check")
Invoke-Checked $Python @("-s", "-c", "import noverin,shutil; assert shutil.which('node') and shutil.which('pi') and shutil.which('rg'); print(noverin.__file__)")
$RgVersion = (& rg --version | Select-Object -First 1)
if ($LASTEXITCODE -ne 0 -or $RgVersion -notmatch '^ripgrep 15\.1\.0(\s|$)') {
    throw "Expected ripgrep 15.1.0 on PATH; found $RgVersion"
}
$SnapshotDir = Join-Path $Root "backend/.build"
New-Item -ItemType Directory -Force -Path $SnapshotDir | Out-Null
$Snapshot = & $Python -s -m pip freeze --all
if ($LASTEXITCODE -ne 0) { throw "pip freeze failed" }
$Snapshot | Set-Content -Encoding utf8 (Join-Path $SnapshotDir "dependencies-$Profile.txt")
Write-Host "Ready. Keep the npm global prefix on PATH in new terminals: $NpmPrefix"
