"""scripts/lint_python.sh, the canonical Pylint command, and the backend validation scripts' Pylint calls (Issue #108).

The wrapper must give the same result whoever calls it and from wherever: it derives the repository root from its
own location, runs every scope in a fixed working directory with an absolute --rcfile, and starts Pylint with none
of the caller's environment. The static tests check that in the script text. The other tests run the unmodified
wrapper with a fake interpreter that records how it was started and exits with a chosen status, so no real Pylint
runs here; the real lint result is validated outside the test suite. Tests that depend on the checkout's contents
(its .venv, file names in its test directory) use a disposable minimal checkout with a copy of the wrapper.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import validate_build

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "scripts" / "lint_python.sh"
TESTS_DIR = REPO / "feature_coordinator" / "tests"
BACKEND = REPO / "backend"

ALLOWED_ENV = {"PATH", "HOME", "LANG", "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE", "PYTHONPATH"}


def scope_dirs(repo: Path) -> dict[str, Path]:
    return {"coordinator": repo, "coordinator-tests": repo / "feature_coordinator" / "tests",
            "backend": repo / "backend"}


SCOPE_DIRS = scope_dirs(REPO)

# The fake interpreter: `<it> -m pylint --version` prints a version, any other `-m pylint` call is a lint run of the
# scope its working directory belongs to. Every call is appended to a JSON-lines log.
FAKE_PYTHON = """#!{python}
import json, os, sys
LOG = {log!r}
STATUS = {status!r}
VERSION_STATUS = {version_status!r}
DIRS = {dirs!r}
home = os.environ.get("HOME", "")
with open(LOG, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ),
        "home_is_empty_dir": os.path.isdir(home) and not os.listdir(home),
    }}) + "\\n")
if sys.argv[1:3] != ["-m", "pylint"]:
    sys.exit(99)
if "--version" in sys.argv:
    print("pylint 0.0.0 (fake)")
    sys.exit(VERSION_STATUS)
print("fake lint of", DIRS.get(os.getcwd(), "an unknown directory"))
sys.exit(STATUS.get(DIRS.get(os.getcwd()), 0))
"""


class FakePython:
    """A fake interpreter (DIRECTORY/NAME), and the calls it received. REPO is the checkout whose scopes it knows."""

    def __init__(self, directory: Path, status: dict[str, int] | None = None, version_status: int = 0,
                 repo: Path = REPO, name: str = "fakepython") -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / name
        self.log = directory / f"{name}.calls.jsonl"
        dirs = {str(path): scope for scope, path in scope_dirs(repo).items()}
        self.path.write_text(FAKE_PYTHON.format(python=sys.executable, log=str(self.log), status=status or {},
                                                version_status=version_status, dirs=dirs), encoding="utf-8")
        self.path.chmod(0o755)

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def lint_calls(self) -> list[dict]:
        return [c for c in self.calls() if "--version" not in c["argv"]]


def run_wrapper(*args: str, cwd: Path, env: dict[str, str] | None = None,
                script: str | Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(script or WRAPPER), *args], cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=120, check=False)


def minimal_repo(root: Path, test_files: tuple[str, ...] = ("test_a.py",)) -> Path:
    """A disposable checkout with just what the wrapper checks for, and a copy of the wrapper under test."""
    (root / "feature_coordinator" / "tests").mkdir(parents=True)
    (root / "backend").mkdir()
    (root / "scripts").mkdir()
    (root / ".pylintrc").write_text("", encoding="utf-8")
    (root / "backend" / "pyproject.toml").write_text("", encoding="utf-8")
    for name in test_files:
        (root / "feature_coordinator" / "tests" / name).write_text("", encoding="utf-8")
    script = root / "scripts" / "lint_python.sh"
    script.write_bytes(WRAPPER.read_bytes())
    script.chmod(0o755)
    return root


@pytest.fixture
def base_env(tmp_path: Path) -> dict[str, str]:
    """A minimal caller environment; TMPDIR keeps the wrapper's temporary HOME inside tmp_path."""
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(tmpdir), "LANG": "C.UTF-8"}


