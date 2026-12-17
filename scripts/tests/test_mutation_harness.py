"""scripts/mutation_harness.py on synthetic Git repositories in tmp_path (no Coordinator code).

The pure parts (inventory, JUnit parsing, launch verification, classification, comparison, configuration checks) are
tested directly. The campaigns run the real harness in real bubblewrap sandboxes: one campaign carries a mutant for
every outcome and infrastructure class, further campaigns cover failing and incomplete baselines, a failure that
persists after restoration, fake launchers, deliberately weakened isolation, and a changed original repository.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import mutation_harness as mh

HARNESS = Path(__file__).resolve().parents[1] / "mutation_harness.py"
GIT_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap", path="/usr/bin:/bin"), reason="bubblewrap is not installed")

CALC = '''"""A tiny module under mutation."""
import socket
import subprocess
import sys
import time

CRASH = None
MODE = ""
WRITE = ""
DELAY = 0
OPTIONAL = False
BROKEN_FIXTURE = False
LONG_SOCKET = False


def clamp(value, low, high):
    """Clamp value into [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def label(value):
    """A size label."""
    return "big" if value >= 10 else "small"


def side_effects(root):
    """What some mutants switch on; nothing in the baseline."""
    if WRITE == "untracked":
        (root / "stray.txt").write_text("stray")
    if WRITE == "ignored":
        (root / "debug.log").write_text("ignored")
    if WRITE == "pyc":
        code = f"import sys; sys.path.insert(0, {str(root)!r}); import pkg.calc"
        subprocess.run([sys.executable, "-I", "-c", code], check=True)
    if WRITE == "daemon":   # a detached process in its own session that would outlive the test run
        subprocess.Popen(["sleep", "3599.25"], start_new_session=True)
    if LONG_SOCKET:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(root / ("s" * 120)))
    time.sleep(DELAY)
'''

CONFTEST = '''import ctypes
import os
import resource
import signal

import pytest

from pkg import calc


def pytest_configure(config):
    if calc.MODE == "usage":
        raise pytest.UsageError("mutant: usage error")


def pytest_collection_modifyitems(session, config, items):
    if calc.MODE == "empty":
        items.clear()


def pytest_collection_finish(session):
    if calc.MODE == "internal":
        raise RuntimeError("mutant: internal error")


def pytest_unconfigure(config):
    if calc.CRASH:   # after the JUnit report is complete; never a core dump or a crash report on the host
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
        os.kill(os.getpid(), getattr(signal, calc.CRASH))


@pytest.fixture
def resource_fixture():
    if calc.BROKEN_FIXTURE:
        raise RuntimeError("mutant: broken fixture")
    return 1
'''

TESTS = '''from pathlib import Path

import pytest

from pkg import calc
from pkg.calc import clamp, label

ROOT = Path(__file__).resolve().parents[1]


def test_clamp():
    assert clamp(5, 0, 10) == 5
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_label():
    assert label(3) == "small"


def test_side_effects():
    calc.side_effects(ROOT)


def test_no_crash_requested():
    assert calc.CRASH is None


def test_optional():
    if calc.OPTIONAL:
        pytest.skip("mutant: optional")


def test_fixture(resource_fixture):
    assert resource_fixture == 1


def test_excluded_example():
    assert False, "excluded by the inventory, never run"
