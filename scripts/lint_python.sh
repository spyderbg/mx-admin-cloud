#!/usr/bin/env bash
set +x +v   # first, so that xtrace/verbose passed in through SHELLOPTS print as little as possible
# Canonical, deterministic Pylint run for this repository (Issue #108).
#
# Usage: scripts/lint_python.sh [--python PYTHON] [SCOPE...]
#
#   SCOPE   coordinator        feature_coordinator without its tests  (cwd <repo>)
#           coordinator-tests  feature_coordinator/tests/*.py         (cwd <repo>/feature_coordinator/tests)
#           backend            backend/src                            (cwd <repo>/backend)
#           Default: all three. Scopes always run in this order, each at most once.
#   PYTHON  The interpreter that runs Pylint. Default: <repo>/.venv/bin/python if it exists, else python3 from
#           PATH. Pylint must already be installed for it: this script installs nothing.
#
# Pylint always runs in the same controlled environment. The repository root is derived from this script's location,
# and every scope runs in its own fixed working directory, with an absolute --rcfile, under `env -i` with only a fixed
# PATH, a temporary empty HOME (an absolute path, removed afterwards; a relative TMPDIR is resolved against the
# caller's directory), LANG=C.UTF-8, PYTHONHASHSEED=0, PYTHONDONTWRITEBYTECODE=1 and the scope's PYTHONPATH. The
# working directory matters as much as the rcfile: Pylint classifies imports relative to it (C0411) and prints paths
# relative to it.
#
# What the caller still decides: the interpreter, and with it the Pylint version (PYTHON above), and what Bash does
# before this script runs (BASH_ENV, exported functions). The shell state this script depends on is normalized:
# tracing and verbose input, errexit, noglob and keyword (SHELLOPTS); dotglob, failglob, nocaseglob, nullglob,
# nocasematch and xpg_echo (BASHOPTS); CDPATH, GLOBIGNORE, GLOBSORT and the caller's locale. It is not a sandbox.
#
# Exit status: the bitwise OR of the Pylint exit statuses of the scopes that ran, so Pylint's bit mask keeps its
# meaning (1 fatal, 2 error, 4 warning, 8 refactor, 16 convention, 32 usage error). A wrapper usage error (unknown
# argument, unusable interpreter, Pylint not installed) also exits 32. A scope that ends with a status Pylint does
# not produce (above 63, e.g. 128+N after signal N) stops the run, and that status is returned unchanged.

if [ -z "${BASH_VERSION:-}" ]; then echo "lint_python.sh: run it with bash" >&2; exit 32; fi
# Shell options a caller can pass in through SHELLOPTS and BASHOPTS: errexit would stop at the first scope with
# findings; noglob, dotglob, nocaseglob, nullglob and failglob change the ./*.py expansion; keyword turns the
# NAME=value arguments of `env -i` into assignments; nocasematch and xpg_echo change argument parsing and messages.
set -u -o pipefail +o errexit +o noglob +o keyword
shopt -u dotglob failglob nocaseglob nullglob nocasematch xpg_echo
export LC_ALL=C   # fixed byte order for the ./*.py expansion below, whatever the caller's locale
unset CDPATH GLOBIGNORE GLOBSORT

usage() { sed -n '3,/^$/{s/^# \{0,1\}//;p;}' "${BASH_SOURCE[0]}"; }
usage_error() { echo "lint_python.sh: $*" >&2; echo "Run with --help for the usage." >&2; exit 32; }

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) || usage_error "cannot resolve the script directory"
REPO=$(cd -- "$SCRIPT_DIR/.." && pwd -P) || usage_error "cannot resolve the repository root"
[ -f "$REPO/.pylintrc" ] && [ -d "$REPO/feature_coordinator/tests" ] && [ -f "$REPO/backend/pyproject.toml" ] \
  || usage_error "not a repository checkout: $REPO"

PYTHON_ARG=""
RUN_COORDINATOR=0; RUN_TESTS=0; RUN_BACKEND=0
while [ $# -gt 0 ]; do
  case $1 in
    -h|--help) usage; exit 0 ;;
    --python) [ $# -ge 2 ] && [ -n "$2" ] || usage_error "--python needs a value"; PYTHON_ARG=$2; shift 2 ;;
    --python=?*) PYTHON_ARG=${1#--python=}; shift ;;
    coordinator) RUN_COORDINATOR=1; shift ;;
    coordinator-tests) RUN_TESTS=1; shift ;;
    backend) RUN_BACKEND=1; shift ;;
    *) usage_error "unknown argument: $1" ;;
  esac