# -- static: the script text ------------------------------------------------------------------------------------


def test_the_wrapper_is_tracked_as_an_executable_bash_script():
    assert WRAPPER.read_text(encoding="utf-8").startswith("#!/usr/bin/env bash\n")
    try:
        listed = subprocess.run(["git", "ls-files", "-s", "--", "scripts/lint_python.sh"], cwd=REPO,
                                capture_output=True, text=True, timeout=60, check=False)
    except OSError:
        pytest.skip("git is not available")
    if listed.returncode != 0 or not listed.stdout:
        pytest.skip("not a git checkout, or the wrapper is not committed yet")
    assert listed.stdout.split()[0] == "100755"


def test_statically_the_root_comes_from_the_script_location_and_every_rcfile_is_absolute():
    text = WRAPPER.read_text(encoding="utf-8")
    assert 'SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)' in text
    assert 'REPO=$(cd -- "$SCRIPT_DIR/.." && pwd -P)' in text
    # Pylint is started in exactly one place, which passes the scope's rcfile; every scope names an rcfile under
    # the absolute $REPO, never a relative path.
    assert text.count("-m pylint") == 1
    assert 'run_pylint "$dir" "$pythonpath" --rcfile="$rcfile" --score=n "$@"' in text
    scope_calls = re.findall(r'^\s*scope ([\w-]+) "([^"]+)" "([^"]+)" "([^"]+)"', text, re.MULTILINE)
    assert {(name, rcfile) for name, _dir, _path, rcfile in scope_calls} == {
        ("coordinator", "$REPO/.pylintrc"),
        ("coordinator-tests", "$REPO/.pylintrc"),
        ("backend", "$REPO/backend/pyproject.toml"),
    }


