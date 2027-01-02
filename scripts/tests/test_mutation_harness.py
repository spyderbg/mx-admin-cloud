"""scripts/mutation_harness.py on synthetic Git repositories in tmp_path (no Coordinator code).

The pure parts (inventory, JUnit parsing, launch verification, classification, the access to sandbox-writable paths,
test identities, comparison, configuration checks) are tested directly. The campaigns run the real harness in real
bubblewrap sandboxes: one campaign carries a mutant for every outcome that lets a campaign continue; one campaign per
infrastructure class shows that the first infrastructure failure stops the campaign; further campaigns cover that stop
with parallel workers, sandbox-substituted paths (containment), failing, incomplete and inconsistent baselines, a
failure that persists after restoration, fake launchers, deliberately weakened isolation, and a changed original
repository. Every path a sandbox redirects the harness to is a synthetic decoy in tmp_path.
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

import ast
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _pytest.junitxml import bin_xml_escape, mangle_test_address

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
ESCAPE = ""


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
import shutil
import signal
from pathlib import Path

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


def escape(config, kind, decoy):
    """After the report is written: substitute a path that the harness reads, restores or removes afterwards."""
    report = Path(config.option.xmlpath)
    scratch = report.parents[1]
    if kind == "links":   # inside the sandbox's own HOME and /tmp: removed later, never followed
        os.symlink(decoy, Path(os.environ["HOME"]) / "escape")
        os.symlink(decoy, "/tmp/escape")
    elif kind == "report-dir":
        shutil.rmtree(report.parent)
        os.symlink(decoy, report.parent)
    elif kind == "report-file":
        report.unlink()
        os.symlink(f"{decoy}/report.xml", report)
    elif kind == "report-fifo":
        report.unlink()
        os.mkfifo(report)
    elif kind == "parent":
        shutil.rmtree(scratch / "r" / "pkg")
        os.symlink(f"{decoy}/pkg", scratch / "r" / "pkg")
    elif kind == "root":
        shutil.rmtree(scratch / "r")
        os.symlink(decoy, scratch / "r")
    elif kind == "root-swap":     # the same content in another directory
        shutil.copytree(scratch / "r", scratch / "r.new", symlinks=True)
        shutil.rmtree(scratch / "r")
        os.rename(scratch / "r.new", scratch / "r")
    elif kind == "scratch-part":
        shutil.rmtree(scratch / "h")
        os.symlink(decoy, scratch / "h")


def pytest_unconfigure(config):
    if calc.ESCAPE:
        escape(config, *calc.ESCAPE.split("|", 1))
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
MARKER = "DECOY-" + "SENTINEL"
FORGED_REPORT = ("<testsuites><testsuite name='pytest' tests='1' failures='0' errors='0' skipped='0'>"
                 f"<testcase classname='tests.test_calc' name='{MARKER}'/></testsuite></testsuites>")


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


def make_decoy(root: Path) -> dict[str, str]:
    """Synthetic files outside every scratch directory that a substituted path would lead the harness to: a forged
    passing report and a module where a restoration would write."""
    for rel, text in {"report.xml": FORGED_REPORT, "pkg/__init__.py": "", "pkg/calc.py": f"# {MARKER}\n"}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return decoy_state(root)


def decoy_state(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
            for p in sorted(root.rglob("*"))}


def mutant(mutant_id: str, target: str, replacement: str, suites: list[str] | None = None,
           **extra: Any) -> dict[str, Any]:
    return {"id": mutant_id, "file": extra.pop("file", "pkg/calc.py"), "target": target, "replacement": replacement,
            "suites": suites or SUITE, "rationale": f"fixture mutant {mutant_id}", **extra}


def inventory(mutants: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"schema": mh.SCHEMA, "name": "fixture", "security_sensitive": True, "mutants": mutants,
            "exclusions": [{"test": EXCLUDED, "reason": "a deliberately failing example of a documented exclusion"}],
            **extra}


def small_world(tmp_path: Path, files: dict[str, str]) -> dict[str, Path]:
    (tmp_path / "home").mkdir()
    (tmp_path / "prod").mkdir()
    return {"tmp": tmp_path, "repo": make_repo(tmp_path / "repo", files), "home": tmp_path / "home",
            "prod": tmp_path / "prod"}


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
                 inv: dict[str, Any] | None = None, confirmed: bool = True,
                 **overrides: Any) -> tuple[int, dict[str, Any], Path]:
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
    sandboxes = found.get("sandboxes", {})
    if confirmed:
        assert sandboxes.get("launched") == sandboxes.get("confirmed_terminated"), sandboxes
        assert not sandboxes.get("running") and not sandboxes.get("unconfirmed"), sandboxes
        assert not live_processes(cfg.scratch), "no sandboxed process may outlive its campaign"
    return status, found, cfg.evidence


def live_processes(scratch: Path) -> list[str]:
    """Processes whose command line names the campaign's scratch directory (every sandboxed test run does)."""
    found = []
    for pid in (name for name in os.listdir("/proc") if name.isdigit()):
        try:
            if str(scratch).encode() in Path(f"/proc/{pid}/cmdline").read_bytes():
                found.append(pid)
        except OSError:
            pass
    return found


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
    (lambda d: d["mutants"][0].update(retargets={"from": {"file": "a.py", "target": "x"}, "reason": "moved"}),
     "retargets"),            # the previous replacement must be named too
    (lambda d: d.update(security_sensitive="yes"), "security_sensitive"),
    (lambda d: d.update(exclusions=[{"test": "t.py::x"}]), "exclusions"),
    (lambda d: d["exclusions"].append(dict(d["exclusions"][0])), "twice"),
    (lambda d: d.update(coverage_reductions=[{"test": "t.py", "reason": "no approval"}]), "coverage_reductions"),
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


def test_parse_junit_detects_incomplete_malformed_and_entity_declaring_reports(tmp_path: Path) -> None:
    good = mh.parse_junit(junit(tmp_path, [("a", "passed"), ("b", "failed")]))
    assert not good["problems"] and good["outcomes"] == {"tests.test_calc::a": "passed", "tests.test_calc::b": "failed"}
    assert mh.parse_junit(junit(tmp_path, [("a", "passed")]).read_bytes())["outcomes"] == {"tests.test_calc::a":
                                                                                            "passed"}
    bad = mh.parse_junit(junit(tmp_path, [("a", "passed")], {"tests": 2, "failures": 0, "errors": 0, "skipped": 0}))
    assert bad["problems"] and "inconsistent" in bad["problems"][0]
    (tmp_path / "broken.xml").write_text("<testsuites><testsuite", encoding="utf-8")
    assert mh.parse_junit(tmp_path / "broken.xml")["problems"]
    assert mh.parse_junit(tmp_path / "missing.xml")["problems"] and mh.parse_junit(None)["problems"]
    entities = b"<!DOCTYPE t [<!ENTITY e 'x'>]><testsuites><testsuite tests='0'/></testsuites>"
    assert "document type" in mh.parse_junit(entities)["problems"][0]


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
    (1, [("a", "passed"), ("b", "failed")], {"containment": ["<scratch>/j was replaced by a symlink"]},
     "INFRASTRUCTURE", "filesystem"),
    (2, [("a", "error")], {}, "INFRASTRUCTURE", "collection"),
    (3, [], {}, "INFRASTRUCTURE", "collection"),
    (4, [], {}, "INFRASTRUCTURE", "collection"),
    (5, [], {}, "INFRASTRUCTURE", "collection"),
    (1, [("a", "passed"), ("b", "passed")], {}, "INFRASTRUCTURE", "collection"),               # inconsistent
    (0, [("a", "passed"), ("b", "failed")], {}, "INFRASTRUCTURE", "collection"),               # inconsistent
    (0, [("a", "passed"), ("b", "skipped")], {}, "INCONCLUSIVE", None),
    (0, [("a", "passed")], {}, "INCONCLUSIVE", None),                                          # a test went missing
    (0, [("a", "passed"), ("c", "passed")], {}, "INCONCLUSIVE", None),     # as many tests, another identity (R4)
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


