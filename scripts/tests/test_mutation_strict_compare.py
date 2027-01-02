"""The strict comparison of two mutation campaigns (Issue #129, scripts/mutation_strict_compare.py), on results as a
campaign writes them. No campaign runs."""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

import mutation_harness as mh
import mutation_strict_compare as msc

from test_mutation_harness import BASE, campaign_results, mutant

TOOL = Path(__file__).resolve().parents[1] / "mutation_strict_compare.py"
FINDINGS = ("other_changes", "definition_changes", "differences", "invalid", "unstable", "incomplete_evidence")


def name(test: str) -> str:
    return f"tests.test_calc::{test}"


def campaign(first: str = "ab", second: str | None = None, **extra: Any) -> dict[str, Any]:
    """A campaign that killed mutant A; each letter is a test that failed in the first and in the second run."""
    runs = set(first), set(first if second is None else second)
    result = campaign_results(BASE, {"A": "KILLED"}, **{"tests": TESTS, **extra})
    killed = result["mutants"][0]
    killed.update(failing_tests=[name(t) for t in sorted(runs[0] & runs[1])],
                  unstable_failures=[name(t) for t in sorted(runs[0] ^ runs[1])],
                  runs=[{"kind": "import", "report": None},
                        *({"kind": kind, "report": {"counts": {"failed": len(run)}}}
                          for kind, run in zip(("tests", "tests-repeat"), runs)),
                        {"kind": "tests-restored", "report": {"counts": {"failed": 0}}}])
    return result


TESTS = {"tests/test_calc.py": [name(t) for t in "abcd"]}


def found(report: dict[str, Any]) -> set[str]:
    assert report["passed"] is (report["comparison"]["passed"] and report["evaluated"]
                                and not any(report[key] for key in FINDINGS))
    return {key for key in FINDINGS if report[key]}


def test_identical_stable_failures_pass() -> None:
    report = msc.compare_strict(campaign(), campaign())
    assert report["passed"] and report["evaluated"] and not found(report)


@pytest.mark.parametrize("after, removed, added", [
    ("abc", "", "c"),                # more
    ("a", "b", ""),                  # fewer
    ("ac", "b", "c"),                # as many, but others
])
def test_different_stable_failures_are_found_by_identity_not_by_count(after: str, removed: str, added: str) -> None:
    before, now = campaign("ab"), campaign(after)
    report = msc.compare_strict(before, now)
    assert found(report) == {"differences"} and not report["passed"]
    assert report["differences"] == [{"id": "A", "outcome": ["KILLED", "KILLED"],
                                      "failing_before_only": [name(t) for t in removed],
                                      "failing_after_only": [name(t) for t in added]}]
    assert mh.compare(before, now)["passed"] and report["comparison"]["passed"], "the other comparison is unchanged"


@pytest.mark.parametrize("before, after, unstable", [
    (("abc", "ab"), ("ab", "ab"), [("before", "c")]),
    (("ab", "ab"), ("ab", "abc"), [("after", "c")]),
    (("abc", "ab"), ("ab", "abd"), [("before", "c"), ("after", "d")]),
    (("abc", "ab"), ("abc", "ab"), [("before", "c"), ("after", "c")]),         # the same one on both sides
    (("abc", "abd"), ("ab", "ab"), [("before", "cd")]),                        # equal totals in both runs
])
def test_a_test_that_failed_in_one_run_only_prevents_a_pass_and_is_named_with_its_side(
        before: tuple[str, str], after: tuple[str, str], unstable: list[tuple[str, str]]) -> None:
    """The stable failures are identical every time, which is all that the former check looked at."""
    was, now = campaign(*before), campaign(*after)
    report = msc.compare_strict(was, now)
    assert found(report) == {"unstable"} and not report["passed"]
    assert report["unstable"] == [{"id": "A", "side": side, "tests": [name(t) for t in tests]}
                                  for side, tests in unstable]
    assert mh.compare(was, now)["passed"]


def remove(key: str) -> Callable[[dict[str, Any]], Any]:
    return lambda killed: killed.pop(key)


@pytest.mark.parametrize("damage, reason", [
    (remove("unstable_failures"), "no list of the tests that failed in one run only"),
    (lambda killed: killed.update(unstable_failures="none"), "malformed"),
    (lambda killed: killed.update(unstable_failures=[1]), "malformed"),
    (remove("runs"), "no valid count of the failed tests of its run 'tests'"),
    (lambda killed: killed["runs"].pop(2), "no valid count of the failed tests of its run 'tests-repeat'"),
    (lambda killed: killed["runs"][2].update(report=None),
     "no valid count of the failed tests of its run 'tests-repeat'"),
    (lambda killed: killed["runs"][1]["report"]["counts"].update(failed=3), "contradict its runs' counts [3, 2]"),
    (lambda killed: killed["runs"][1]["report"]["counts"].update(failed=1), "contradict its runs' counts [1, 2]"),
])
@pytest.mark.parametrize("side", ["before", "after"])
def test_missing_or_contradictory_evidence_is_never_taken_for_no_instability(damage: Callable[[dict[str, Any]], Any],
                                                                             reason: str, side: str) -> None:
    results = {"before": campaign(), "after": campaign()}
    damage(results[side]["mutants"][0])
    report = msc.compare_strict(results["before"], results["after"])
    assert found(report) == {"incomplete_evidence"} and not report["passed"]
    assert [(gap["id"], gap["side"], reason in gap["reason"]) for gap in report["incomplete_evidence"]] == [
        ("A", side, True)]