def test_statically_every_scope_sets_its_own_working_directory_and_a_cleared_environment():
    text = WRAPPER.read_text(encoding="utf-8")
    scope_calls = re.findall(r'^\s*scope ([\w-]+) "([^"]+)" "([^"]+)"', text, re.MULTILINE)
    assert set(scope_calls) == {
        ("coordinator", "$REPO", "$REPO"),
        ("coordinator-tests", "$REPO/feature_coordinator/tests", "$REPO"),
        ("backend", "$REPO/backend", "$REPO/backend/src"),
    }
    run_pylint = re.search(r"^run_pylint\(\) \{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    assert run_pylint is not None
    body = run_pylint.group(1)
    assert '(cd -- "$dir" && exec env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$ISOLATED_HOME"' in body
    for assignment in ("PYTHONHASHSEED=0", "PYTHONDONTWRITEBYTECODE=1", 'PYTHONPATH="$pythonpath"'):
        assert assignment in body


# -- dynamic: the wrapper run with a fake interpreter ----------------------------------------------------------


def test_each_scope_runs_in_its_fixed_directory_with_an_absolute_rcfile(tmp_path, base_env):
    fake = FakePython(tmp_path)
    caller = tmp_path / "caller"
    caller.mkdir()
    result = run_wrapper("--python", str(fake.path), cwd=caller, env=base_env)
    assert result.returncode == 0, result.stderr
    calls = fake.lint_calls()
    assert [c["cwd"] for c in calls] == [str(REPO), str(TESTS_DIR), str(BACKEND)]
    rcfiles = [[a for a in c["argv"] if a.startswith("--rcfile=")] for c in calls]
    assert rcfiles == [[f"--rcfile={REPO / '.pylintrc'}"], [f"--rcfile={REPO / '.pylintrc'}"],
                       [f"--rcfile={BACKEND / 'pyproject.toml'}"]]
    assert calls[0]["argv"][2:] == [f"--rcfile={REPO / '.pylintrc'}", "--score=n", "--ignore=tests",
                                    "feature_coordinator"]
    assert calls[2]["argv"][2:] == [f"--rcfile={BACKEND / 'pyproject.toml'}", "--score=n", "src/"]
    assert [c["env"]["PYTHONPATH"] for c in calls] == [str(REPO), str(REPO), str(BACKEND / "src")]


def test_the_test_scope_lints_every_test_module_in_byte_order(tmp_path, base_env):
    fake = FakePython(tmp_path)
    env = {**base_env, "LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"}  # a collating locale, where available
    result = run_wrapper("--python", str(fake.path), "coordinator-tests", cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    (call,) = fake.lint_calls()
    expected = [f"./{name}" for name in sorted((p.name for p in TESTS_DIR.glob("*.py")), key=os.fsencode)]
    assert call["argv"][2:] == [f"--rcfile={REPO / '.pylintrc'}", "--score=n", *expected]
    assert len(expected) > 100


def test_the_caller_cannot_influence_the_run(tmp_path, base_env):
    """Same output, status and Pylint invocations from the root, the tests directory and outside the repository,
    under an environment that would change a plain Pylint run."""
    fake = FakePython(tmp_path, status={"coordinator": 8, "coordinator-tests": 16})
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    hostile = {
        **base_env,
        "HOME": str(caller_home), "PYLINTRC": str(tmp_path / "nope.rc"), "PYLINTHOME": str(tmp_path / "plh"),
        "PYTHONPATH": str(tmp_path), "PYTHONHASHSEED": "12345", "PYTHONSAFEPATH": "1", "PYTHONSTARTUP": "/dev/null",
        "VIRTUAL_ENV": str(tmp_path), "CDPATH": f"{tmp_path}:{REPO}", "LC_ALL": "en_US.UTF-8", "FC_SOMETHING": "1",
        "SHELLOPTS": "errexit:noglob",  # bash imports these options from the environment
    }
    outside = tmp_path / "outside"
    outside.mkdir()
    runs = []
    # A relative script path makes the wrapper's own `cd` resolve through CDPATH, unless it clears CDPATH.
    for caller, script in ((REPO, "scripts/lint_python.sh"), (TESTS_DIR, "../../scripts/lint_python.sh"),
                           (outside, str(WRAPPER))):
        before = len(fake.calls())
        result = run_wrapper("--python", str(fake.path), cwd=caller, env=hostile, script=script)
        runs.append((result.returncode, result.stdout, result.stderr, fake.calls()[before:]))
    statuses = {rc for rc, _out, _err, _calls in runs}
    assert statuses == {24}
    assert len({(out, err) for _rc, out, err, _calls in runs}) == 1

    def comparable(calls):
        return [(c["argv"], c["cwd"], {k: v for k, v in c["env"].items() if k != "HOME"}) for c in calls]

    assert comparable(runs[0][3]) == comparable(runs[1][3]) == comparable(runs[2][3])
    for _rc, _out, _err, calls in runs:
        assert len(calls) == 4  # --version + three scopes
        for call in calls:
            # Python adds LC_CTYPE itself only when the C.UTF-8 locale is missing (PEP 538 coercion).
            assert set(call["env"]) - {"LC_CTYPE"} == ALLOWED_ENV
            assert call["env"]["PYTHONHASHSEED"] == "0"
            assert call["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
            assert call["env"]["PATH"] == "/usr/local/bin:/usr/bin:/bin"
            assert call["env"]["LANG"] == "C.UTF-8"
            assert call["env"]["HOME"] != str(caller_home)
            assert call["home_is_empty_dir"]
            assert not Path(call["env"]["HOME"]).exists()  # removed when the wrapper ended
    assert not list((tmp_path / "tmpdir").iterdir())


def test_the_output_names_the_version_scopes_and_statuses_without_machine_paths(tmp_path, base_env):
    fake = FakePython(tmp_path, status={"backend": 4})
    result = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env)
    assert result.returncode == 4
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "## pylint 0.0.0 (fake)",
        "## coordinator: cwd=<repo> PYTHONPATH=<repo> pylint --rcfile=<repo>/.pylintrc --score=n "
        "--ignore=tests feature_coordinator",
        "fake lint of coordinator",
        "## coordinator: exit status 0",
        "## coordinator-tests: cwd=<repo>/feature_coordinator/tests PYTHONPATH=<repo> pylint "
        f"--rcfile=<repo>/.pylintrc --score=n ./*.py ({len(list(TESTS_DIR.glob('*.py')))} files)",
        "fake lint of coordinator-tests",
        "## coordinator-tests: exit status 0",
        "## backend: cwd=<repo>/backend PYTHONPATH=<repo>/backend/src pylint "
        "--rcfile=<repo>/backend/pyproject.toml --score=n src/",
        "fake lint of backend",
        "## backend: exit status 4",
        "## exit status 4",
    ]
    assert str(REPO) not in result.stdout


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({}, 0),
        ({"coordinator": 8, "coordinator-tests": 16}, 24),
        ({"coordinator": 16, "coordinator-tests": 16, "backend": 16}, 16),
        ({"coordinator": 1, "coordinator-tests": 2, "backend": 32}, 35),
        ({"coordinator": 4, "coordinator-tests": 8, "backend": 2}, 14),
    ],
)
def test_the_exit_status_is_the_bitwise_or_of_the_scopes(tmp_path, base_env, status, expected):
    fake = FakePython(tmp_path, status=status)
    result = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env)
    assert result.returncode == expected, result.stderr
    assert len(fake.lint_calls()) == 3  # a Pylint finding never stops the other scopes
    assert result.stdout.splitlines()[-1] == f"## exit status {expected}"