# -- test identities (R4) ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("second, stable, unstable, counts", [
    ({"a", "b"}, ("a", "b"), [],
     "2 tests failed in both runs with the mutant (first run 2, second run 2, in one run only 0)"),
    ({"b"}, ("b",), ["a"],
     "1 tests failed in both runs with the mutant (first run 2, second run 1, in one run only 1)"),
    ({"b", "c"}, ("b",), ["a", "c"],
     "1 tests failed in both runs with the mutant (first run 2, second run 2, in one run only 2)"),
])
def test_the_summary_of_a_kill_states_both_runs_and_what_differs_between_them(
        tmp_path: Path, second: set[str], stable: tuple[str, ...], unstable: list[str], counts: str) -> None:
    """Issue #129: equal totals do not hide that other tests failed."""
    def run(failed: set[str]) -> mh.RunRecord:
        return make_run(tmp_path, 1, [(t, "failed" if t in failed else "passed") for t in "abcd"])

    def names(tests: Any) -> list[str]:
        return [f"tests.test_calc::{t}" for t in tests]
    expected = frozenset(names("abcd"))
    worker: Any = SimpleNamespace(execute=lambda *_args: run(second), pytest_argv=list,
                                  campaign=SimpleNamespace(expected={("tests/test_calc.py",): expected}))
    mutated: Any = SimpleNamespace(selection=("tests/test_calc.py",))
    result: dict[str, Any] = {"runs": []}
    first = mh.judge(run({"a", "b"}), expected)
    verdict = mh._repeat(worker, mutated, {}, tmp_path, result, first)  # pylint: disable=protected-access
    assert (verdict.outcome, list(verdict.failing), verdict.detail) == ("KILL-CANDIDATE", names(stable), counts)
    assert result["unstable_failures"] == names(unstable)
    outcome, _, detail = mh.classify(verdict, mh.Verdict("SURVIVED", ""))
    assert outcome == "KILLED" and detail.startswith(counts)           # the first 150 characters reach the console
    report = mh.render_report({"mutants": [{"id": "M", "outcome": outcome, "detail": detail, **result}]})
    assert counts in report
    assert "failed in one run only: " + (f"M ({len(unstable)})" if unstable else "none") + "\n" in report


def test_collected_and_executed_tests_must_be_the_same_tests_not_just_as_many() -> None:
    collected = [["tests/test_m.py::test_a", "tests.test_m::test_a"],
                 ["tests/test_m.py::test_c", "tests.test_m::test_c"]]
    assert not mh.identity_problems(collected, frozenset({"tests.test_m::test_a", "tests.test_m::test_c"}))
    differing = mh.identity_problems(collected, frozenset({"tests.test_m::test_b", "tests.test_m::test_c"}))
    assert len(collected) == 2 and differing and "differ" in differing[0]
    doubled = mh.identity_problems([*collected, collected[1]], frozenset({"tests.test_m::test_a",
                                                                          "tests.test_m::test_c"}))
    assert doubled and "not unique" in doubled[0]
    assert mh.parse_collected(None)[1] and mh.parse_collected(b"[[1, 2]]")[1] and mh.parse_collected(b"{")[1]
    assert mh.parse_collected(json.dumps(collected).encode()) == (collected, [])


def test_host_side_identities_equal_pytests_own_and_declarations_cover_them() -> None:
    for nodeid in ("tests/test_x.py::test_a", "tests/test_x.py::TestC::test_b[1-2]", "a/b/test_y.py::test_c[x::y/z]",
                   "test_top.py::test_d", "tests/test_x.py::test_e[\x07]"):
        names = mangle_test_address(nodeid)
        assert mh.junit_identity(nodeid) == ".".join(names[:-1]) + "::" + bin_xml_escape(names[-1]), nodeid
    assert mh.covers("tests/test_x.py", "tests.test_x::test_a") and mh.covers("tests/", "tests.test_x.TestC::test_b")
    assert mh.covers("tests/test_x.py::TestC::test_b[1-2]", "tests.test_x.TestC::test_b[1-2]")
    assert not mh.covers("tests/test_x.py", "tests.test_xy::test_a") and not mh.covers("tests/test_x.py::test_a",
                                                                                         "tests.test_x::test_ab")


# -- sandbox-writable paths (R2): never followed, never written through -----------------------------------------------


def test_files_below_a_root_are_read_and_written_only_through_real_directories(tmp_path: Path) -> None:
    decoy = tmp_path / "decoy"
    before = make_decoy(decoy)
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f.txt").write_text("own", encoding="utf-8")
    ident = mh.identity(root.lstat())
    assert mh.read_beneath(root, ident, "d/f.txt") == b"own" and mh.read_beneath(root, ident, "d/none") is None
    mh.write_beneath(root, ident, "d/f.txt", b"new")
    assert (root / "d" / "f.txt").read_bytes() == b"new"
    shutil.rmtree(root / "d")
    os.symlink(decoy / "pkg", root / "d")                       # a replaced parent directory
    for rel in ("d/calc.py", "../decoy/pkg/calc.py", "/abs"):
        with pytest.raises(mh.ContainmentError):
            mh.read_beneath(root, ident, rel)
        with pytest.raises(mh.ContainmentError):
            mh.write_beneath(root, ident, rel, b"overwritten")
    os.unlink(root / "d")
    (root / "d").mkdir()
    os.symlink(decoy / "report.xml", root / "d" / "link.xml")    # a substituted file
    os.mkfifo(root / "d" / "fifo")                                # a special file: never read, never blocked on
    os.link(decoy / "pkg" / "calc.py", root / "d" / "hard.py")   # a second name of a file outside
    for rel in ("d/link.xml", "d/fifo", "d/hard.py"):
        with pytest.raises(mh.ContainmentError):
            mh.read_beneath(root, ident, rel)
        with pytest.raises(mh.ContainmentError):
            mh.write_beneath(root, ident, rel, b"overwritten")
    state = mh.tree_state(root, ident)                            # recorded as entries, never followed or read
    assert state["d/link.xml"] == f"l:{decoy / 'report.xml'}" and state["d/fifo"].startswith("o:")
    with pytest.raises(mh.ContainmentError):
        mh.tree_state(root, (0, 0))                               # a changed copy root
    os.symlink(decoy, tmp_path / "linked-root")
    with pytest.raises(mh.ContainmentError):
        mh.tree_state(tmp_path / "linked-root")                   # a root that is a symlink is not walked
    with pytest.raises(mh.ContainmentError):
        mh.read_beneath(tmp_path / "linked-root", None, "report.xml")
    mh.remove_entry(root, "d")
    mh.remove_entry(tmp_path, "linked-root")
    assert decoy_state(decoy) == before and not (root / "d").exists() and (decoy / "report.xml").is_file()


def test_substituted_scratch_parts_are_reported_and_removed_without_following(tmp_path: Path) -> None:
    decoy = tmp_path / "decoy"
    before = make_decoy(decoy)
    sandbox = mh.Sandbox(None, tmp_path / "w0", mh.Registry())   # type: ignore[arg-type]  # no sandbox is started
    sandbox.create()
    sandbox.reset()
    (sandbox.dir / "r").mkdir()
    sandbox.identities["r"] = mh.identity((sandbox.dir / "r").lstat())
    assert sandbox.containment() == [] and sorted(os.listdir(sandbox.dir)) == ["h", "j", "m", "r", "x"]
    (sandbox.dir / "j" / "report.xml").write_text("<testsuites/>", encoding="utf-8")
    assert sandbox.read_scratch("report.xml") == b"<testsuites/>"
    shutil.rmtree(sandbox.dir / "j")
    os.symlink(decoy, sandbox.dir / "j")                          # a redirected report directory
    os.rmdir(sandbox.dir / "x")
    os.mkfifo(sandbox.dir / "x")                                  # a special file instead of /tmp
    (sandbox.dir / "m.new").mkdir()
    os.rmdir(sandbox.dir / "m")
    os.rename(sandbox.dir / "m.new", sandbox.dir / "m")          # another directory under the same name
    os.symlink(decoy, sandbox.dir / "h" / "escape")               # inside HOME: legitimate, removed unfollowed
    os.symlink(decoy, sandbox.dir / "stray")
    problems = sandbox.containment()
    assert any("j was replaced by a symlink" in p for p in problems), problems
    assert any("x was replaced by a special file" in p for p in problems), problems
    assert any("m was replaced by another directory" in p for p in problems), problems
    with pytest.raises(mh.ContainmentError):
        sandbox.read_scratch("report.xml")
    sandbox.reset()
    assert sandbox.containment() == [] and decoy_state(decoy) == before and sandbox.stray() == []
    os.rename(sandbox.dir, tmp_path / "w0.old")                   # the worker directory itself replaced
    (sandbox.dir / "h").mkdir(parents=True)
    (sandbox.dir / "h" / "keep").write_text("kept", encoding="utf-8")
    assert sandbox.own_directory() == ["the worker directory was replaced"]
    with pytest.raises(mh.IntegrityError):
        sandbox.reset()
    assert (sandbox.dir / "h" / "keep").read_text(encoding="utf-8") == "kept" and (tmp_path / "w0.old" / "h").is_dir()


# -- sandbox lifecycle (R5, R6): termination confirmed only by positive evidence; launch and stop synchronized ---------

