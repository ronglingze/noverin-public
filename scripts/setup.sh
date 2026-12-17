#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
profile="${1:-evaluation}"
case "$profile" in
  runtime) package=./backend ;;
  test) package='./backend[test,check]' ;;
  evaluation) package='./backend[test,check,evaluation]' ;;
  memory) package='./backend[test,check,evaluation-memory]' ;;
  *) echo "Usage: bash scripts/setup.sh {runtime|test|evaluation|memory}" >&2; exit 2 ;;
esac
if [[ -z "${CONDA_PREFIX:-}" || "${CONDA_DEFAULT_ENV:-}" == base || "${CONDA_DEFAULT_ENV:-}" == osworld-eval ]]; then
  echo "Activate a dedicated Noverin Conda environment (not base or osworld-eval)." >&2
  exit 1
fi
export PYTHONNOUSERSITE=1 PYTHONUTF8=1
python="$CONDA_PREFIX/bin/python"
"$python" -s -c "import sys; assert sys.version_info[:2] == (3,12), 'Python 3.12 required'"
node -e "const [a,b]=process.versions.node.split('.').map(Number); if(a!==22||b<19) throw Error('Node.js 22.19+ (22.x) required')"
conda env config vars set -p "$CONDA_PREFIX" PYTHONNOUSERSITE=1 PYTHONUTF8=1
if ! command -v rg >/dev/null || [[ "$(rg --version | sed -n '1p')" != "ripgrep 15.1.0"* ]]; then
  conda install -p "$CONDA_PREFIX" -c conda-forge --freeze-installed -y ripgrep=15.1.0
fi
npm install -g @earendil-works/pi-coding-agent@1.6.0
if [[ "$(uname -s)" == Darwin ]]; then
  npm install -g @anthropic-ai/sandbox-runtime@0.0.83
fi
export PATH="$(npm prefix -g)/bin:$PATH"
"$python" -s -m pip install --no-user -c backend/constraints.txt -e "$package"
"$python" -s -m pip check
"$python" -s -c "import noverin,shutil; assert shutil.which('node') and shutil.which('pi') and shutil.which('rg'); print(noverin.__file__)"
rg --version | sed -n '1p' | grep -E '^ripgrep 15\.1\.0([[:space:]]|$)' >/dev/null
mkdir -p backend/.build
"$python" -s -m pip freeze --all > "backend/.build/dependencies-$profile.txt"