@pytest.mark.parametrize(("scope", "status"), [("coordinator", 137), ("coordinator-tests", 64), ("backend", 130)])
def test_a_status_pylint_does_not_produce_stops_the_run_and_is_returned(tmp_path, base_env, scope, status):
    fake = FakePython(tmp_path, status={"coordinator": 8, scope: status})
    result = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env)
    assert result.returncode == status
    order = list(SCOPE_DIRS)
    assert [c["cwd"] for c in fake.lint_calls()] == [str(SCOPE_DIRS[s]) for s in order[: order.index(scope) + 1]]
    assert "not a Pylint status" in result.stderr


def test_selected_scopes_run_once_each_in_the_fixed_order(tmp_path, base_env):
    fake = FakePython(tmp_path, status={"coordinator": 8, "backend": 16, "coordinator-tests": 4})
    result = run_wrapper("backend", "--python", str(fake.path), "coordinator", "backend", cwd=tmp_path, env=base_env)
    assert result.returncode == 24, result.stderr
    assert [c["cwd"] for c in fake.lint_calls()] == [str(REPO), str(BACKEND)]


def test_the_interpreter_may_be_given_as_a_relative_path_or_a_command_name(tmp_path, base_env):
    fake = FakePython(tmp_path)
    relative = run_wrapper("--python", "./fakepython", "backend", cwd=tmp_path, env=base_env)
    assert relative.returncode == 0, relative.stderr
    by_name = run_wrapper("--python=fakepython", "backend", cwd=REPO,
                          env={**base_env, "PATH": f"{tmp_path}:{base_env['PATH']}"})
    assert by_name.returncode == 0, by_name.stderr
    assert len(fake.lint_calls()) == 2


# -- interpreter selection, in a disposable checkout (independent of this checkout's own .venv) -------------------


def test_without_python_the_repository_venv_is_used(tmp_path, base_env):
    repo = minimal_repo(tmp_path / "repo")
    venv = FakePython(repo / ".venv" / "bin", repo=repo, name="python")
    on_path = FakePython(tmp_path / "bin", repo=repo, name="python3")
    result = run_wrapper("backend", cwd=tmp_path, env={**base_env, "PATH": f"{tmp_path / 'bin'}:{base_env['PATH']}"},
                         script=repo / "scripts" / "lint_python.sh")
    assert result.returncode == 0, result.stderr
    assert [c["cwd"] for c in venv.lint_calls()] == [str(repo / "backend")]
    assert on_path.calls() == []