SYNTHETIC_LAUNCHER = '''import json, os, subprocess, sys, time
mode, fd, pidfile = sys.argv[1], int(sys.argv[2]), sys.argv[3]


def report(obj):
    os.write(fd, (json.dumps(obj) + "\\n").encode())


if mode == "exit1":
    sys.exit(1)                     # never reports a sandbox, ends by itself
child = subprocess.Popen(["sleep", "3599.5"], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)   # stands for a sandbox's init
with open(pidfile, "w", encoding="ascii") as handle:
    handle.write(str(child.pid))
if mode == "verified":              # the init in the namespace reported for it: a verified pidfd
    report({"child-pid": child.pid, "pid-namespace": int(os.readlink(f"/proc/{child.pid}/ns/pid")[5:-1])})
if mode in ("unverified", "exit-code"):     # a namespace that does not match: no verified pidfd
    report({"child-pid": child.pid, "pid-namespace": 1})
if mode == "exit-code":             # it reaps its init and reports its exit status, as bubblewrap does
    child.kill()
    child.wait()
    report({"exit-code": 137})
    sys.exit(137)
time.sleep(3599)
'''


class FakeLaunch:  # pylint: disable=too-few-public-methods
    """Stands for a launched sandbox in the registry."""

    def __init__(self, killed: list[str] | None = None, label: str = "") -> None:
        self.killed, self.label = killed if killed is not None else [], label

    def abort(self) -> None:
        self.killed.append(self.label)


def starting(item: Any) -> Any:
    """A start function that registers *item* the moment it exists, as Sandbox.run does right after Popen."""
    def start(register: Any) -> Any:
        register(item)
        return item
    return start


@pytest.mark.parametrize("mode, killed, confirmed, basis", [
    ("verified", True, True, {"pidfd"}),
    ("exit-code", False, True, {"exit-code", "init gone"}),
    ("exit1", False, True, {"no sandbox"}),
    ("unverified", True, False, {"the harness killed the launcher and never saw the sandbox's init exit"}),
    ("silent", True, False, {"the harness killed the launcher and never saw the sandbox's init exit"}),
])
def test_sandbox_termination_is_confirmed_only_by_positive_evidence(tmp_path: Path, mode: str, killed: bool,
                                                                    confirmed: bool, basis: set[str]) -> None:
    script, pidfile = tmp_path / "launcher.py", tmp_path / "init.pid"
    script.write_text(SYNTHETIC_LAUNCHER, encoding="utf-8")
    status_r, status_w = os.pipe()
    conf_r, conf_w = os.pipe()
    launch = mh._Launch(status_r, conf_r)  # pylint: disable=protected-access  # its readers start first
    with subprocess.Popen([sys.executable, "-I", "-B", str(script), mode, str(status_w), str(pidfile)],
                          pass_fds=(status_w,), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        launch.proc = proc
        os.close(status_w)
        os.close(conf_w)
        try:
            if killed:
                deadline = time.monotonic() + 20      # the launcher has started its synthetic init (and reported it)
                while time.monotonic() < deadline and not (pidfile.is_file() and (
                        mode == "silent" or launch.child_pid and (mode != "verified" or launch.pidfd is not None))):
                    time.sleep(0.05)
                launch.kill()                         # as on a timeout or a stop
            proc.communicate(timeout=30)
            result = launch.finish(time.monotonic() + 10)
            assert result[0] is confirmed and result[1] in basis, result
            if not confirmed:                         # rightly: the synthetic init outlived its killed launcher
                assert b"3599.5" in Path(f"/proc/{pidfile.read_text(encoding='ascii')}/cmdline").read_bytes()
        finally:
            proc.kill()
            kill_synthetic(pidfile, b"3599.5")


def test_a_quarantined_scratch_directory_is_never_inspected_restored_or_removed(tmp_path: Path) -> None:
    sandbox = mh.Sandbox(None, tmp_path / "w0", mh.Registry())   # type: ignore[arg-type]  # no sandbox is started
    sandbox.create()
    sandbox.reset()
    (sandbox.dir / "h" / "left-by-a-sandbox").write_text("still running", encoding="utf-8")
    sandbox.quarantine("w0 tests: the harness killed the launcher and never saw the sandbox's init exit")
    for call in (sandbox.reset, sandbox.stray, lambda: sandbox.read_scratch("report.xml")):
        with pytest.raises(mh.IntegrityError, match="quarantined"):
            call()
    assert sandbox.containment()[0].startswith("quarantined: w0 tests")

    def untouchable() -> None:
        raise AssertionError("a quarantined copy was inspected or rebuilt")
    worker = SimpleNamespace(sandbox=sandbox, copy_state=untouchable, build=untouchable)
    restore = mh._restore  # pylint: disable=protected-access
    restored = restore(worker, mh.Mutant("M", "active", "pkg/calc.py", "a", "b", ("t",), "r"), b"original", {})
    assert restored == "quarantined" and sorted(os.listdir(sandbox.dir)) == ["h", "j", "m", "x"]
    assert (sandbox.dir / "h" / "left-by-a-sandbox").read_text(encoding="utf-8") == "still running"
    registry, item = mh.Registry(), FakeLaunch()   # the registry decides, not a worker's thread
    registry.launch("w1", starting(item))
    assert registry.blocking("w1") == "running: 1 sandbox(es)" and registry.blocking("w2") is None
    held = mh.Sandbox(None, tmp_path / "w1", registry)   # type: ignore[arg-type]
    held.create()
    with pytest.raises(mh.IntegrityError):                # a sandbox still registered (say, its discard failed)
        held.reset()
    assert held.quarantined == "running: 1 sandbox(es)"
    assert held.containment() == ["quarantined: running: 1 sandbox(es)"]
    registry.discard(item, "w1", "w1 tests", False, "the sandbox's init was never seen to exit")
    assert registry.blocking("w1") == "w1 tests: the sandbox's init was never seen to exit"
    assert registry.summary() == {"launched": 1, "confirmed_terminated": 0, "running": 0,
                                  "unconfirmed": ["w1 tests: the sandbox's init was never seen to exit"]}


def test_the_stop_waits_for_a_launch_in_progress_and_no_sandbox_starts_after_it() -> None:
    registry, entered, release, killed, later = mh.Registry(), threading.Event(), threading.Event(), [], []

    def slow_start(register: Any) -> FakeLaunch:   # a launch in progress: under the lock, not registered yet
        entered.set()
        assert release.wait(30)
        item = FakeLaunch(killed, "the launch that was in progress")
        register(item)
        return item
    launcher = threading.Thread(target=registry.launch, args=("w0", slow_start))
    launcher.start()
    assert entered.wait(30)
    closer = threading.Thread(target=registry.close)
    closer.start()
    closer.join(0.5)
    assert closer.is_alive() and not registry.closed, "the stop transition cannot complete during a launch"
    release.set()
    launcher.join(30)
    closer.join(30)
    assert registry.closed and killed == ["the launch that was in progress"], "registered, then killed by the stop"
    with pytest.raises(mh.Aborted):
        registry.launch("w1", lambda register: later.append("started"))
    assert not later and registry.summary()["launched"] == 1, "no sandbox starts after the stop"


def test_an_interruption_during_a_launch_is_delivered_once_the_sandbox_is_registered() -> None:
    class Interrupted(Exception):
        """The test's own SIGTERM handler raises this."""

    def handler(_signum: int, _frame: Any) -> None:
        raise Interrupted
    registry, item, steps = mh.Registry(), FakeLaunch(), []

    def start(register: Any) -> FakeLaunch:
        os.kill(os.getpid(), signal.SIGTERM)  # arrives while the sandbox is started and registered
        steps.append("start completed")
        register(item)
        return item
    previous = signal.signal(signal.SIGTERM, handler)
    try:
        with pytest.raises(Interrupted):
            registry.launch("w0", start)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert steps == ["start completed"] and registry.summary()["running"] == 1, "registered before the interruption"


RUN_LAUNCHER = '''import json, os, subprocess, sys, time
fd = int(sys.argv[sys.argv.index("--json-status-fd") + 1])
mode, pidfile = os.environ["SYNTHETIC_MODE"], os.environ["SYNTHETIC_PIDFILE"]
child = subprocess.Popen(["sleep", "3599.125"], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)   # stands for the sandbox's init
namespace = int(os.readlink(f"/proc/{child.pid}/ns/pid")[5:-1]) if mode == "verified" else 1
if mode != "silent":
    os.write(fd, (json.dumps({"child-pid": child.pid, "pid-namespace": namespace}) + "\\n").encode())
if mode == "exit-code":             # it reaps its init and reports, as bubblewrap does, then ends by itself
    child.kill()
    child.wait()
    os.write(fd, b'{"exit-code": 0}\\n')
with open(pidfile + ".tmp", "w", encoding="ascii") as handle:
    handle.write(str(child.pid))
os.rename(pidfile + ".tmp", pidfile)    # only after the report: the pidfile means the report was written
if mode != "exit-code":
    time.sleep(3599)
'''


def synthetic_sandbox(tmp_path: Path, mode: str) -> tuple[mh.Sandbox, dict[str, str], Path]:
    """A real Sandbox whose launcher is a synthetic process (no bubblewrap): it starts a synthetic init, reports it
    (verified or unverifiable) or not, and sleeps or ends by itself."""
    launcher = tmp_path / "launcher"
    launcher.write_text(f"#!{sys.executable}\n" + RUN_LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)
    plan = mh.Plan(bwrap=str(launcher), python=sys.executable, python_prefix=Path(sys.prefix), exposed=(),
                   protected=(), real_homes=(), support=tmp_path / "support", path="/usr/bin:/bin", socket_reserve=8,
                   host_ns=mh.host_namespaces())
    sandbox = mh.Sandbox(plan, tmp_path / "w0", mh.Registry())
    sandbox.create()
    pidfile = tmp_path / "init.pid"
    return sandbox, {"PATH": "/usr/bin:/bin", "SYNTHETIC_MODE": mode, "SYNTHETIC_PIDFILE": str(pidfile)}, pidfile


def kill_launchers(tmp_path: Path) -> None:
    """Kill synthetic launchers of this test still running (their command line names this test's directory)."""
    for pid in live_processes(tmp_path / "launcher"):
        with contextlib.suppress(OSError):
            os.kill(int(pid), signal.SIGKILL)


def restore_attempt(sandbox: mh.Sandbox) -> str:
    """What _restore does with the scratch directory now (an untouchable one must not even be inspected)."""
    def inspected() -> None:
        raise AssertionError("the scratch directory was inspected")
    restore = mh._restore  # pylint: disable=protected-access
    return restore(SimpleNamespace(sandbox=sandbox, copy_state=inspected, build=inspected),
                   mh.Mutant("M", "active", "pkg/calc.py", "a", "b", ("t",), "r"), b"original", {})


@pytest.mark.parametrize("failing", ["_status", "_confirm"])
def test_a_reader_that_cannot_start_leaves_nothing_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           failing: str) -> None:
    sandbox, env, pidfile = synthetic_sandbox(tmp_path, "verified")
    original, fds = threading.Thread.start, len(os.listdir("/proc/self/fd"))

    def start(thread: threading.Thread) -> None:     # the first or the second reader thread cannot start
        if getattr(getattr(thread, "_target", None), "__name__", "") == failing:
            raise RuntimeError("injected: can't start new thread")
        original(thread)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        with pytest.raises(mh.IntegrityError, match="nothing was started"):
            sandbox.run("tests", ["python"], cwd=sandbox.copy, timeout=30, launcher_env=env)
    finally:
        monkeypatch.undo()
        kill_launchers(tmp_path)
        kill_synthetic(pidfile, b"3599.125")
    readers = [t for t in threading.enumerate() if getattr(getattr(t, "_target", None), "__name__", "") == "_status"]
    for thread in readers:
        thread.join(10)                              # a reader that did start ends at end of file
        assert not thread.is_alive()
    assert sandbox.registry.summary() == {"launched": 0, "confirmed_terminated": 0, "running": 0, "unconfirmed": []}
    assert not pidfile.exists() and sandbox.untouchable() is None, "no launcher ran: nothing to confirm"
    assert len(os.listdir("/proc/self/fd")) == fds, "no descriptor leaked"


