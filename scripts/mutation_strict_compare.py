#!/usr/bin/env python3
"""Strict comparison of two mutation campaigns (Issue #129): `mutation_harness.py compare`, and every mutant the same.

    python3 scripts/mutation_strict_compare.py --before RESULTS --after RESULTS --out FILE

For a change that must leave every mutant's result as it was (the same inventory before and after, for example a
relocation of code). The harness's own `compare` asks for a preserved kill set only; it is unchanged and is part of
this comparison. The policy and its limits: docs_agents/coordination/mutation-testing.md, "Strict comparison".

A mutant's tests run twice with the mutation. Its `failing_tests` are those that failed in both runs; they are compared
by identity. A test that failed in one run only (`unstable_failures`) is in neither campaign's `failing_tests`, so that
comparison cannot see it. It is therefore a finding of its own, with the mutant and the campaign, also when both
campaigns have the same one. A campaign that does not show how many there were is a finding too, never "none".

Read-only, apart from --out. Exit status: 0 passed, 1 a finding, 2 usage error, 3 --out exists.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import mutation_harness as mh

SCHEMA = "mutation-strict-comparison/1"
# What `compare` only reports, as long as it is declared or an addition; here any entry is a finding.
REPORTED_CHANGES = ("status_changes", "suites_added", "suites_removed", "tests_added", "tests_lost", "exclusions_added",
                    "exclusions_removed")
DEFINITION = ("target", "replacement", "suites", "rationale")      # the file may change (a declared relocation)
REPEATED = ("tests", "tests-repeat")                               # the two runs with the mutation


def _identities(value: Any) -> bool:
    """Whether *value* is a list of different test identities."""
    return isinstance(value, list) and all(isinstance(v, str) for v in value) and len(set(value)) == len(value)


def evidence_gap(mutant: dict[str, Any]) -> str | None:
    """Why the record of a killed mutant does not show which tests failed in one run only (None: it does). The list
    alone is not trusted: it has to agree with the failures that were counted in each of the two runs."""
    stable, unstable = mutant.get("failing_tests"), mutant.get("unstable_failures")
    if not _identities(stable) or not _identities(unstable):
        return "no list of the tests that failed in one run only" if unstable is None else "a malformed list of tests"
    counts = []
    for kind in REPEATED:
        runs = [r for r in mutant.get("runs") or () if isinstance(r, dict) and r.get("kind") == kind]
        failed = ((runs[0].get("report") or {}).get("counts") or {}).get("failed") if len(runs) == 1 else None
        if not isinstance(failed, int):
            return f"no count of the failed tests of its run {kind!r}"
        counts.append(failed)
    if set(stable) & set(unstable) or min(counts) < len(stable) or sum(counts) != 2 * len(stable) + len(unstable):
        return f"its lists ({len(stable)} in both runs, {len(unstable)} in one) contradict its runs' counts {counts}"
    return None


def compare_strict(before: dict[str, Any], after: dict[str, Any],
                   inventories: tuple[bytes | None, bytes | None] = (None, None)) -> dict[str, Any]:
    """The report. It passes only when `compare` passes and nothing at all is found here."""
    base = mh.compare(before, after, inventories)
    report: dict[str, Any] = {"schema": SCHEMA, "passed": False, "comparison": base, "evaluated": not base["problems"],
                              "other_changes": [], "definition_changes": [], "differences": [], "invalid": [],
                              "unstable": [], "incomplete_evidence": []}
    if base["problems"]:                # results that are no basis for a comparison: nothing below would mean anything
        return report
    sides = {name: {m["id"]: m for m in result["mutants"]} for name, result in (("before", before), ("after", after))}
    report["other_changes"] = [key for key in REPORTED_CHANGES if base[key]]
    for mutant_id in sorted(set(sides["before"]) & set(sides["after"])):
        was, now = sides["before"][mutant_id], sides["after"][mutant_id]
        changed = [key for key in DEFINITION if was.get(key) != now.get(key)]
        if changed:
            report["definition_changes"].append({"id": mutant_id, "changed": changed})
        failing = [set(m.get("failing_tests") or ()) for m in (was, now)]
        if was.get("outcome") != now.get("outcome") or failing[0] != failing[1]:
            report["differences"].append({"id": mutant_id, "outcome": [was.get("outcome"), now.get("outcome")],
                                          "failing_before_only": sorted(failing[0] - failing[1]),
                                          "failing_after_only": sorted(failing[1] - failing[0])})
    for side, mutants in sides.items():
        for mutant_id, mutant in sorted(mutants.items()):
            if mutant.get("outcome") == "INVALID":
                report["invalid"].append({"id": mutant_id, "side": side})
            if mutant.get("outcome") != "KILLED":
                continue
            if mutant.get("unstable_failures") and _identities(mutant["unstable_failures"]):
                report["unstable"].append({"id": mutant_id, "side": side, "tests": mutant["unstable_failures"]})
            gap = evidence_gap(mutant)
            if gap:
                report["incomplete_evidence"].append({"id": mutant_id, "side": side, "reason": gap})
    report["passed"] = base["passed"] and not any(report[key] for key in (
        "other_changes", "definition_changes", "differences", "invalid", "unstable", "incomplete_evidence"))
    return report


def _read(value: str, option: str) -> tuple[dict[str, Any], bytes | None]:
    """A results.json and, for results that do not embed it, the inventory next to it."""
    path = mh.absolute(value, option)
    try:
        result, sibling = json.loads(path.read_text(encoding="utf-8")), path.parent / "inventory.json"
        if not isinstance(result, dict):
            raise ValueError("not a JSON object")
        return result, sibling.read_bytes() if sibling.is_file() else None
    except (OSError, ValueError) as exc:
        raise mh.HarnessError(f"unreadable results: {exc}", mh.EXIT_USAGE) from exc


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="mutation_strict_compare.py", description=__doc__.split("\n\n", 1)[0])
    for option in ("--before", "--after", "--out"):
        parser.add_argument(option, required=True)
    args = parser.parse_args(argv)
    try:
        (before, raw_before), (after, raw_after) = _read(args.before, "--before"), _read(args.after, "--after")
        out: Path = mh.absolute(args.out, "--out")
        if out.exists():
            raise mh.HarnessError(f"{out} exists (evidence is never overwritten)")
        report = compare_strict(before, after, (raw_before, raw_after))
        mh.write_json(out, report)
    except mh.HarnessError as exc:
        print(f"mutation_strict_compare: {exc}", file=sys.stderr)
        return exc.status
    for entry in report["unstable"]:
        print(f"unstable  {entry['id']} ({entry['side']}): {', '.join(entry['tests'])}")
    for entry in report["incomplete_evidence"]:
        print(f"no evidence  {entry['id']} ({entry['side']}): {entry['reason']}")
    for entry in report["differences"]:
        print(f"different  {entry['id']}: {json.dumps(entry, sort_keys=True)}")
    print(json.dumps({"passed": report["passed"], "evaluated": report["evaluated"],
                      "comparison_passed": report["comparison"]["passed"], "problems": report["comparison"]["problems"],
                      "other_changes": report["other_changes"], "definition_changes": report["definition_changes"],
                      "differences": len(report["differences"]), "invalid": report["invalid"],
                      "unstable": len(report["unstable"]),
                      "incomplete_evidence": len(report["incomplete_evidence"])}, sort_keys=True))
    return mh.EXIT_OK if report["passed"] else mh.EXIT_FINDINGS


if __name__ == "__main__":
    sys.exit(main())