def test_without_python_or_a_repository_venv_python3_from_path_is_used(tmp_path, base_env):
    repo = minimal_repo(tmp_path / "repo")
    assert not (repo / ".venv").exists()
    on_path = FakePython(tmp_path / "bin", repo=repo, name="python3")
    result = run_wrapper("backend", cwd=tmp_path, env={**base_env, "PATH": f"{tmp_path / 'bin'}:{base_env['PATH']}"},
                         script=repo / "scripts" / "lint_python.sh")
    assert result.returncode == 0, result.stderr
    assert [c["cwd"] for c in on_path.lint_calls()] == [str(repo / "backend")]


@pytest.mark.parametrize("form", ["--python", "--python="])
def test_an_explicit_python_overrides_the_repository_venv_and_python3(tmp_path, base_env, form):
    repo = minimal_repo(tmp_path / "repo")
    venv = FakePython(repo / ".venv" / "bin", repo=repo, name="python")
    on_path = FakePython(tmp_path / "bin", repo=repo, name="python3")
    chosen = FakePython(tmp_path / "chosen", repo=repo, name="python")
    args = [form, str(chosen.path)] if form == "--python" else [f"{form}{chosen.path}"]
    result = run_wrapper(*args, "backend", cwd=tmp_path,
                         env={**base_env, "PATH": f"{tmp_path / 'bin'}:{base_env['PATH']}"},
                         script=repo / "scripts" / "lint_python.sh")
    assert result.returncode == 0, result.stderr
    assert [c["cwd"] for c in chosen.lint_calls()] == [str(repo / "backend")]
    assert venv.calls() == [] and on_path.calls() == []


# -- the temporary HOME (R1) and the caller's shell state (R2) -----------------------------------------------------


@pytest.mark.parametrize("tmpdir", ["t", "./t", "t/../t"])
def test_a_relative_tmpdir_gives_an_absolute_home_that_is_removed_from_any_caller_directory(tmp_path, base_env,
                                                                                            tmpdir):
    fake = FakePython(tmp_path)
    for caller in (tmp_path / "caller-a", tmp_path / "caller-b" / "nested"):
        (caller / "t").mkdir(parents=True)
        before = len(fake.calls())
        result = run_wrapper("--python", str(fake.path), cwd=caller, env={**base_env, "TMPDIR": tmpdir})
        assert result.returncode == 0, result.stderr
        calls = fake.calls()[before:]
        assert len(calls) == 4
        for call in calls:
            home = call["env"]["HOME"]
            assert os.path.isabs(home) and Path(home).parent == (caller / "t").resolve()
            assert call["home_is_empty_dir"]  # checked by the fake in the scope's own working directory
        assert not list((caller / "t").iterdir())


def test_a_tmpdir_that_is_not_a_directory_is_a_usage_error(tmp_path, base_env):
    fake = FakePython(tmp_path)
    result = run_wrapper("--python", str(fake.path), cwd=tmp_path, env={**base_env, "TMPDIR": "missing"})
    assert result.returncode == 32
    assert result.stderr.startswith("lint_python.sh: TMPDIR is not a directory: missing\n")
    assert fake.calls() == []


TRICKY_TEST_FILES = ("test_a.py", "B.py", "c_d.py", "cd.py", ".hidden.py", "UPPER.PY", "notes.txt")