@pytest.mark.parametrize("mode, quarantined", [("verified", False), ("silent", True)])
def test_a_failure_right_after_popen_is_settled_before_anything_is_touched(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, quarantined: bool) -> None:
    sandbox, env, pidfile = synthetic_sandbox(tmp_path, mode)
    original = mh.Registry.launch

    def launch(registry: mh.Registry, owner: str, start: Any) -> Any:   # the registration after Popen fails
        def failing(_register: Any) -> Any:
            def register_fails(_item: Any) -> None:
                deadline = time.monotonic() + 20      # the launcher has started its synthetic init (and reported it)
                while not pidfile.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                raise RuntimeError("injected: registration failed after Popen")
            return start(register_fails)
        return original(registry, owner, failing)
    monkeypatch.setattr(mh.Registry, "launch", launch)
    try:
        with pytest.raises(mh.IntegrityError, match="after its launcher started") as raised:
            sandbox.run("tests", ["python"], cwd=sandbox.copy, timeout=30, launcher_env=env)
        summary = sandbox.registry.summary()
        assert summary["launched"] == 1 and summary["running"] == 0, "the started launcher is accounted for"
        if quarantined:                           # nothing reported: termination cannot be established
            assert summary["unconfirmed"] and "quarantined: w0 tests" in raised.value.args[0]
            assert sandbox.untouchable() and restore_attempt(sandbox) == "quarantined"
            assert b"3599.125" in Path(f"/proc/{pidfile.read_text(encoding='ascii')}/cmdline").read_bytes()
        else:                                     # its init was found and killed through its verified pidfd
            assert summary["confirmed_terminated"] == 1 and "termination is confirmed" in raised.value.args[0]
            assert sandbox.untouchable() is None
            assert b"3599.125" not in command_line(int(pidfile.read_text(encoding="ascii")))
    finally:
        kill_launchers(tmp_path)
        kill_synthetic(pidfile, b"3599.125")


def test_a_failure_of_the_termination_handling_quarantines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox, env, pidfile = synthetic_sandbox(tmp_path, "exit-code")

    def finish(_launch: Any, _deadline: float) -> tuple[bool, str]:
        raise RuntimeError("injected: termination handling failed")
    monkeypatch.setattr(mh._Launch, "finish", finish)  # pylint: disable=protected-access
    try:
        with pytest.raises(mh.IntegrityError, match="quarantined"):
            sandbox.run("tests", ["python"], cwd=sandbox.copy, timeout=30, launcher_env=env)
        summary = sandbox.registry.summary()
        assert summary["launched"] == 1 and summary["running"] == 0 and summary["confirmed_terminated"] == 0
        assert "termination handling failed: RuntimeError: injected" in summary["unconfirmed"][0]
        assert restore_attempt(sandbox) == "quarantined"
        with pytest.raises(mh.IntegrityError):
            sandbox.reset()
    finally:
        kill_synthetic(pidfile, b"3599.125")


# -- comparison (R1 of the review, R6 / MC3) ---------------------------------------------------------------------------


def campaign_results(mutants: list[dict[str, Any]], outcomes: dict[str, str] | None = None,
                     tests: dict[str, list[str]] | None = None, **inventory_extra: Any) -> dict[str, Any]:
    """A consistent results.json as a campaign writes it (inventory embedded, one baseline per selection), without
    running a campaign. *tests* gives the executed identities per suite (default: two per suite)."""
    text = json.dumps(inventory(mutants, **inventory_extra))
    parsed = mh.parse_inventory(text.encode(), "fixture")
    selections = sorted({m.selection for m in parsed.mutants if m.active})
    names = {selection: f"S{n + 1}" for n, selection in enumerate(selections)}

    def identities(selection: tuple[str, ...]) -> list[str]:
        dotted = {suite: suite.removesuffix(".py").replace("/", ".") for suite in selection}
        return sorted(t for suite in selection
                      for t in (tests or {}).get(suite, [f"{dotted[suite]}::test_one", f"{dotted[suite]}::test_two"]))
    records = []
    for entry in parsed.mutants:
        outcome = (outcomes or {}).get(entry.id, "SURVIVED") if entry.active else None
        records.append({**entry.record(), "outcome": outcome, "execution": "executed",
                        "failing_tests": ["tests.test_calc::test_one"] if outcome == "KILLED" else []})
    return {"schema": mh.RESULTS_SCHEMA, "mode": "run", "acceptable_as_evidence": True, "exit_status": 1,
            "partial": False, "not_executed": [], "interrupted": [],
            "inventory": {"name": parsed.name, "sha256": parsed.sha256, "text": text,
                          "selected": sorted(m.id for m in parsed.mutants)},
            "selections": {names[s]: list(s) for s in selections},
            "baseline_before": [{"worker": w, "selection": names[s], "ok": True, "tests": identities(s)}
                                for s in selections for w in (0, 1)],
            "mutants": records, "kill_set": sorted(r["id"] for r in records if r["outcome"] == "KILLED"),
            "counts": {o: sum(1 for r in records if r["outcome"] == o) for o in mh.OUTCOMES}}


BASE = [mutant("A", "if value < low:", "if value <= low:"), mutant("B", "value >= 10", "value > 10")]
FROM_A = {"file": "pkg/calc.py", "target": "if value < low:", "replacement": "if value <= low:"}


def test_unchanged_inventories_with_a_preserved_kill_set_pass_and_additions_are_reported() -> None:
    before = campaign_results(BASE, {"A": "KILLED"})
    report = mh.compare(before, campaign_results(BASE, {"A": "KILLED", "B": "KILLED"}))
    assert report["passed"] and report["kill_set_after"] == ["A", "B"] and not report["retargeted"]
    wider = [BASE[0], mutant("B", "value >= 10", "value > 10", [*SUITE, "tests/test_more.py"])]
    report = mh.compare(before, campaign_results(wider, {"A": "KILLED"}))
    assert report["passed"] and report["suites_added"] == [{"id": "B", "suites": ["tests/test_more.py"]}]
    assert report["tests_added"][0]["id"] == "B" and report["tests_added"][0]["count"] == 2