'''

FILES = {"pkg/__init__.py": "", "pkg/calc.py": CALC, "tests/conftest.py": CONFTEST, "tests/test_calc.py": TESTS,
         "tests/test_nested.py": "def test_nested():\n    assert True\n", ".gitignore": "__pycache__/\n*.log\n"}
SUITE = ["tests/test_calc.py"]
EXCLUDED = "tests/test_calc.py::test_excluded_example"


def make_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "fixture"]):
        subprocess.run(["git", *args], cwd=root, env=GIT_ENV, check=True, capture_output=True)
    return root


def tree_digest(root: Path) -> str:
    """Every file (including .git) by path and content: the fixture repository must be byte-identical."""
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(os.readlink(path).encode() if path.is_symlink() else path.read_bytes())
    return digest.hexdigest()


def mutant(mutant_id: str, target: str, replacement: str, suites: list[str] | None = None,
           **extra: Any) -> dict[str, Any]:
    return {"id": mutant_id, "file": extra.pop("file", "pkg/calc.py"), "target": target, "replacement": replacement,
            "suites": suites or SUITE, "rationale": f"fixture mutant {mutant_id}", **extra}


def inventory(mutants: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"schema": mh.SCHEMA, "name": "fixture", "security_sensitive": True, "mutants": mutants,
            "exclusions": [{"test": EXCLUDED, "reason": "a deliberately failing example of a documented exclusion"}],
            **extra}


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    """A fixture repository, a fake real HOME with synthetic production-like files, and a protected state dir."""
    home = tmp_path / "home"
    (home / ".config" / "mx-admin-cloud").mkdir(parents=True)
    (home / ".config" / "mx-admin-cloud" / "app.env").write_text("SYNTHETIC=1\n", encoding="utf-8")
    (home / ".local" / "state" / "app").mkdir(parents=True)
    (tmp_path / "prod").mkdir()
    (tmp_path / "prod" / "state.json").write_text("{}", encoding="utf-8")
    repo = make_repo(tmp_path / "repo", FILES)
    return {"tmp": tmp_path, "repo": repo, "home": home, "prod": tmp_path / "prod"}


def config(world: dict[str, Path], name: str, **overrides: Any) -> mh.Config:
    tmp = world["tmp"]
    settings: dict[str, Any] = {"repo": world["repo"], "scratch": tmp / f"s{name}", "python": sys.executable,
                                "evidence": tmp / f"e{name}", "timeout": 30.0, "socket_reserve": 8,
                                "real_homes": (world["home"],), "protect": (world["prod"],)}
    settings.update(overrides)
    return mh.Config(**settings)


def run_campaign(world: dict[str, Path], name: str, mutants: list[dict[str, Any]] | None, *, mode: str = "run",
                 inv: dict[str, Any] | None = None, **overrides: Any) -> tuple[int, dict[str, Any], Path]:
    inv_path = None
    if mode == "run":
        inv_path = world["tmp"] / f"inventory-{name}.json"
        inv_path.write_text(json.dumps(inv or inventory(mutants or [])), encoding="utf-8")
    cfg = config(world, name, inventory=inv_path, **overrides)
    loaded = mh.load_inventory(inv_path) if inv_path else None
    before = tree_digest(world["repo"])
    status = mh.Campaign(cfg, loaded).execute(mode)
    found = json.loads((cfg.evidence / "results.json").read_text(encoding="utf-8"))
    if "before-final-fingerprint" not in cfg.hooks:
        assert tree_digest(world["repo"]) == before, "the original repository must be byte-identical"
        assert found["original_repository"]["identical"]
    return status, found, cfg.evidence


def by_id(results: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {m["id"]: m for m in results["mutants"]}


# -- inventory ---------------------------------------------------------------------------------------------------


def load(tmp_path: Path, data: dict[str, Any]) -> mh.Inventory:
    path = tmp_path / "inv.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return mh.load_inventory(path)


@pytest.mark.parametrize("change, message", [
    (lambda d: d["mutants"].append(dict(d["mutants"][0])), "duplicate mutant ids"),
    (lambda d: d["mutants"][0].update(extra=1), "unknown keys"),
    (lambda d: d["mutants"][0].pop("rationale"), "'rationale'"),
    (lambda d: d["mutants"][0].update(file="../x.py"), "clean relative path"),
    (lambda d: d["mutants"][0].update(file="/abs/x.py"), "clean relative path"),
    (lambda d: d["mutants"][0].update(suites=[]), "'suites'"),
    (lambda d: d["mutants"][0].update(equivalent="yes"), "'equivalent'"),
    (lambda d: d["mutants"][0].update(status="retired"), "'reason'"),
    (lambda d: d["mutants"][0].update(status="superseded", superseded_by="NOPE", reason="r", approval="a"),
     "superseded_by"),
    (lambda d: d.update(security_sensitive="yes"), "security_sensitive"),
    (lambda d: d.update(exclusions=[{"test": "t.py::x"}]), "exclusions"),
])
def test_malformed_inventories_are_refused(tmp_path: Path, change: Any, message: str) -> None:
    data = inventory([mutant("A", "x", "y")])
    change(data)
    with pytest.raises(mh.HarnessError, match=message) as raised:
        load(tmp_path, data)
    assert raised.value.status == mh.EXIT_USAGE


def test_duplicate_mutations_are_reported_and_ineffective_ambiguous_absent_or_unparsable_ones_are_invalid(
        tmp_path: Path) -> None:
    inv = load(tmp_path, inventory([mutant("A", "if value < low:", "if value > low:"),
                                    mutant("B", "if value < low:", "if value > low:"),
                                    mutant("C", "return value", "return value")]))
    assert inv.duplicates() == {"A": ["B"]}
    source = CALC.encode()
    cases = {"return value": ("return value", "ineffective"), "return": ("return None or", "ambiguous: the target "
                                                                                           "occurs 4 times"),
             "no such text": ("x", "not applicable"), "return low": ("return low(", "does not parse")}
    for target, (replacement, why) in cases.items():
        mutated, reason = mh.apply_mutation(source, mh.Mutant("M", "active", "pkg/calc.py", target, replacement,
                                                              ("t",), "r"))
        assert mutated is None and reason.startswith(why), (target, reason)


def test_check_reports_every_problem_read_only(world: dict[str, Path]) -> None:
    data = inventory([mutant("OK", "if value < low:", "if value > low:"), mutant("AMB", "return", "return None or"),
                      mutant("GONE", "x", "y", file="pkg/missing.py"), mutant("SUITE", "value >= 10", "value > 10",
                                                                              suites=["tests/test_none.py"])])
    path = world["tmp"] / "inv.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = tree_digest(world["repo"])
    report = mh.check_inventory(world["repo"], mh.load_inventory(path))
    assert set(report["problems"]) == {"AMB", "GONE", "SUITE"} and tree_digest(world["repo"]) == before


# -- JUnit, launch verification and classification (pure) -----------------------------------------------------------


def junit(tmp_path: Path, cases: list[tuple[str, str]], declared: dict[str, int] | None = None) -> Path:
    body = []
    for name, outcome in cases:
        child = {"failed": "<failure message='x'/>", "error": "<error message='x'/>", "skipped": "<skipped/>"}.get(
            outcome, "")
        body.append(f"<testcase classname='tests.test_calc' name='{name}'>{child}</testcase>")
    counts = declared or {"tests": len(cases), "failures": sum(o == "failed" for _, o in cases),
                          "errors": sum(o == "error" for _, o in cases),
                          "skipped": sum(o == "skipped" for _, o in cases)}
    attrs = " ".join(f"{k}='{v}'" for k, v in counts.items())
    path = tmp_path / "report.xml"
    path.write_text(f"<testsuites><testsuite name='pytest' {attrs}>{''.join(body)}</testsuite></testsuites>",
                    encoding="utf-8")
    return path


def test_parse_junit_detects_incomplete_and_malformed_reports(tmp_path: Path) -> None:
    good = mh.parse_junit(junit(tmp_path, [("a", "passed"), ("b", "failed")]))
    assert not good["problems"] and good["outcomes"] == {"tests.test_calc::a": "passed", "tests.test_calc::b": "failed"}
    bad = mh.parse_junit(junit(tmp_path, [("a", "passed")], {"tests": 2, "failures": 0, "errors": 0, "skipped": 0}))
    assert bad["problems"] and "inconsistent" in bad["problems"][0]
    (tmp_path / "broken.xml").write_text("<testsuites><testsuite", encoding="utf-8")
    assert mh.parse_junit(tmp_path / "broken.xml")["problems"]
    assert mh.parse_junit(tmp_path / "missing.xml")["problems"]


HOST_NS = {name: f"{name}:[1]" for name in (*mh.NAMESPACES, "user")}


def launched(returncode: int | None = 1, *, nonce: str = "n", confirmation: Any = "default",
             launcher: list[dict[str, Any]] | None = None, timed_out: bool = False) -> mh.RunRecord:
    spaces = {f"{name}-namespace": 2 for name in mh.NAMESPACES}
    record = mh.RunRecord("tests", ["python"], returncode=returncode, timed_out=timed_out)
    record.launcher = launcher if launcher is not None else [{"child-pid": 9, **spaces}, {"exit-code": returncode}]
    if confirmation == "default":
        confirmation = {"nonce": nonce, "problems": [],
                        "namespaces": {**{n: f"{n}:[2]" for n in mh.NAMESPACES}, "user": "user:[2]"}}
    record.confirmation = confirmation if isinstance(confirmation, str) else json.dumps(confirmation)
    return record


def test_a_launch_is_verified_by_bubblewraps_status_and_the_confirmation_from_inside() -> None:
    assert not mh.verify_launch(launched(), "n", HOST_NS, True)
    cases = {
        "no child-pid status": launched(launcher=[]),                       # the launcher exited 1, no sandbox
        "exit status mismatch": launched(launcher=[{"child-pid": 9, **{f"{n}-namespace": 2 for n in mh.NAMESPACES}},
                                                   {"exit-code": 0}]),
        "missing confirmation": launched(confirmation=""),
        "two confirmations": launched(confirmation='{"nonce": "n"}{"nonce": "n"}'),
        "foreign nonce": launched(nonce="other"),
        "problem inside": launched(confirmation={"nonce": "n", "problems": ["visible: /x"], "namespaces": {}}),
        "shared namespace": launched(launcher=[{"child-pid": 9, **{f"{n}-namespace": 1 for n in mh.NAMESPACES}},
                                               {"exit-code": 1}]),
    }
    for name, record in cases.items():
        assert mh.verify_launch(record, "n", HOST_NS, True), name
    assert mh.verify_launch(launched(), "n", HOST_NS, False) == ["the sandbox's processes did not terminate"]


def make_run(tmp_path: Path, returncode: int | None, cases: list[tuple[str, str]], **extra: Any) -> mh.RunRecord:
    record = mh.RunRecord("tests", ["python"], returncode=returncode, **extra)
    record.report = mh.parse_junit(junit(tmp_path, cases))
    return record


ALL = frozenset({"tests.test_calc::a", "tests.test_calc::b"})


@pytest.mark.parametrize("returncode, cases, extra, outcome, infra", [
    (0, [("a", "passed"), ("b", "passed")], {}, "SURVIVED", None),
    (1, [("a", "passed"), ("b", "failed")], {}, "KILL-CANDIDATE", None),
    (139, [("a", "passed"), ("b", "failed")], {}, "INFRASTRUCTURE", "abnormal-termination"),   # SIGSEGV after report
    (137, [("a", "passed"), ("b", "failed")], {}, "INFRASTRUCTURE", "abnormal-termination"),   # SIGKILL
    (-11, [("a", "passed"), ("b", "failed")], {}, "INFRASTRUCTURE", "abnormal-termination"),
    (1, [("a", "passed"), ("b", "failed")], {"timed_out": True}, "INFRASTRUCTURE", "timeout"),
    (1, [("a", "passed"), ("b", "failed")], {"problems": ["no confirmation"]}, "INFRASTRUCTURE", "isolation"),
    (1, [("a", "passed"), ("b", "failed")], {"stderr": b"OSError: AF_UNIX path too long"}, "INFRASTRUCTURE",
     "af-unix"),
    (1, [("a", "passed"), ("b", "failed")], {"changes": ["+ pkg/__pycache__"]}, "INFRASTRUCTURE", "filesystem"),
    (2, [("a", "error")], {}, "INFRASTRUCTURE", "collection"),
    (3, [], {}, "INFRASTRUCTURE", "collection"),
    (4, [], {}, "INFRASTRUCTURE", "collection"),
    (5, [], {}, "INFRASTRUCTURE", "collection"),
    (1, [("a", "passed"), ("b", "passed")], {}, "INFRASTRUCTURE", "collection"),               # inconsistent
    (0, [("a", "passed"), ("b", "failed")], {}, "INFRASTRUCTURE", "collection"),               # inconsistent
    (0, [("a", "passed"), ("b", "skipped")], {}, "INCONCLUSIVE", None),
    (0, [("a", "passed")], {}, "INCONCLUSIVE", None),                                          # a test went missing
    (1, [("a", "error"), ("b", "failed")], {}, "INCONCLUSIVE", None),
])
def test_judge_never_counts_infrastructure_or_incomplete_evidence_as_a_kill(
        tmp_path: Path, returncode: int, cases: list[tuple[str, str]], extra: dict[str, Any], outcome: str,
        infra: str | None) -> None:
    verdict = mh.judge(make_run(tmp_path, returncode, cases, **extra), ALL)
    assert verdict.outcome == outcome and (verdict.classes[0] if verdict.classes else None) == infra, verdict
    assert len(verdict.classes) <= 1, verdict      # each case shows exactly one infrastructure signal


def test_classify_needs_the_restored_copy_to_pass_again() -> None:
    candidate = mh.Verdict("KILL-CANDIDATE", "1 failed", failing=("tests.test_calc::b",))
    assert mh.classify(candidate, mh.Verdict("SURVIVED", "ok"))[0] == "KILLED"
    assert mh.classify(candidate, mh.Verdict("KILL-CANDIDATE", "still failing"))[:2] == ("INCONCLUSIVE", None)
    assert mh.classify(candidate, mh.Verdict("INFRASTRUCTURE", "x", ("timeout",)))[:2] == ("INFRASTRUCTURE", "timeout")
    assert mh.classify(candidate, None)[0] == "INCONCLUSIVE"
    assert mh.classify(mh.Verdict("INFRASTRUCTURE", "x", ("isolation",)), None)[:2] == ("INFRASTRUCTURE", "isolation")


# -- comparison (R6 / MC3) ------------------------------------------------------------------------------------------


def results(*mutants: dict[str, Any], acceptable: bool = True) -> dict[str, Any]:
    full = [{"status": "active", "file": "pkg/calc.py", "target": f"t-{m['id']}", "retargets": None, **m}
            for m in mutants]
    return {"schema": mh.RESULTS_SCHEMA, "acceptable_as_evidence": acceptable, "exit_status": 0, "partial": False,
            "mutants": full}


def test_compare_requires_equivalent_inventories_and_a_preserved_kill_set() -> None:
    before = results({"id": "A", "outcome": "KILLED"}, {"id": "B", "outcome": "SURVIVED"})
    moved = {"file": "pkg/limits.py",
             "retargets": {"from": {"file": "pkg/calc.py", "target": "t-A"}, "reason": "moved"}}
    same = mh.compare(before, results({"id": "A", "outcome": "KILLED", **moved}, {"id": "B", "outcome": "KILLED"}))
    assert same["passed"] and same["retargeted"] == ["A"] and same["kill_set_after"] == ["A", "B"]
    for lost_as in ("SURVIVED", "INVALID", "INCONCLUSIVE", "INFRASTRUCTURE"):
        report = mh.compare(before, results({"id": "A", "outcome": lost_as}, {"id": "B", "outcome": "SURVIVED"}))
        assert not report["passed"] and report["lost_kills"] == [{"id": "A", "after": lost_as}], lost_as
    dropped = mh.compare(before, results({"id": "B", "outcome": "SURVIVED"}, {"id": "C", "outcome": "KILLED"}))
    assert dropped["missing"] == ["A"] and dropped["added"] == ["C"] and not dropped["inventories_equivalent"]
    silent = mh.compare(before, results({"id": "A", "outcome": "KILLED", "file": "pkg/limits.py"},
                                        {"id": "B", "outcome": "SURVIVED"}))
    assert silent["unexplained_target_changes"] == ["A"] and not silent["passed"]
    superseded = mh.compare(before, results(
        {"id": "A", "outcome": None, "status": "superseded", "superseded_by": "B", "reason": "r", "approval": "op"},
        {"id": "B", "outcome": "KILLED"}))
    assert superseded["passed"] and superseded["accounted_by_supersession_or_retirement"][0]["id"] == "A"
    retired = mh.compare(before, results({"id": "A", "outcome": None, "status": "retired", "reason": "removed",
                                          "approval": "D-99"}, {"id": "B", "outcome": "SURVIVED"}))
    assert retired["passed"]
    unusable = mh.compare(before, results({"id": "A", "outcome": "KILLED"}, {"id": "B", "outcome": "SURVIVED"},
                                          acceptable=False))
    assert not unusable["passed"] and unusable["problems"]


# -- configuration (no sandbox needed) ------------------------------------------------------------------------------


def test_unsafe_scratch_and_evidence_locations_are_refused(world: dict[str, Path]) -> None:
    repo, tmp = world["repo"], world["tmp"]
    cases = {"inside the repository": {"scratch": repo / "scratch"},
             "evidence inside the repository": {"evidence": repo / ".git" / "evidence"},
             "inside a protected path": {"scratch": world["prod"] / "s"},
             "inside the real HOME's state": {"evidence": world["home"] / ".local" / "state" / "e"},
             "evidence inside the scratch": {"scratch": tmp / "both", "evidence": tmp / "both" / "e"},
             "relative": {"scratch": Path("relative/s")}, "contains HOME": {"scratch": tmp}}
    for name, override in cases.items():
        with pytest.raises(mh.HarnessError):
            mh.validate(config(world, "x", **override))
        assert not (repo / "scratch").exists(), name
    (tmp / "used").mkdir()
    (tmp / "used" / "old.json").write_text("{}", encoding="utf-8")
    with pytest.raises(mh.HarnessError, match="never overwritten"):
        mh.validate(config(world, "x", evidence=tmp / "used"))


def test_a_scratch_path_too_long_for_af_unix_sockets_is_refused_before_anything_runs(world: dict[str, Path]) -> None:
    long_scratch = world["tmp"] / ("x" * 80)
    with pytest.raises(mh.HarnessError, match="AF_UNIX") as raised:
        mh.validate(config(world, "x", scratch=long_scratch, socket_reserve=mh.SOCKET_RESERVE))
    assert raised.value.status == mh.EXIT_REFUSED and not long_scratch.exists()


def test_a_dirty_repository_is_refused_and_both_fingerprints_are_kept(world: dict[str, Path]) -> None:
    (world["repo"] / "untracked.py").write_text("x = 1\n", encoding="utf-8")
    status, found, evidence = run_campaign(world, "dirty", [mutant("K", "if value < low:", "if value > low:")])
    assert status == mh.EXIT_REFUSED and "dirty" in found["refused"] and "mutants" not in found
    assert (evidence / "original-fingerprint-before.json").is_file()
    assert (evidence / "original-fingerprint-after.json").is_file()


def test_git_queries_never_write_the_repositorys_index(world: dict[str, Path]) -> None:
    """D5: the harness's Git commands may not write a (possibly shared) Git directory, even when a file is stat-dirty,
    where `git diff` rewrites the index despite GIT_OPTIONAL_LOCKS=0."""
    repo = world["repo"]
    calc = repo / "pkg" / "calc.py"
    os.utime(calc, (calc.stat().st_atime + 7, calc.stat().st_mtime + 7))   # same content, different stat data
    control = world["tmp"] / "control"
    shutil.copytree(repo, control)
    os.utime(control / "pkg" / "calc.py", (calc.stat().st_atime, calc.stat().st_mtime))
    index = (control / ".git" / "index").read_bytes()
    subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=control, env={**GIT_ENV, "GIT_OPTIONAL_LOCKS": "0"},
                   check=True, capture_output=True)
    assert (control / ".git" / "index").read_bytes() != index, "positive control: plain git diff rewrites the index"
    before = tree_digest(repo)
    mh.repo_fingerprint(repo)
    mh.source_manifest(repo, allow_dirty=False)
    mh.validate(config(world, "idx"))
    assert tree_digest(repo) == before


def test_the_harness_is_independent_and_machine_neutral() -> None:
    source = HARNESS.read_text(encoding="utf-8")
    imported = {alias.name.split(".")[0] for node in ast.walk(ast.parse(source))
                if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in getattr(node, "names", [])}
    imported |= {node.module.split(".")[0] for node in ast.walk(ast.parse(source))
                 if isinstance(node, ast.ImportFrom) and node.module}
    assert "feature_coordinator" not in imported
    for text in (source, Path(__file__).read_text(encoding="utf-8")):
        machine_path = re.compile(r"(?<![\w.])/(home|media|mnt|Users)/\w")    # an absolute path of this machine
        assert not machine_path.search(text), machine_path.search(text)
        for forbidden in ("spy" + "der", "#" + "104", "i" + "104", "worktree" + "s/"):
            assert forbidden not in text, forbidden


def test_check_and_compare_work_from_any_working_directory(world: dict[str, Path]) -> None:
    elsewhere = world["tmp"] / "elsewhere"
    elsewhere.mkdir()
    path = world["tmp"] / "inv.json"
    path.write_text(json.dumps(inventory([mutant("K", "if value < low:", "if value > low:")])), encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(world["home"]), "LANG": "C.UTF-8"}
    check = subprocess.run([sys.executable, "-I", "-B", str(HARNESS), "check", "--repo", str(world["repo"]),
                            "--inventory", str(path)], cwd=elsewhere, env=env, capture_output=True, check=False)
    assert check.returncode == 0 and json.loads(check.stdout)["problems"] == {}
    relative = subprocess.run([sys.executable, "-I", "-B", str(HARNESS), "check", "--repo", "repo", "--inventory",
                               str(path)], cwd=world["tmp"], env=env, capture_output=True, check=False)
    assert relative.returncode == mh.EXIT_USAGE and b"absolute" in relative.stderr
    for name in ("before", "after"):
        (world["tmp"] / f"{name}.json").write_text(json.dumps(results({"id": "A", "outcome": "KILLED"})),
                                                   encoding="utf-8")
    out = world["tmp"] / "comparison.json"
    compared = subprocess.run([sys.executable, "-I", "-B", str(HARNESS), "compare", "--before",
                               str(world["tmp"] / "before.json"), "--after", str(world["tmp"] / "after.json"),
                               "--out", str(out)], cwd=elsewhere, env=env, capture_output=True, check=False)
    assert compared.returncode == 0 and json.loads(out.read_text(encoding="utf-8"))["kill_set_preserved"]
    missing = subprocess.run([sys.executable, "-I", "-B", str(HARNESS), "compare", "--before",
                              str(world["tmp"] / "none.json"), "--after", str(world["tmp"] / "after.json"),
                              "--out", str(world["tmp"] / "never.json")], cwd=elsewhere, env=env, capture_output=True,
                             check=False)
    assert missing.returncode == mh.EXIT_USAGE and b"unreadable results" in missing.stderr
    assert b"Traceback" not in missing.stderr and not (world["tmp"] / "never.json").exists()
    assert sorted(p.name for p in elsewhere.iterdir()) == []


# -- campaigns in real sandboxes ------------------------------------------------------------------------------------

EVERY_OUTCOME = [
    mutant("KILL", "if value < low:", "if value > low:"),
    mutant("KILL-DUP", "if value < low:", "if value > low:"),
    mutant("SURVIVE", "value >= 10", "value > 10"),
    mutant("EQUIV", "    return value\n", "    return (value)\n", equivalent={"reason": "parentheses only"}),
    mutant("INV-SYNTAX", "    return value\n", "    return value(\n"),
    mutant("INV-AMBIGUOUS", "return", "return None or"),
    mutant("INV-ABSENT", "no such text", "x"),
    mutant("INV-INEFFECTIVE", "return low", "return low"),
    mutant("INV-IMPORT", '"""A tiny module under mutation."""', 'raise RuntimeError("unimportable")'),
    mutant("COLLECT", "def label(value):", "def label_renamed(value):"),
    mutant("SEGV", "CRASH = None", 'CRASH = "SIGSEGV"'),
    mutant("SIGKILL", "CRASH = None", 'CRASH = "SIGKILL"'),
    mutant("TIMEOUT", "DELAY = 0", "DELAY = 600"),
    mutant("PYC-I", 'WRITE = ""', 'WRITE = "pyc"'),
    mutant("UNTRACKED", 'WRITE = ""', 'WRITE = "untracked"'),
    mutant("IGNORED", 'WRITE = ""', 'WRITE = "ignored"'),
    mutant("DAEMON", 'WRITE = ""', 'WRITE = "daemon"'),
    mutant("AF-UNIX", "LONG_SOCKET = False", "LONG_SOCKET = True"),
    mutant("STATUS3", 'MODE = ""', 'MODE = "internal"'),
    mutant("STATUS4", 'MODE = ""', 'MODE = "usage"'),
    mutant("STATUS5", 'MODE = ""', 'MODE = "empty"'),
    mutant("SKIP", "OPTIONAL = False", "OPTIONAL = True"),
    mutant("SETUP-ERROR", "BROKEN_FIXTURE = False", "BROKEN_FIXTURE = True"),
    mutant("NESTED", "if value > high:", "if value >= high:", suites=["tests/test_nested.py"]),
    {"id": "RETIRED", "status": "retired", "file": "pkg/calc.py", "target": "x", "replacement": "y", "suites": SUITE,
     "rationale": "an example", "reason": "the behaviour was removed", "approval": "fixture decision"},
]
EXPECTED = {
    "KILL": ("KILLED", None), "KILL-DUP": ("KILLED", None), "SURVIVE": ("SURVIVED", None),
    "EQUIV": ("SURVIVED", None), "INV-SYNTAX": ("INVALID", None), "INV-AMBIGUOUS": ("INVALID", None),
    "INV-ABSENT": ("INVALID", None), "INV-INEFFECTIVE": ("INVALID", None), "INV-IMPORT": ("INVALID", None),
    "COLLECT": ("INFRASTRUCTURE", "collection"), "SEGV": ("INFRASTRUCTURE", "abnormal-termination"),
    "SIGKILL": ("INFRASTRUCTURE", "abnormal-termination"), "TIMEOUT": ("INFRASTRUCTURE", "timeout"),
    "PYC-I": ("INFRASTRUCTURE", "filesystem"), "UNTRACKED": ("INFRASTRUCTURE", "filesystem"),
    "IGNORED": ("INFRASTRUCTURE", "filesystem"), "DAEMON": ("SURVIVED", None), "AF-UNIX": ("INFRASTRUCTURE", "af-unix"),
    "STATUS3": ("INFRASTRUCTURE", "collection"), "STATUS4": ("INFRASTRUCTURE", "collection"),
    "STATUS5": ("INFRASTRUCTURE", "collection"), "SKIP": ("INCONCLUSIVE", None), "SETUP-ERROR": ("INCONCLUSIVE", None),
    "NESTED": ("INCONCLUSIVE", None), "RETIRED": (None, None),
}


@needs_bwrap
def test_one_campaign_classifies_every_outcome_and_infrastructure_class(world: dict[str, Path]) -> None:
    inv = inventory(EVERY_OUTCOME, unsupported_suites=[{"suite": "tests/test_nested.py",
                                                        "reason": "stands for a suite that needs nested bubblewrap"}])
    status, found, evidence = run_campaign(world, "all", None, inv=inv, workers=3, timeout=20.0)
    outcomes = {key: (m["outcome"], m.get("infrastructure_class")) for key, m in by_id(found).items()}
    assert outcomes == EXPECTED
    assert status == mh.EXIT_UNRESOLVED and not found["acceptable_as_evidence"]
    assert found["kill_set"] == ["KILL", "KILL-DUP"]
    assert found["survivors"] == {"equivalent": ["EQUIV"], "undispositioned": ["DAEMON", "SURVIVE"]}
    for pid in (name for name in os.listdir("/proc") if name.isdigit()):   # the detached process died with its sandbox
        try:
            assert b"3599.25" not in Path(f"/proc/{pid}/cmdline").read_bytes(), f"process {pid} escaped the sandbox"
        except OSError:
            pass
    assert found["inventory"]["duplicates"] == {"KILL": ["KILL-DUP"]}
    assert found["infrastructure_counts"] == {"timeout": 1, "isolation": 0, "abnormal-termination": 2, "af-unix": 1,
                                              "filesystem": 3, "collection": 4}
    assert all(p["passed"] for p in found["preflight"].values())
    assert all(r["ok"] for r in found["baseline_before"] + found["baseline_after"])
    assert all(found["copies_restored"].values())
    mutants = evidence / "mutants"
    for key in ("INV-SYNTAX", "INV-AMBIGUOUS", "INV-ABSENT", "INV-INEFFECTIVE", "NESTED"):
        assert not (mutants / key / "2-tests").exists(), f"{key} must never run"
    assert not (mutants / "INV-IMPORT" / "2-tests").exists() and (mutants / "INV-IMPORT" / "1-import").is_dir()
    for key, (outcome, _) in EXPECTED.items():
        if outcome == "INFRASTRUCTURE":   # no automatic retry: exactly one import check and one test run
            assert sorted(p.name for p in (mutants / key).iterdir()) == ["1-import", "2-tests", "mutation.diff"], key
    assert sorted(p.name for p in (mutants / "KILL").iterdir()) == ["1-import", "2-tests", "3-repeat-tests",
                                                                   "4-restored-tests", "mutation.diff"]
    segv = json.loads((mutants / "SEGV" / "2-tests" / "launch.json").read_text(encoding="utf-8"))
    report = mh.parse_junit(mutants / "SEGV" / "2-tests" / "junit.xml")
    assert segv["exit"] == 128 + 11 and report["counts"]["failed"] == 1 and not report["problems"]
    timeout = json.loads((mutants / "TIMEOUT" / "2-tests" / "launch.json").read_text(encoding="utf-8"))
    assert timeout["timed_out"] and not timeout["isolation_problems"]          # killed and reaped
    assert any("__pycache__" in c for c in by_id(found)["PYC-I"]["runs"][-1]["filesystem_changes"])
    basetemps = set()
    for worker in range(3):
        command = json.loads((evidence / "baseline-before" / f"w{worker}" / "S1" / "2-tests" / "command.json")
                             .read_text(encoding="utf-8"))
        basetemps |= {a for a in command["argv"] if a.startswith("--basetemp=")}
        assert "--deselect" in command["argv"] and EXCLUDED in command["argv"]
    assert len(basetemps) == 3, "every worker has its own basetemp"


@needs_bwrap
@pytest.mark.parametrize("tests, reason", [
    ("def test_fails():\n    assert False\n", "a failing baseline"),
    ("", "an empty baseline"),
    ("import pytest\n\n\ndef test_skipped():\n    pytest.skip('not here')\n", "a skipped baseline test"),
])
def test_an_unusable_baseline_aborts_before_any_mutant(world: dict[str, Path], tests: str, reason: str) -> None:
    (world["repo"] / "tests" / "test_base.py").write_text(tests, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=world["repo"], env=GIT_ENV, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=world["repo"], env=GIT_ENV, check=True)
    inv = inventory([mutant("K", "if value < low:", "if value > low:", suites=["tests/test_base.py"])])
    del inv["exclusions"]       # its test is outside this selection (an exclusion must name a collected test)
    status, found, evidence = run_campaign(world, "base", None, inv=inv)
    assert status == mh.EXIT_BASELINE, reason
    assert "no mutant was applied" in found["aborted"] and not (evidence / "mutants").exists()


@needs_bwrap
def test_an_exclusion_that_names_no_collected_test_is_refused(world: dict[str, Path]) -> None:
    inv = inventory([mutant("K", "if value < low:", "if value > low:")])
    inv["exclusions"] = [{"test": "tests/test_calc.py::test_does_not_exist", "reason": "stale"}]
    status, found, evidence = run_campaign(world, "stale", None, inv=inv)
    assert status == mh.EXIT_BASELINE and "do not collect" in found["refused"]
    assert not (evidence / "mutants").exists()


@needs_bwrap
def test_a_failure_that_persists_after_restoration_is_inconclusive(tmp_path: Path) -> None:
    files = {"pkg/__init__.py": "", "pkg/a.py": "VALUE = 1\n", "pkg/b.py": "OTHER = 2\n",
             "tests/test_order.py": "from pathlib import Path\n\nimport pkg.a\n\n"
                                    "ROOT = Path(__file__).resolve().parents[1]\n\n\n"
                                    "def test_a_is_not_newer_than_b():\n"
                                    "    assert (ROOT / 'pkg/a.py').stat().st_mtime_ns <= "
                                    "(ROOT / 'pkg/b.py').stat().st_mtime_ns\n"}
    (tmp_path / "home").mkdir()
    (tmp_path / "prod").mkdir()
    world = {"tmp": tmp_path, "repo": make_repo(tmp_path / "repo", files), "home": tmp_path / "home",
             "prod": tmp_path / "prod"}
    inv = {"schema": mh.SCHEMA, "name": "order", "security_sensitive": True,
           "mutants": [mutant("M", "VALUE = 1", "VALUE = 3", ["tests/test_order.py"], file="pkg/a.py")]}
    status, found, _ = run_campaign(world, "order", None, inv=inv)
    assert by_id(found)["M"]["outcome"] == "INCONCLUSIVE" and "persists" in by_id(found)["M"]["detail"]
    assert status == mh.EXIT_FAILED and not all(r["ok"] for r in found["baseline_after"])


FAKE_LAUNCHER = '''#!{python}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
boot = json.loads(args[-1])
target = Path(boot.get("cwd", "/nonexistent")) / "pkg" / "calc.py"
mutated = target.is_file() and b"FAKE-LAUNCH" in target.read_bytes()
if mutated and any(a.startswith("--junitxml") for a in boot.get("argv", [])):
    if {mode!r} == "exit1":
        sys.exit(1)        # the launcher fails without starting anything (bubblewrap's setup failure status)
    args[-2] = "import json, os, sys; a = json.loads(sys.argv[1]); os.execv(a['argv'][0], a['argv'])"