@pytest.mark.parametrize(
    "inherited",
    [
        {"BASHOPTS": "dotglob"},
        {"BASHOPTS": "nocaseglob"},
        {"BASHOPTS": "nullglob:failglob"},
        {"BASHOPTS": "dotglob:nocaseglob:nullglob:failglob:nocasematch:xpg_echo:extglob:globstar"},
        {"SHELLOPTS": "errexit:noglob:keyword"},
        {"SHELLOPTS": "allexport:noclobber"},
        {"POSIXLY_CORRECT": "1"},
        {"GLOBIGNORE": "*/test_a.py:test_a.py"},
        {"GLOBSORT": "-name"},
        {"LC_ALL": "en_US.UTF-8", "LC_COLLATE": "en_US.UTF-8"},
    ],
    ids=lambda d: ",".join(f"{k}={v}" for k, v in d.items()),
)
def test_inherited_shell_state_does_not_change_the_run(tmp_path, base_env, inherited):
    """Bash imports SHELLOPTS and BASHOPTS from the environment; the wrapper normalizes what it depends on."""
    repo = minimal_repo(tmp_path / "repo", TRICKY_TEST_FILES)
    script = repo / "scripts" / "lint_python.sh"
    fake = FakePython(tmp_path / "fake", repo=repo, status={"coordinator": 8, "coordinator-tests": 16})
    clean = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env, script=script)
    clean_calls = fake.calls()
    other = run_wrapper("--python", str(fake.path), cwd=tmp_path, env={**base_env, **inherited}, script=script)
    other_calls = fake.calls()[len(clean_calls):]
    assert (other.returncode, other.stdout, other.stderr) == (clean.returncode, clean.stdout, clean.stderr) == (
        24, clean.stdout, "")

    def comparable(calls):
        return [(c["argv"], c["cwd"], {k: v for k, v in c["env"].items() if k != "HOME"}) for c in calls]

    assert comparable(other_calls) == comparable(clean_calls)
    (tests_call,) = [c for c in other_calls if c["cwd"].endswith("tests") and "--version" not in c["argv"]]
    assert tests_call["argv"][4:] == ["./B.py", "./c_d.py", "./cd.py", "./test_a.py"]  # byte order, *.py only


def test_tracing_and_verbose_input_from_the_environment_are_switched_off_at_once(tmp_path, base_env):
    fake = FakePython(tmp_path)
    clean = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env)
    traced = run_wrapper("--python", str(fake.path), cwd=tmp_path, env={**base_env, "SHELLOPTS": "xtrace:verbose"})
    assert (traced.returncode, traced.stdout) == (clean.returncode, clean.stdout)
    first_two = WRAPPER.read_text(encoding="utf-8").splitlines()[:2]
    assert traced.stderr.splitlines() == [*first_two, "+ set +x +v"]  # only what precedes `set +x +v` itself


@pytest.mark.parametrize("inherited", [{"BASHOPTS": "nocasematch"}, {"BASHOPTS": "xpg_echo"}])
def test_arguments_are_matched_and_echoed_exactly_whatever_the_inherited_options(tmp_path, base_env, inherited):
    fake = FakePython(tmp_path)
    upper = run_wrapper("--python", str(fake.path), "COORDINATOR", cwd=tmp_path, env={**base_env, **inherited})
    assert upper.returncode == 32
    assert upper.stderr.startswith("lint_python.sh: unknown argument: COORDINATOR\n")
    backslash = run_wrapper("--python", str(fake.path), "a\\cb", cwd=tmp_path, env={**base_env, **inherited})
    assert backslash.returncode == 32
    assert backslash.stderr.startswith("lint_python.sh: unknown argument: a\\cb\n")
    assert fake.lint_calls() == []


def test_failglob_from_the_environment_still_reports_an_empty_test_directory_cleanly(tmp_path, base_env):
    repo = minimal_repo(tmp_path / "repo", ())
    fake = FakePython(tmp_path / "fake", repo=repo)
    result = run_wrapper("--python", str(fake.path), "coordinator-tests", cwd=tmp_path,
                         env={**base_env, "BASHOPTS": "failglob"}, script=repo / "scripts" / "lint_python.sh")
    assert result.returncode == 32
    assert result.stderr == (f"lint_python.sh: no Python files in {repo.resolve()}/feature_coordinator/tests\n"
                             "Run with --help for the usage.\n")
    assert fake.lint_calls() == []


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["nonsense"], "unknown argument: nonsense"),
        (["coordinator", "--jobs=4"], "unknown argument: --jobs=4"),
        (["--python"], "--python needs a value"),
        (["--python", ""], "--python needs a value"),
        (["--python="], "unknown argument: --python="),
        (["--python", "/nonexistent/python"], "not an executable interpreter: /nonexistent/python"),
        (["--python", "no-such-interpreter-anywhere"], "interpreter not found: no-such-interpreter-anywhere"),
    ],
)
def test_usage_errors_exit_32_without_running_pylint(tmp_path, base_env, args, message):
    # A working fake python3 on PATH: without the bad argument, the same call would lint.
    fake = FakePython(tmp_path)
    (tmp_path / "python3").symlink_to(fake.path)
    env = {**base_env, "PATH": f"{tmp_path}:{base_env['PATH']}"}
    result = run_wrapper(*args, cwd=tmp_path, env=env)
    assert result.returncode == 32
    assert result.stdout == ""
    assert result.stderr.startswith(f"lint_python.sh: {message}\n")
    assert fake.calls() == []