@pytest.mark.parametrize("now, kind", [
    (mutant("A", "if value < low:", "if value <= low:", file="pkg/limits.py"), "moved"),
    (mutant("A", "    if value < low:", "    if value <= low:"), "moved"),
    (mutant("A", "if amount < low:", "if amount <= low:", file="pkg/limits.py"), "retargeted"),
])
def test_valid_retargeting_is_preserved(now: dict[str, Any], kind: str) -> None:
    before = campaign_results(BASE, {"A": "KILLED"})
    after = campaign_results([{**now, "retargets": {"from": FROM_A, "reason": "clamp moved"}}, BASE[1]],
                             {"A": "KILLED"})
    report = mh.compare(before, after)
    assert report["passed"] and [(e["id"], e["kind"]) for e in report["retargeted"]] == [("A", kind)], report


@pytest.mark.parametrize("retargets, finding", [
    (None, "unexplained_changes"),                                                       # silent
    ({"from": {**FROM_A, "replacement": "if value > low:"}, "reason": "r"}, "unexplained_changes"),   # wrong source
    ({"from": FROM_A, "reason": "simpler"}, "unapproved_mutation_changes"),              # justified, not approved
])
def test_an_unchanged_id_cannot_stand_for_an_easier_mutation(retargets: dict[str, Any] | None, finding: str) -> None:
    before = campaign_results(BASE, {"A": "KILLED"})
    easier = {**mutant("A", "if value < low:", "if True:"), **({"retargets": retargets} if retargets else {})}
    report = mh.compare(before, campaign_results([easier, BASE[1]], {"A": "KILLED"}))
    assert report["kill_set_preserved"], "the easier mutant is killed too: the kill set alone would pass"
    assert not report["passed"] and not report["inventories_equivalent"] and report[finding][0]["id"] == "A"
    approved = {**easier, "retargets": {"from": FROM_A, "reason": "simpler", "approval": "operator, 2026-12-17"}}
    report = mh.compare(before, campaign_results([approved, BASE[1]], {"A": "KILLED"}))
    assert report["passed"] and report["retargeted"][0]["kind"] == "changed"
    assert report["retargeted"][0]["approval"] == "operator, 2026-12-17"


def test_test_coverage_cannot_silently_decrease() -> None:
    two = [mutant("A", "if value < low:", "if value <= low:", [*SUITE, "tests/test_more.py"]), BASE[1]]
    before = campaign_results(two, {"A": "KILLED"})
    removed = mh.compare(before, campaign_results(BASE, {"A": "KILLED"}))       # a suite dropped from A
    assert not removed["passed"] and not removed["coverage_preserved"] and removed["kill_set_preserved"]
    assert removed["unapproved_coverage_reductions"] == [{"id": "A", "suite": "tests/test_more.py"},
                                                         {"id": "A", "count": 2,
                                                          "tests": ["tests.test_more::test_one",
                                                                    "tests.test_more::test_two"]}]
    approval = {"test": "tests/test_more.py", "reason": "merged into test_calc.py", "approval": "operator"}
    accepted = mh.compare(before, campaign_results(BASE, {"A": "KILLED"}, coverage_reductions=[approval]))
    assert accepted["passed"] and accepted["suites_removed"][0]["approved_by"] == approval
    fewer = {"tests/test_calc.py": ["tests.test_calc::test_one"]}               # a test gone from a kept suite
    lost = mh.compare(campaign_results(BASE), campaign_results(BASE, tests=fewer))
    assert not lost["passed"] and lost["tests_lost"][0]["count"] == 1 and lost["unapproved_coverage_reductions"]
    node = {"test": "tests/test_calc.py::test_two", "reason": "obsolete", "approval": "operator"}
    assert mh.compare(campaign_results(BASE), campaign_results(BASE, tests=fewer, coverage_reductions=[node]))["passed"]


def test_a_new_exclusion_needs_an_approval() -> None:
    fewer = {"tests/test_calc.py": ["tests.test_calc::test_one"]}
    excluded = {"test": "tests/test_calc.py::test_two", "reason": "slow"}
    before = campaign_results(BASE)
    after = campaign_results(BASE, tests=fewer, exclusions=[{"test": EXCLUDED, "reason": "as before"}, excluded])
    report = mh.compare(before, after)
    assert not report["passed"] and report["unapproved_exclusions"] == ["tests/test_calc.py::test_two"]
    approved = campaign_results(BASE, tests=fewer, exclusions=[{"test": EXCLUDED, "reason": "as before"},
                                                               {**excluded, "approval": "operator"}])
    report = mh.compare(before, approved)
    assert report["passed"] and report["exclusions_added"] == [{**excluded, "approval": "operator"}]


@pytest.mark.parametrize("damage, message", [
    (lambda r: r["mutants"].append(dict(r["mutants"][0])), "more than once"),
    (lambda r: r["mutants"][0].update(replacement="if True:"), "differs from its inventory"),
    (lambda r: r["inventory"].update(sha256="0" * 64), "does not match the hash"),
    (lambda r: r["inventory"].pop("text"), "carry no inventory"),
    (lambda r: r.update(kill_set=[]), "contradict"),
    (lambda r: r["mutants"][0].update(failing_tests=[]), "without failing tests"),
    (lambda r: r["mutants"][0].update(outcome="KILLED-ISH"), "the outcome"),
    (lambda r: r["mutants"][0].pop("replacement"), "malformed"),
    (lambda r: r.update(acceptable_as_evidence=False), "not acceptable"),
    (lambda r: r.update(interrupted=["B"]), "not acceptable"),
    (lambda r: r["baseline_before"][1].update(tests=["tests.test_calc::test_one"]), "one set of unique"),
])
def test_duplicate_or_inconsistent_results_are_rejected(damage: Any, message: str) -> None:
    before = campaign_results(BASE, {"A": "KILLED"})
    after = campaign_results(BASE, {"A": "KILLED"})
    damage(after)
    report = mh.compare(before, after)
    assert not report["passed"] and any(message in p for p in report["problems"]), report["problems"]


def test_supersession_and_retirement_stay_explicit_and_auditable() -> None:
    before = campaign_results(BASE, {"A": "KILLED"})
    superseded = {**BASE[0], "status": "superseded", "superseded_by": "B", "reason": "one mutant covers both",
                  "approval": "operator"}
    report = mh.compare(before, campaign_results([superseded, BASE[1]], {"B": "KILLED"}))
    assert report["passed"] and report["accounted_by_supersession_or_retirement"][0]["id"] == "A"
    assert report["status_changes"] == [{"id": "A", "before": {"status": "active", "superseded_by": None,
                                                               "reason": None, "approval": None},
                                         "after": {"status": "superseded", "superseded_by": "B",
                                                   "reason": "one mutant covers both", "approval": "operator"}}]
    report = mh.compare(before, campaign_results([superseded, BASE[1]]))          # superseded by a survivor
    assert not report["passed"] and report["lost_kills"][0]["id"] == "A"
    retired = {**BASE[0], "status": "retired", "reason": "the behaviour was removed", "approval": "D-99"}
    report = mh.compare(before, campaign_results([retired, BASE[1]]))
    assert report["passed"] and report["status_changes"][0]["after"]["approval"] == "D-99"
    for lost_as in ("SURVIVED", "INVALID"):
        report = mh.compare(before, campaign_results(BASE, {"A": lost_as}))
        assert not report["passed"] and report["lost_kills"] == [{"id": "A", "after": lost_as}], lost_as
    dropped = mh.compare(before, campaign_results([BASE[1], mutant("C", "x", "y")]))
    assert dropped["missing"] == ["A"] and dropped["added"] == ["C"] and not dropped["inventories_equivalent"]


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
    assert len(source.splitlines()) <= 3000, "the approved module size limit"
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

    def harness(*args: str, cwd: Path = elsewhere) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([sys.executable, "-I", "-B", str(HARNESS), *args], cwd=cwd, env=env,
                              capture_output=True, check=False)
    check = harness("check", "--repo", str(world["repo"]), "--inventory", str(path))
    assert check.returncode == 0 and json.loads(check.stdout)["problems"] == {}
    relative = harness("check", "--repo", "repo", "--inventory", str(path), cwd=world["tmp"])
    assert relative.returncode == mh.EXIT_USAGE and b"absolute" in relative.stderr
    results = campaign_results(BASE, {"A": "KILLED"})
    for name in ("before", "after"):     # results of an older harness: the inventory lies next to them
        (world["tmp"] / name).mkdir()
        (world["tmp"] / name / "results.json").write_text(
            json.dumps({**results, "inventory": {k: v for k, v in results["inventory"].items() if k != "text"}}),
            encoding="utf-8")
    (world["tmp"] / "before" / "inventory.json").write_text(results["inventory"]["text"], encoding="utf-8")
    (world["tmp"] / "after" / "inventory.json").write_text(results["inventory"]["text"], encoding="utf-8")
    compared = harness("compare", "--before", str(world["tmp"] / "before" / "results.json"), "--after",
                       str(world["tmp"] / "after" / "results.json"), "--out", str(world["tmp"] / "comparison.json"))
    assert compared.returncode == 0, compared.stdout
    assert json.loads((world["tmp"] / "comparison.json").read_text(encoding="utf-8"))["kill_set_preserved"]
    (world["tmp"] / "after" / "inventory.json").unlink()
    unverifiable = harness("compare", "--before", str(world["tmp"] / "before" / "results.json"), "--after",
                           str(world["tmp"] / "after" / "results.json"), "--out", str(world["tmp"] / "c2.json"))
    assert unverifiable.returncode == mh.EXIT_FINDINGS and b"carry no inventory" in unverifiable.stdout
    missing = harness("compare", "--before", str(world["tmp"] / "none.json"), "--after",
                      str(world["tmp"] / "after" / "results.json"), "--out", str(world["tmp"] / "never.json"))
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
    mutant("DAEMON", 'WRITE = ""', 'WRITE = "daemon"'),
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
    "DAEMON": ("SURVIVED", None), "SKIP": ("INCONCLUSIVE", None), "SETUP-ERROR": ("INCONCLUSIVE", None),
    "NESTED": ("INCONCLUSIVE", None), "RETIRED": (None, None), "ESCAPE-LINKS": ("SURVIVED", None),
}