done
if [ $((RUN_COORDINATOR + RUN_TESTS + RUN_BACKEND)) -eq 0 ]; then RUN_COORDINATOR=1; RUN_TESTS=1; RUN_BACKEND=1; fi

# The interpreter is resolved once, to an absolute path, before the environment is cleared.
if [ -n "$PYTHON_ARG" ]; then
  PYTHON=$PYTHON_ARG
  case $PYTHON in
    */*) ;;
    *) PYTHON=$(command -v -- "$PYTHON") || usage_error "interpreter not found: $PYTHON_ARG" ;;
  esac
elif [ -x "$REPO/.venv/bin/python" ]; then
  PYTHON=$REPO/.venv/bin/python
else
  PYTHON=$(command -v python3) || usage_error "no interpreter: pass --python or create <repo>/.venv"
fi
case $PYTHON in /*) ;; *) PYTHON=$(cd -- "$(dirname -- "$PYTHON")" && pwd)/$(basename -- "$PYTHON") ;; esac
[ -f "$PYTHON" ] && [ -x "$PYTHON" ] || usage_error "not an executable interpreter: $PYTHON"

# The temporary HOME must be absolute: every scope runs in another working directory. A relative TMPDIR is resolved
# against the caller's directory (this shell never changes its own working directory).
TMP_BASE=${TMPDIR:-/tmp}
case $TMP_BASE in
  /*) ;;
  *) TMP_BASE=$(cd -- "$TMP_BASE" 2>/dev/null && pwd -P) || usage_error "TMPDIR is not a directory: $TMPDIR" ;;
esac
ISOLATED_HOME=$(mktemp -d "$TMP_BASE/lint_python.XXXXXXXX") || usage_error "cannot create a temporary HOME in $TMP_BASE"
trap 'rm -rf -- "$ISOLATED_HOME"' EXIT
case $ISOLATED_HOME in /*) ;; *) usage_error "the temporary HOME is not absolute: $ISOLATED_HOME" ;; esac
trap 'exit 130' INT
trap 'exit 143' TERM

# run_pylint DIR PYTHONPATH ARG... : Pylint in DIR with nothing of the caller's environment.
run_pylint() {
  local dir=$1 pythonpath=$2
  shift 2
  (cd -- "$dir" && exec env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$ISOLATED_HOME" LANG=C.UTF-8 \
    PYTHONHASHSEED=0 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$pythonpath" "$PYTHON" -m pylint "$@")
}

VERSION=$(run_pylint "$REPO" "$REPO" --version 2>&1) || usage_error "Pylint is not installed for $PYTHON"
sed 's/^/## /' <<<"$VERSION"

STATUS=0
# scope NAME DIR PYTHONPATH RCFILE SHOWN_TARGETS TARGET... : run one scope and fold its status into STATUS.
scope() {
  local name=$1 dir=$2 pythonpath=$3 rcfile=$4 shown=$5 rc
  shift 5
  echo "## $name: cwd=${dir/#"$REPO"/<repo>} PYTHONPATH=${pythonpath/#"$REPO"/<repo>}" \
    "pylint --rcfile=${rcfile/#"$REPO"/<repo>} --score=n $shown"
  run_pylint "$dir" "$pythonpath" --rcfile="$rcfile" --score=n "$@"
  rc=$?
  echo "## $name: exit status $rc"
  if [ "$rc" -gt 63 ]; then
    echo "lint_python.sh: $name ended with status $rc, which is not a Pylint status; stopping" >&2
    exit "$rc"
  fi
  STATUS=$((STATUS | rc))
}

if [ "$RUN_COORDINATOR" = 1 ]; then
  scope coordinator "$REPO" "$REPO" "$REPO/.pylintrc" "--ignore=tests feature_coordinator" \
    --ignore=tests feature_coordinator
fi
if [ "$RUN_TESTS" = 1 ]; then
  TEST_FILES=()
  for f in "$REPO"/feature_coordinator/tests/*.py; do [ -f "$f" ] && TEST_FILES+=("./${f##*/}"); done
  [ "${#TEST_FILES[@]}" -gt 0 ] || usage_error "no Python files in $REPO/feature_coordinator/tests"
  scope coordinator-tests "$REPO/feature_coordinator/tests" "$REPO" "$REPO/.pylintrc" \
    "./*.py (${#TEST_FILES[@]} files)" "${TEST_FILES[@]}"
fi
if [ "$RUN_BACKEND" = 1 ]; then
  scope backend "$REPO/backend" "$REPO/backend/src" "$REPO/backend/pyproject.toml" "src/" src/
fi
echo "## exit status $STATUS"
exit "$STATUS"