os.execv("{bwrap}", ["{bwrap}", *args])
'''


@needs_bwrap
@pytest.mark.parametrize("mode", ["exit1", "no-confirmation"])
def test_a_launch_without_established_isolation_is_infrastructure_never_killed(world: dict[str, Path],
                                                                               mode: str) -> None:
    launcher = world["tmp"] / f"fake-{mode}"
    launcher.write_text(FAKE_LAUNCHER.format(python=sys.executable, mode=mode,
                                             bwrap=shutil.which("bwrap", path="/usr/bin:/bin")), encoding="utf-8")
    launcher.chmod(0o755)
    kill = mutant("FAKE", "if value < low:", "if value > low:  # FAKE-LAUNCH")
    status, found, evidence = run_campaign(world, mode, [kill], bwrap=str(launcher))
    result = by_id(found)["FAKE"]
    assert (result["outcome"], result["infrastructure_class"]) == ("INFRASTRUCTURE", "isolation"), result
    assert status == mh.EXIT_UNRESOLVED
    if mode == "no-confirmation":     # the tests did run and fail inside a real sandbox: still never KILLED
        report = mh.parse_junit(evidence / "mutants" / "FAKE" / "2-tests" / "junit.xml")
        assert report["counts"]["failed"] == 1 and not report["problems"]


@needs_bwrap
@pytest.mark.parametrize("weakening, failing", [
    ("keep-env", "environment"), ("share-net", "network"), ("share-pid", "filesystem"),
    ("writable-root", "filesystem"), ("expose-home", "filesystem"), ("expose-protected", "production-state"),
])
def test_each_canary_fails_when_its_isolation_is_missing_and_nothing_runs(world: dict[str, Path], weakening: str,
                                                                          failing: str) -> None:
    status, found, evidence = run_campaign(world, weakening, [mutant("K", "if value < low:", "if value > low:")],
                                           weaken=frozenset({weakening}))
    assert status == mh.EXIT_REFUSED and "no mutant was executed" in found["refused"]
    classes = json.loads((evidence / "preflight" / "w0" / "preflight.json").read_text(encoding="utf-8"))["classes"]
    assert not classes[failing]["ok"], classes[failing]
    assert not (evidence / "mutants").exists() and "baseline_before" not in found and "mutants" not in found
    if weakening == "expose-home":
        assert not classes["production-state"]["ok"]


@needs_bwrap
def test_the_preflight_report_shows_all_four_isolation_classes(world: dict[str, Path]) -> None:
    status, found, evidence = run_campaign(world, "pre", None, mode="preflight")
    assert status == mh.EXIT_OK and found["preflight"]["w0"]["passed"]
    detail = json.loads((evidence / "preflight" / "w0" / "preflight.json").read_text(encoding="utf-8"))
    checks = {c["check"]: c for cls in detail["classes"].values() for c in cls["checks"]}
    assert any(name.startswith("the real-HOME sentinel") and c["ok"] for name, c in checks.items())
    assert checks[f"{world['prod']} is invisible"]["ok"] and checks[f"{world['repo']} is invisible"]["ok"]
    assert checks["only the loopback interface"]["ok"]
    assert checks["no endpoint outside the sandbox received anything"]["ok"]
    assert checks["the parent's canary variables are absent"]["ok"] and checks["no write in /usr"]["ok"]
    assert not list(world["home"].glob(".mutation-harness-sentinel-*")), "the sentinels are removed"


@needs_bwrap
def test_a_changed_original_repository_fails_the_run(world: dict[str, Path]) -> None:
    def touch(repo: Path) -> None:
        (repo / "late.log").write_text("ignored, but not the same repository\n", encoding="utf-8")
    status, found, _ = run_campaign(world, "late", [mutant("K", "if value < low:", "if value > low:")],
                                    hooks={"before-final-fingerprint": touch})
    assert status == mh.EXIT_FAILED and not found["original_repository"]["identical"]
    assert "changed" in found["aborted"]


@needs_bwrap
def test_kill_sets_are_compared_across_a_relocation(world: dict[str, Path]) -> None:
    before_inv = [mutant("CLAMP-LOW", "if value < low:", "if value > low:"),
                  mutant("LABEL", "value >= 10", "value > 10")]
    _, before, _ = run_campaign(world, "before", before_inv, workers=2)
    moved = CALC.replace('''def clamp(value, low, high):
    """Clamp value into [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value
''', "from pkg.limits import clamp  # noqa: F401  (moved)\n")
    limits = 'def clamp(value, low, high):\n    """Moved."""\n    if value < low:\n        return low\n' \
             '    if value > high:\n        return high\n    return value\n'
    (world["repo"] / "pkg" / "calc.py").write_text(moved, encoding="utf-8")
    (world["repo"] / "pkg" / "limits.py").write_text(limits, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=world["repo"], env=GIT_ENV, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "move"], cwd=world["repo"], env=GIT_ENV, check=True)
    retarget = {"from": {"file": "pkg/calc.py", "target": "if value < low:"}, "reason": "clamp moved to limits"}
    after_inv = [mutant("CLAMP-LOW", "if value < low:", "if value > low:", file="pkg/limits.py", retargets=retarget),
                 mutant("LABEL", "value >= 10", "value > 10")]
    _, after, _ = run_campaign(world, "after", after_inv, workers=2)
    report = mh.compare(before, after)
    assert report["passed"] and report["retargeted"] == ["CLAMP-LOW"] and report["kill_set_after"] == ["CLAMP-LOW"]
    weakened = [mutant("CLAMP-LOW", '"""Moved."""', '"""Moved, unchanged."""', file="pkg/limits.py",
                       retargets=retarget), mutant("LABEL", "value >= 10", "value > 10")]
    _, lost, _ = run_campaign(world, "lost", weakened)
    report = mh.compare(before, lost)
    assert not report["passed"] and report["lost_kills"] == [{"id": "CLAMP-LOW", "after": "SURVIVED"}]