@needs_bwrap
def test_one_campaign_classifies_every_outcome_that_lets_it_continue(world: dict[str, Path]) -> None:
    decoy = world["tmp"] / "decoy"
    before = make_decoy(decoy)
    links = mutant("ESCAPE-LINKS", 'ESCAPE = ""', f'ESCAPE = "links|{decoy}"')
    inv = inventory([*EVERY_OUTCOME, links], unsupported_suites=[
        {"suite": "tests/test_nested.py", "reason": "stands for a suite that needs nested bubblewrap"}])
    status, found, evidence = run_campaign(world, "all", None, inv=inv, workers=3, timeout=20.0)
    outcomes = {key: (m["outcome"], m.get("infrastructure_class")) for key, m in by_id(found).items()}
    assert outcomes == EXPECTED
    assert status == mh.EXIT_UNRESOLVED and not found["acceptable_as_evidence"] and "first_failure" not in found
    killed, failed = by_id(found)["KILL"], len(by_id(found)["KILL"]["failing_tests"])
    assert killed["unstable_failures"] == [] and f"(first run {failed}, second run {failed}, in one run only 0)" in \
        (evidence / "report.md").read_text(encoding="utf-8")
    assert found["kill_set"] == ["KILL", "KILL-DUP"] and found["not_executed"] == found["interrupted"] == []
    assert found["survivors"] == {"equivalent": ["EQUIV"], "undispositioned": ["DAEMON", "ESCAPE-LINKS", "SURVIVE"]}
    for pid in (name for name in os.listdir("/proc") if name.isdigit()):   # the detached process died with its sandbox
        try:
            assert b"3599.25" not in Path(f"/proc/{pid}/cmdline").read_bytes(), f"process {pid} escaped the sandbox"
        except OSError:
            pass
    assert decoy_state(decoy) == before, "the escape links were removed without being followed"
    assert found["inventory"]["duplicates"] == {"KILL": ["KILL-DUP"]}
    assert set(found["infrastructure_counts"].values()) == {0}
    assert all(p["passed"] for p in found["preflight"].values())
    assert all(r["ok"] for r in found["baseline_before"] + found["baseline_after"])
    assert len(found["baseline_after"]) == 3
    assert all(r["collected"] == 6 and len(r["tests"]) == 6 for r in found["baseline_before"] if "selection" in r)
    assert all(found["copies_restored"].values())
    mutants = evidence / "mutants"
    for key in ("INV-SYNTAX", "INV-AMBIGUOUS", "INV-ABSENT", "INV-INEFFECTIVE", "NESTED"):
        assert not (mutants / key / "2-tests").exists(), f"{key} must never run"
    assert not (mutants / "INV-IMPORT" / "2-tests").exists() and (mutants / "INV-IMPORT" / "1-import").is_dir()
    assert sorted(p.name for p in (mutants / "KILL").iterdir()) == ["1-import", "2-tests", "3-repeat-tests",
                                                                   "4-restored-tests", "mutation.diff"]
    basetemps = set()
    for worker in range(3):
        command = json.loads((evidence / "baseline-before" / f"w{worker}" / "S1" / "2-tests" / "command.json")
                             .read_text(encoding="utf-8"))
        basetemps |= {a for a in command["argv"] if a.startswith("--basetemp=")}
        assert "--deselect" in command["argv"] and EXCLUDED in command["argv"]
        collected = json.loads((evidence / "baseline-before" / f"w{worker}" / "S1" / "1-collect" / "collected.json")
                               .read_text(encoding="utf-8"))
        assert {i for _, i in collected} == set(found["baseline_before"][0]["tests"])
    assert len(basetemps) == 3, "every worker has its own basetemp"


INFRASTRUCTURE_MUTANTS = {
    "COLLECT": ("def label(value):", "def label_renamed(value):", "collection"),
    "SEGV": ("CRASH = None", 'CRASH = "SIGSEGV"', "abnormal-termination"),
    "SIGKILL": ("CRASH = None", 'CRASH = "SIGKILL"', "abnormal-termination"),
    "TIMEOUT": ("DELAY = 0", "DELAY = 600", "timeout"),
    "PYC-I": ('WRITE = ""', 'WRITE = "pyc"', "filesystem"),
    "UNTRACKED": ('WRITE = ""', 'WRITE = "untracked"', "filesystem"),
    "IGNORED": ('WRITE = ""', 'WRITE = "ignored"', "filesystem"),
    "AF-UNIX": ("LONG_SOCKET = False", "LONG_SOCKET = True", "af-unix"),
    "STATUS3": ('MODE = ""', 'MODE = "internal"', "collection"),
    "STATUS4": ('MODE = ""', 'MODE = "usage"', "collection"),
    "STATUS5": ('MODE = ""', 'MODE = "empty"', "collection"),
}


def assert_stopped_at(found: dict[str, Any], status: int, first: str, not_executed: list[str]) -> None:
    """R3: the campaign stopped at *first*: no later mutant ran, no final baseline, every copy restored."""
    assert status == mh.EXIT_UNRESOLVED and not found["acceptable_as_evidence"], status
    assert found["first_failure"]["mutant"] == first and "stopped at the first failure" in found["aborted"]
    assert found["not_executed"] == not_executed and "baseline_after" not in found
    assert all(by_id(found)[key]["outcome"] is None for key in not_executed + found["interrupted"])
    assert all(found["copies_restored"].values()) and found["original_repository"]["identical"]


@needs_bwrap
@pytest.mark.parametrize("name", sorted(INFRASTRUCTURE_MUTANTS))
def test_the_first_infrastructure_failure_of_each_class_stops_the_campaign(world: dict[str, Path], name: str) -> None:
    target, replacement, infra = INFRASTRUCTURE_MUTANTS[name]
    mutants = [mutant("A-KILL", "if value < low:", "if value > low:"), mutant(f"B-{name}", target, replacement),
               mutant("C-NEXT", "value >= 10", "value > 10")]
    status, found, evidence = run_campaign(world, name.lower(), mutants, timeout=8.0 if name == "TIMEOUT" else 30.0)
    result = by_id(found)
    assert result["A-KILL"]["outcome"] == "KILLED"
    assert (result[f"B-{name}"]["outcome"], result[f"B-{name}"]["infrastructure_class"]) == ("INFRASTRUCTURE", infra)
    assert_stopped_at(found, status, f"B-{name}", ["C-NEXT"])
    assert found["first_failure"]["kind"] == infra and found["counts"]["INFRASTRUCTURE"] == 1
    runs = evidence / "mutants" / f"B-{name}"
    assert sorted(p.name for p in runs.iterdir()) == ["1-import", "2-tests", "mutation.diff"], "no retry"
    assert not (evidence / "mutants" / "C-NEXT").exists()
    launch = json.loads((runs / "2-tests" / "launch.json").read_text(encoding="utf-8"))
    if name == "SEGV":
        report = mh.parse_junit(runs / "2-tests" / "junit.xml")
        assert launch["exit"] == 128 + 11 and report["counts"]["failed"] == 1 and not report["problems"]
    if name == "TIMEOUT":
        assert launch["timed_out"] and launch["terminated"] and not launch["isolation_problems"]   # killed, reaped
    if name == "PYC-I":
        assert any("__pycache__" in c for c in launch["filesystem_changes"])