def count(value: Any) -> Callable[[dict[str, Any]], Any]:
    return lambda killed: killed["runs"][1]["report"]["counts"].update(failed=value)


@pytest.mark.parametrize("damage, reason", [
    *((lambda killed, key=key, value=value: killed.update({key: value}), "a malformed list of tests")
      for key in ("failing_tests", "unstable_failures")
      for value in ([1, 2], [["a"]], [{}], [None], "ab", {"a": 1}, 7, True, [name("a"), name("a")])),
    *((lambda killed, value=value: killed.update(runs=value), "no valid count") for value in (7, "tests", {}, [7])),
    (lambda killed: killed["runs"].append("tests"), "no valid count"),
    (lambda killed: killed["runs"].append(killed["runs"][1]), "no valid count"),               # which of the two?
    *((lambda killed, value=value: killed["runs"][1].update(report=value), "no valid count")
      for value in (7, [], {}, {"counts": None}, {"counts": [2]}, {"counts": {}})),
    *((count(value), "no valid count") for value in (True, False, -2, 2.0, "2", None, [2])),
    (lambda killed: killed.update(failing_tests=[name("a"), name("x")]), "not in its baseline: ['tests.test_calc::x']"),
    (lambda killed: (killed.update(unstable_failures=[name("x")]), count(3)(killed)), "not in its baseline"),
])
@pytest.mark.parametrize("sides", [("before",), ("after",), ("before", "after")])
def test_malformed_evidence_is_reported_and_never_passes_or_raises(damage: Callable[[dict[str, Any]], Any], reason: str,
                                                                   sides: tuple[str, ...]) -> None:
    """Also when both campaigns are damaged in the same way, and so are equal."""
    results = {"before": campaign(), "after": campaign()}
    for side in sides:
        damage(results[side]["mutants"][0])
    report = msc.compare_strict(results["before"], results["after"])
    assert report["evaluated"] and not report["passed"] and "incomplete_evidence" in found(report)
    assert [(gap["id"], gap["side"]) for gap in report["incomplete_evidence"]] == [("A", side) for side in sides]
    assert all(reason in gap["reason"] for gap in report["incomplete_evidence"])
    json.dumps(report)


def test_a_count_of_true_is_not_one_failure() -> None:
    results = [campaign("a"), campaign("a")]
    for result in results:
        count(True)(result["mutants"][0])
    assert found(msc.compare_strict(*results)) == {"incomplete_evidence"}


def test_a_failure_has_to_be_in_the_baseline_of_the_mutant_s_own_selection() -> None:
    """Another selection of the same campaign has the test; that is not enough."""
    mutants = [BASE[0], mutant("B", BASE[1]["target"], BASE[1]["replacement"], ["tests/test_more.py"])]
    tests = {**TESTS, "tests/test_more.py": ["tests.test_more::x"]}
    results = [campaign_results(mutants, {"A": "KILLED"}, tests) for _ in range(2)]
    for result in results:
        result["mutants"][0].update({k: v for k, v in campaign()["mutants"][0].items()
                                     if k in ("failing_tests", "unstable_failures", "runs")})
    assert msc.compare_strict(*results)["passed"]
    results[1]["mutants"][0]["failing_tests"] = [name("a"), "tests.test_more::x"]
    report = msc.compare_strict(*results)
    assert found(report) == {"differences", "incomplete_evidence"}
    assert "not in its baseline: ['tests.test_more::x']" in report["incomplete_evidence"][0]["reason"]


@pytest.mark.parametrize("value, reason", [
    ([name("a")], "not killed, but"), ([name("x")], "not in its baseline"), ([1], "malformed"), ("ab", "malformed")])
def test_a_survivor_with_failing_tests_is_contradictory(value: Any, reason: str) -> None:
    results = [campaign(), campaign()]
    for result in results:
        result["mutants"][1]["failing_tests"] = value
    report = msc.compare_strict(*results)
    assert found(report) == {"incomplete_evidence"}
    assert [(g["id"], reason in g["reason"]) for g in report["incomplete_evidence"]] == [("B", True)] * 2