def test_an_interpreter_without_pylint_is_a_usage_error(tmp_path, base_env):
    fake = FakePython(tmp_path, version_status=1)
    result = run_wrapper("--python", str(fake.path), cwd=tmp_path, env=base_env)
    assert result.returncode == 32
    assert "Pylint is not installed" in result.stderr
    assert fake.lint_calls() == []


def test_help_prints_the_usage(tmp_path, base_env):
    result = run_wrapper("--help", cwd=tmp_path, env=base_env)
    assert result.returncode == 0
    assert result.stdout.startswith("Canonical, deterministic Pylint run")
    assert "Usage: scripts/lint_python.sh [--python PYTHON] [SCOPE...]" in result.stdout
    assert "Exit status:" in result.stdout


def test_other_shells_are_refused(tmp_path, base_env):
    probe = subprocess.run(["sh", "-c", "echo ${BASH_VERSION:-}"], capture_output=True, text=True, check=False)
    if probe.stdout.strip():
        pytest.skip("sh is bash on this host")
    result = subprocess.run(["sh", str(WRAPPER)], cwd=tmp_path, env=base_env, capture_output=True, text=True,
                            timeout=60, check=False)
    assert result.returncode == 32
    assert "run it with bash" in result.stderr


# -- the backend validation scripts -------------------------------------------------------------------------------


def test_validate_sh_lints_with_an_explicit_rcfile_in_the_backend_directory():
    lines = (REPO / "scripts" / "validate.sh").read_text(encoding="utf-8").splitlines()
    cd_line = lines.index('cd "$BACKEND_DIR"')
    (lint_line,) = [i for i, line in enumerate(lines) if "-m pylint" in line]
    assert cd_line < lint_line
    assert lines[lint_line] == (
        'PYTHONPATH="$BACKEND_DIR/src" "$VENV_PYTHON" -m pylint --rcfile="$BACKEND_DIR/pyproject.toml" src/'
    )


def test_validate_build_lints_with_an_explicit_rcfile_in_the_backend_directory(tmp_path, monkeypatch):
    commands: list[tuple[list[str], Path | None]] = []

    def run(command, *, cwd=None, **_env):
        commands.append((command, cwd))

    def run_capture(command, *, cwd=None, **_env):
        commands.append((command, cwd))
        return "", "", 0

    venv = tmp_path / "venv"
    venv.mkdir()
    monkeypatch.setattr(validate_build, "_resolve_paths", lambda: (REPO, BACKEND, venv))
    monkeypatch.setattr(validate_build, "_venv_python", lambda _venv: Path(sys.executable))
    monkeypatch.setattr(validate_build, "_run", run)
    monkeypatch.setattr(validate_build, "_run_capture", run_capture)
    monkeypatch.setattr(sys, "argv", ["validate_build.py", "--json", str(tmp_path / "pylint.json")])
    assert validate_build.main() == 0
    pylint_runs = [(command, cwd) for command, cwd in commands if command[1:3] == ["-m", "pylint"]]
    assert pylint_runs == [
        ([sys.executable, "-m", "pylint", f"--rcfile={BACKEND / 'pyproject.toml'}", "src/"], BACKEND),
        ([sys.executable, "-m", "pylint", f"--rcfile={BACKEND / 'pyproject.toml'}", "--output-format=json", "src/"],
         BACKEND),
    ]
    assert all(cwd == BACKEND for _command, cwd in commands)