@needs_bwrap
def test_an_infrastructure_failure_stops_every_parallel_worker_and_leaves_no_sandbox(world: dict[str, Path]) -> None:
    mutants = [mutant("A-INFRA", 'WRITE = ""', 'WRITE = "untracked"'), mutant("B-SLOW", "DELAY = 0", "DELAY = 45"),
               mutant("C-SLOW", "DELAY = 0", "DELAY = 46"), mutant("D-KILL", "if value < low:", "if value > low:"),
               mutant("E-SURVIVE", "value >= 10", "value > 10")]
    started = time.monotonic()
    status, found, evidence = run_campaign(world, "stop", mutants, workers=3, timeout=90.0)
    assert time.monotonic() - started < 40, "the slow mutants were killed, not waited for"
    assert by_id(found)["A-INFRA"]["outcome"] == "INFRASTRUCTURE" and found["first_failure"]["kind"] == "filesystem"
    assert_stopped_at(found, status, "A-INFRA", ["D-KILL", "E-SURVIVE"])
    assert found["interrupted"] == ["B-SLOW", "C-SLOW"]
    assert {k: v for k, v in found["counts"].items() if v} == {"INFRASTRUCTURE": 1}
    for key in ("B-SLOW", "C-SLOW"):
        assert by_id(found)[key]["execution"] == "interrupted" and by_id(found)[key]["restoration"] == "restored"
        runs = sorted(p for p in (evidence / "mutants" / key).iterdir() if p.is_dir())
        assert json.loads((runs[-1] / "launch.json").read_text(encoding="utf-8"))["aborted"] or len(runs) == 1


DECOY_KINDS = ["parent", "report-dir", "report-fifo", "report-file", "root", "root-swap", "scratch-part"]


@needs_bwrap
@pytest.mark.parametrize("kind", DECOY_KINDS)
def test_a_substituted_sandbox_path_is_never_followed_and_stops_the_campaign(world: dict[str, Path],
                                                                             kind: str) -> None:
    decoy = world["tmp"] / "decoy"
    before = make_decoy(decoy)
    mutants = [mutant("A-ESCAPE", 'ESCAPE = ""', f'ESCAPE = "{kind}|{decoy}"'),
               mutant("Z-NEXT", "value >= 10", "value > 10")]
    status, found, evidence = run_campaign(world, kind, mutants)
    result = by_id(found)["A-ESCAPE"]
    assert (result["outcome"], result["infrastructure_class"]) == ("INFRASTRUCTURE", "filesystem"), result
    assert ("containment" in result["detail"]) == (kind != "parent"), result["detail"]   # parent: a changed copy
    assert_stopped_at(found, status, "A-ESCAPE", ["Z-NEXT"])
    assert decoy_state(decoy) == before, "nothing outside the scratch directory was read into evidence or written"
    for path in (p for p in evidence.rglob("*") if p.is_file()):
        assert MARKER.encode() not in path.read_bytes(), path
    assert not (evidence / "mutants" / "A-ESCAPE" / "2-tests" / "junit.xml").exists() or kind == "parent"


IDENTITY_CONFTEST = '''def pytest_collection_modifyitems(config, items):
    drop = "test_b" if config.getoption("collectonly") else "test_a"     # as many tests, other tests
    items[:] = [item for item in items if item.name != drop]
'''


@needs_bwrap
def test_a_baseline_that_executes_other_tests_than_it_collects_is_refused(tmp_path: Path) -> None:
    files = {"pkg/__init__.py": "", "pkg/m.py": "VALUE = 1\n", "tests/conftest.py": IDENTITY_CONFTEST,
             "tests/test_m.py": "from pkg.m import VALUE\n\n\ndef test_a():\n    assert VALUE == 1\n\n\n"
                                "def test_b():\n    assert VALUE\n\n\ndef test_c():\n    assert VALUE > 0\n"}
    world = small_world(tmp_path, files)
    inv = {"schema": mh.SCHEMA, "name": "identity", "security_sensitive": True,
           "mutants": [mutant("M", "VALUE = 1", "VALUE = 2", ["tests/test_m.py"], file="pkg/m.py")]}
    status, found, evidence = run_campaign(world, "identity", None, inv=inv)
    baseline = found["baseline_before"][0]
    assert baseline["collected"] == baseline["executed"]["passed"] == 2, "equal counts"
    assert not baseline["ok"] and "collected and the executed test identities differ" in baseline["detail"]
    assert status == mh.EXIT_BASELINE and found["first_failure"]["phase"] == "baseline-before"
    assert not (evidence / "mutants").exists() and len(found["baseline_before"]) == 1, "stopped at the first failure"


COLLECTION_FILES = {"pkg/__init__.py": "", "pkg/m.py": "VALUE = 1\n",
                    "tests/test_m.py": "from pkg.m import VALUE\n\n\ndef test_a():\n    assert VALUE == 1\n"}
COLLECTION_FAILURES = {    # each only while collecting: the test run itself would pass
    "exit": "import pytest\n\n\ndef pytest_collection_modifyitems(config, items):\n"
            "    if config.getoption('collectonly'):\n        pytest.exit('collection refused', returncode=2)\n",
    "no-record": "import os\nimport sys\n\n\ndef pytest_unconfigure(config):\n"
                 "    if config.getoption('collectonly'):\n"
                 "        os.remove(sys.argv[1])    # the collector's record\n",
    "writes": "from pathlib import Path\n\n\ndef pytest_collection_finish(session):\n"
              "    if session.config.getoption('collectonly'):\n"
              "        (Path(str(session.config.rootpath)) / 'stray.txt').write_text('x')\n",
    "isolation": "",       # the fake launcher drops the confirmation of the collection's sandbox
}


@needs_bwrap
@pytest.mark.parametrize("case", sorted(COLLECTION_FAILURES))
def test_a_failed_baseline_collection_never_starts_the_test_run(tmp_path: Path, case: str) -> None:
    world = small_world(tmp_path, {**COLLECTION_FILES, "tests/conftest.py": COLLECTION_FAILURES[case]})
    inv = {"schema": mh.SCHEMA, "name": "collection", "security_sensitive": True,
           "mutants": [mutant("M", "VALUE = 1", "VALUE = 2", ["tests/test_m.py"], file="pkg/m.py")]}
    extra = {"bwrap": str(fake_launcher(world, "collect-unconfirmed"))} if case == "isolation" else {}
    status, found, evidence = run_campaign(world, case, None, inv=inv, **extra)
    assert status == mh.EXIT_BASELINE and found["first_failure"]["phase"] == "baseline-before"
    assert len(found["baseline_before"]) == 1 and not found["baseline_before"][0]["ok"]
    assert "the tests were not started" in found["baseline_before"][0]["detail"]
    runs = evidence / "baseline-before" / "w0" / "S1"
    assert (runs / "1-collect" / "launch.json").is_file() and not (runs / "2-tests").exists()
    assert found["sandboxes"]["launched"] == 3, "preflight, pytest version, collection: no test sandbox"
    assert not (evidence / "mutants").exists() and "mutants" not in found


@needs_bwrap
def test_an_unconfirmed_sandbox_quarantines_its_scratch_and_fails_the_campaign(world: dict[str, Path]) -> None:
    pidfile = world["tmp"] / "orphan.pid"
    mutants = [mutant("FAKE", "if value < low:", "if value > low:  # FAKE-LAUNCH"),
               mutant("NEXT", "value >= 10", "value > 10")]
    try:
        status, found, evidence = run_campaign(world, "orphan", mutants, bwrap=str(fake_launcher(world, "orphan")),
                                               timeout=6.0, confirmed=False)
        scratch = world["tmp"] / "sorphan" / "w0"
        assert b"3599.75" in Path(f"/proc/{pidfile.read_text(encoding='ascii')}/cmdline").read_bytes(), \
            "the synthetic descendant outlived its killed launcher"
        assert status == mh.EXIT_FAILED and "quarantined" in found["aborted"]
        assert found["quarantined"]["w0"]["scratch"] == str(scratch)
        assert "w0 tests: the harness killed the launcher" in found["quarantined"]["w0"]["reason"]
        assert found["copies_restored"] == {"w0": False} and found["operator_action_required"]
        assert str(scratch) in (evidence / "QUARANTINE.md").read_text(encoding="utf-8")
        assert found["sandboxes"]["launched"] == found["sandboxes"]["confirmed_terminated"] + 1
        assert found["first_failure"]["kind"] == "integrity" and found["not_executed"] == ["NEXT"]
        result = by_id(found)["FAKE"]
        assert result["outcome"] is None and result["execution"] == "interrupted" and "quarantined" in result["detail"]
        assert (scratch / "h" / "left-by-a-sandbox").read_text(encoding="utf-8") == "still running", "not reset"
        assert "FAKE-LAUNCH" in (scratch / "r" / "pkg" / "calc.py").read_text(encoding="utf-8"), "not restored"
        launch = json.loads((evidence / "mutants" / "FAKE" / "2-tests" / "launch.json").read_text(encoding="utf-8"))
        assert launch["timed_out"] and not launch["terminated"] and "killed the launcher" in launch["termination"]
    finally:
        kill_synthetic(pidfile, b"3599.75")