@pytest.mark.parametrize("tests, evaluated", [([1, 2], True), ("ab", True), ([["a"]], False), (7, False)])
def test_a_malformed_baseline_never_passes(tests: Any, evaluated: bool) -> None:
    """`compare` accepts the first two, and raises for the others; it stays as it is."""
    results = [campaign_results(BASE), campaign_results(BASE)]
    for result in results:
        for run in result["baseline_before"]:
            run["tests"] = tests
    report = msc.compare_strict(*results)
    assert not report["passed"] and report["evaluated"] is evaluated
    assert found(report) == ({"incomplete_evidence"} if evaluated else set())
    if not evaluated:
        assert "malformed results" in report["comparison"]["problems"][0]


@pytest.mark.parametrize("key", ["selections", "baseline_before"])
@pytest.mark.parametrize("value", [None, 7, [], {}, "x", [7], {"S1": None}, {"S1": [["a"]]}])
def test_results_without_valid_selections_or_baselines_never_pass(key: str, value: Any) -> None:
    results = [campaign(), campaign()]
    for result in results:
        result[key] = value
    report = msc.compare_strict(*results)
    assert not report["passed"] and (report["comparison"]["problems"] or "incomplete_evidence" in found(report))


def test_results_that_are_no_evidence_are_not_evaluated() -> None:
    partial = {**campaign(), "partial": True}
    report = msc.compare_strict(campaign(), partial)
    assert not report["evaluated"] and not report["passed"] and report["comparison"]["problems"]


def test_every_other_change_is_a_finding_also_one_that_compare_accepts() -> None:
    more = campaign(tests={"tests/test_calc.py": [name(t) for t in "abcde"]})
    assert mh.compare(campaign(), more)["passed"]
    assert msc.compare_strict(campaign(), more)["other_changes"] == ["tests_added"]
    reworded = campaign()
    other = campaign_results([mutant("A", BASE[0]["target"], BASE[0]["replacement"], rationale="another"), BASE[1]],
                             {"A": "KILLED"}, TESTS)
    other["mutants"][0].update({k: reworded["mutants"][0][k] for k in ("failing_tests", "unstable_failures", "runs")})
    assert msc.compare_strict(reworded, other)["definition_changes"] == [{"id": "A", "changed": ["rationale"]}]
    better = campaign_results(BASE, {"A": "KILLED", "B": "KILLED"})
    report = msc.compare_strict(campaign_results(BASE, {"A": "KILLED"}), better)
    assert report["comparison"]["passed"] and [d["id"] for d in report["differences"]] == ["B"]
    invalid = [campaign_results(BASE, {"A": "SURVIVED", "B": "INVALID"}) for _ in range(2)]
    assert found(msc.compare_strict(*invalid)) == {"invalid"}


def test_a_lost_kill_fails_both_comparisons() -> None:
    report = msc.compare_strict(campaign(), campaign_results(BASE, tests=TESTS))
    assert not report["comparison"]["passed"] and not report["passed"] and found(report) == {"differences"}


def test_the_inputs_are_not_changed() -> None:
    before, after = campaign("abc", "ab"), campaign()
    copies = copy.deepcopy((before, after))
    msc.compare_strict(before, after)
    assert (before, after) == copies


def test_the_command_reports_writes_once_and_never_overwrites(tmp_path: Path) -> None:
    for side, result in (("before", campaign("abc", "ab")), ("after", campaign())):
        (tmp_path / f"{side}.json").write_text(json.dumps(result), encoding="utf-8")

    def tool(before: str, after: str, out: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-B", str(TOOL), "--before", before, "--after", after, "--out", out],
                              cwd=tmp_path, capture_output=True, text=True, check=False)
    path = {n: str(tmp_path / f"{n}.json") for n in ("before", "after", "out", "same", "none")}
    unstable = tool(path["before"], path["after"], path["out"])
    assert unstable.returncode == mh.EXIT_FINDINGS, unstable.stderr
    assert unstable.stdout.splitlines()[0] == f"unstable  A (before): {name('c')}"
    written = Path(path["out"]).read_bytes()
    assert json.loads(written)["schema"] == msc.SCHEMA and json.loads(written)["passed"] is False
    again = tool(path["after"], path["after"], path["out"])
    assert again.returncode == mh.EXIT_REFUSED and "never overwritten" in again.stderr
    assert Path(path["out"]).read_bytes() == written
    assert tool(path["after"], path["after"], path["same"]).returncode == mh.EXIT_OK
    damaged = campaign()
    damaged["mutants"][0]["failing_tests"] = [["a"]]
    for file, content, status in (("list", damaged, mh.EXIT_FINDINGS),
                                  ("surrogate", {**campaign(), "x": "\ud800"}, mh.EXIT_USAGE)):
        (tmp_path / f"{file}.json").write_text(json.dumps(content), encoding="utf-8")
        refused = tool(str(tmp_path / f"{file}.json"), path["after"], str(tmp_path / f"{file}-out.json"))
        assert refused.returncode == status and "Traceback" not in refused.stderr
    for before in ("before.json", path["none"]):                                  # a relative path; no such file
        refused = tool(before, path["after"], str(tmp_path / "never.json"))
        assert refused.returncode == mh.EXIT_USAGE and not (tmp_path / "never.json").exists()