@needs_bwrap
def test_a_quarantine_during_the_final_baseline_is_reported_as_not_restored(world: dict[str, Path]) -> None:
    pidfile = world["tmp"] / "orphan.pid"
    survivor = mutant("SURVIVE", 'WRITE = ""', 'WRITE = ""  # FAKE-LAUNCH')
    try:
        status, found, evidence = run_campaign(world, "final", [survivor], timeout=6.0, confirmed=False,
                                               bwrap=str(fake_launcher(world, "orphan-final")))
        scratch = world["tmp"] / "sfinal" / "w0"
        assert b"3599.75" in Path(f"/proc/{pidfile.read_text(encoding='ascii')}/cmdline").read_bytes()
        assert by_id(found)["SURVIVE"]["outcome"] == "SURVIVED", "the mutants ran before the final baseline"
        assert status == mh.EXIT_FAILED and "quarantined" in found["aborted"]
        assert found["copies_restored"] == {"w0": False}, "verified before the final baseline, quarantined in it"
        assert found["quarantined"]["w0"]["reason"].startswith("w0 tests: the harness killed the launcher")
        assert str(scratch) in (evidence / "QUARANTINE.md").read_text(encoding="utf-8")
        launch = json.loads((evidence / "baseline-after" / "w0" / "S1" / "2-tests" / "launch.json")
                            .read_text(encoding="utf-8"))
        assert launch["timed_out"] and not launch["terminated"]
        assert (scratch / "h" / "left-by-a-sandbox").is_file(), "not reset"
        assert (scratch / "r" / "orphan-stray.txt").is_file(), "the copy was neither inspected nor rebuilt"
    finally:
        kill_synthetic(pidfile, b"3599.75")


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
    world = small_world(tmp_path, files)
    inv = {"schema": mh.SCHEMA, "name": "order", "security_sensitive": True,
           "mutants": [mutant("M", "VALUE = 1", "VALUE = 3", ["tests/test_order.py"], file="pkg/a.py")]}
    status, found, _ = run_campaign(world, "order", None, inv=inv)
    assert by_id(found)["M"]["outcome"] == "INCONCLUSIVE" and "persists" in by_id(found)["M"]["detail"]
    assert status == mh.EXIT_FAILED and not all(r["ok"] for r in found["baseline_after"])


FAKE_LAUNCHER = '''#!{python}
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
boot = json.loads(args[-1])
target = Path(boot.get("cwd", "/nonexistent")) / "pkg" / "calc.py"
mutated = target.is_file() and b"FAKE-LAUNCH" in target.read_bytes()
direct = "import json, os, sys; a = json.loads(sys.argv[1]); os.execv(a['argv'][0], a['argv'])"   # no confirmation
junit = any(a.startswith("--junitxml") for a in boot.get("argv", []))


def orphan():
    if os.fork() == 0:  # a synthetic descendant that outlives its launcher, which the harness kills on timeout
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        os.closerange(3, 4096)
        (target.parents[2] / "h" / "left-by-a-sandbox").write_text("still running")
        (target.parents[1] / "orphan-stray.txt").write_text("in the copy")
        Path({pidfile!r}).write_text(str(os.getpid()))
        os.execv("/usr/bin/sleep", ["sleep", "3599.75"])
    time.sleep(3600)


if {mode!r} == "collect-unconfirmed" and "--collect-only" in boot.get("argv", []):
    args[-2] = direct
elif {mode!r} == "orphan-final" and junit and not mutated:
    counter = Path({pidfile!r} + ".runs")
    runs = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(runs))
    if runs == 2:           # the second unmutated test run: the final baseline's
        orphan()
elif mutated and junit and {mode!r} != "orphan-final":
    if {mode!r} == "exit1":
        sys.exit(1)        # the launcher fails without starting anything (bubblewrap's setup failure status)
    if {mode!r} == "orphan":
        orphan()
    args[-2] = direct
os.execv("{bwrap}", ["{bwrap}", *args])
'''


def fake_launcher(world: dict[str, Path], mode: str) -> Path:
    launcher = world["tmp"] / f"fake-{mode}"
    launcher.write_text(FAKE_LAUNCHER.format(python=sys.executable, mode=mode, pidfile=str(world["tmp"] / "orphan.pid"),
                                             bwrap=shutil.which("bwrap", path="/usr/bin:/bin")), encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


def command_line(pid: int) -> bytes:
    """The command line of process *pid*, in one read; empty when that process has ended, also during the read. (Asking
    first whether it exists and reading then fails if it ends in between.)"""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return b""


def test_the_command_line_of_a_process_that_ends_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    with subprocess.Popen([sys.executable, "-I", "-S", "-c", "print(flush=True); input()  # 3599.0"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        assert proc.stdout is not None and proc.stdout.readline()      # (right after Popen it may still be empty)
        assert b"3599.0" in command_line(proc.pid)
        proc.kill()
    assert command_line(proc.pid) == b""          # reaped: its entry in /proc is gone
    gone: list[Path] = []

    def ends_during_the_read(path: Path) -> bytes:
        gone.append(path)
        raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", ends_during_the_read)
        assert command_line(os.getpid()) == b""
        assert len(gone) == 1

        def denied(_path: Path) -> bytes:         # any other error says nothing about its end
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        patch.setattr(Path, "read_bytes", denied)
        with pytest.raises(PermissionError):
            command_line(os.getpid())


def kill_synthetic(pidfile: Path, marker: bytes) -> None:
    """Kill a synthetic process this test started (only if its command line still carries *marker*)."""
    if pidfile.is_file():
        pid = int(pidfile.read_text(encoding="ascii"))
        try:
            if marker in Path(f"/proc/{pid}/cmdline").read_bytes():
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@needs_bwrap
@pytest.mark.parametrize("mode", ["exit1", "no-confirmation"])
def test_a_launch_without_established_isolation_is_infrastructure_never_killed(world: dict[str, Path],
                                                                               mode: str) -> None:
    launcher = fake_launcher(world, mode)
    kill = mutant("FAKE", "if value < low:", "if value > low:  # FAKE-LAUNCH")
    status, found, evidence = run_campaign(world, mode, [kill, mutant("NEXT", "value >= 10", "value > 10")],
                                           bwrap=str(launcher))
    result = by_id(found)["FAKE"]
    assert (result["outcome"], result["infrastructure_class"]) == ("INFRASTRUCTURE", "isolation"), result
    assert_stopped_at(found, status, "FAKE", ["NEXT"])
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
                                           weaken=frozenset({weakening}), workers=2)
    assert status == mh.EXIT_REFUSED and "no mutant was executed" in found["refused"]
    classes = json.loads((evidence / "preflight" / "w0" / "preflight.json").read_text(encoding="utf-8"))["classes"]
    assert not classes[failing]["ok"], classes[failing]
    assert not (evidence / "mutants").exists() and "baseline_before" not in found and "mutants" not in found
    assert list(found["preflight"]) == ["w0"] and not (evidence / "preflight" / "w1").exists(), "stopped at w0"
    assert found["first_failure"] == {"phase": "preflight", "worker": 0, "kind": "isolation",
                                      "detail": found["first_failure"]["detail"], "evidence": "preflight/w0"}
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
    assert checks["the copy and the scratch directory are unchanged after the canary"]["ok"]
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
    retarget = {"from": {"file": "pkg/calc.py", "target": "if value < low:", "replacement": "if value > low:"},
                "reason": "clamp moved to limits"}
    after_inv = [mutant("CLAMP-LOW", "if value < low:", "if value > low:", file="pkg/limits.py", retargets=retarget),
                 mutant("LABEL", "value >= 10", "value > 10")]
    _, after, _ = run_campaign(world, "after", after_inv, workers=2)
    report = mh.compare(before, after)
    assert report["passed"] and [(e["id"], e["kind"]) for e in report["retargeted"]] == [("CLAMP-LOW", "moved")]
    assert report["kill_set_after"] == ["CLAMP-LOW"] and not report["tests_lost"]
    weakened = [mutant("CLAMP-LOW", '"""Moved."""', '"""Moved, unchanged."""', file="pkg/limits.py",
                       retargets={**retarget, "approval": "fixture"}), mutant("LABEL", "value >= 10", "value > 10")]
    _, lost, _ = run_campaign(world, "lost", weakened)
    report = mh.compare(before, lost)
    assert not report["passed"] and report["lost_kills"] == [{"id": "CLAMP-LOW", "after": "SURVIVED"}]
    assert report["retargeted"][0]["kind"] == "changed"
