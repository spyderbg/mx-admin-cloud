# Mutation Testing — Harness Validity Requirements

A mutation check proves that a test suite detects a defect: each **mutant** is a small deliberate change to the implementation, and a mutant is **killed** only when a test **fails** because of it. A harness that cannot tell a failing assertion from a broken environment produces a perfect score that proves nothing.

## The failure this prevents (Issue #104, 2026-12-06)

The B4 and B5 mutation harnesses copied only `feature_coordinator/` into their scratch directory. The test modules also load files from the repository root (`.github/scripts/worker_issue_labels.py` through `test_fc_issue_planning`, `docs_agents/coordination/project-config.example.yaml` through `fc_helpers`). Every mutant therefore ended in a test **collection error** (`1 error in 0.2s`) and was counted as killed: 58/58 and 39/39 reported, zero assertions run. There was no unmutated baseline, which would have failed the same way and exposed it at once.

The first run of the corrected harness then exposed a second, subtler defect: Python reuses a cached `.pyc` while the source file's **size and whole-second mtime** still match. Restoring a file and writing the next mutant of the same file within one second, with a replacement of equal length (for example two swapped strings), made the next test run execute the *previous* version. A mutant the tests do kill was reported as surviving. That run was stopped and discarded; the harness now runs without any bytecode cache. The corrected harness and its full results are kept with the Issue #104 evidence.

## Requirements for every mutation harness

1. **Never mutate the working tree.** Apply mutants to a scratch copy. Hash the working tree (every tracked and untracked file, plus `git status` and `git diff`) before and after; it must be byte-identical.
2. **Copy the whole implementation tree,** not one package: every tracked and untracked, non-ignored file (`git ls-files -co --exclude-standard`). Do not guess the test dependencies; verify the copy byte-for-byte.
3. **Run an unmutated baseline first,** with exactly the command and test selection the mutants use, in every scratch copy. Any failure, error or empty collection **aborts** the run before the first mutant.
4. **Verify each mutation was applied:** its target occurs exactly once; the written file differs and contains the replacement; a mutant that does not parse is invalid and never run.
5. **Classify outcomes separately:**
   - **killed** — a test failed with the mutant, and the same failing tests pass again on the restored copy;
   - **survived** — the suite passed;
   - **invalid** — not applicable, does not parse, or makes its module unimportable;
   - **inconclusive** — collection or fixture-setup errors, a timeout, a harness exception, or a failure that recurs without the mutant.
   Collection errors, missing files, configuration problems and harness failures are **never** counted as killed.
6. **Restore and verify** the scratch file (hash) after every mutant, and compare every scratch copy with its manifest at the end.
7. **Run a final unmutated baseline** after the mutants.
8. **Keep the evidence:** each mutant's diff, command, output and confirmation.
9. **Report duplicates, ineffective and equivalent mutants explicitly.** A survivor is investigated: a coverage gap gets a focused test, a real defect gets fixed, and an equivalent mutant is documented with the reason. Tests are never weakened or bent only to raise the score.
10. **Isolate parallel runs:** each worker has its own scratch copy and its own pytest `--basetemp` (pytest's default temporary directory cleanup is not safe across concurrent sessions).
11. **No bytecode cache in the scratch copy:** run every interpreter with `-B` / `PYTHONDONTWRITEBYTECODE=1`, copy no `.pyc`, and abort when one appears. Never rely on mtimes to invalidate compiled code between mutants.
12. **Re-target, don't drop:** when the implementation moves, re-target a mutant to the code's new location, or mark it superseded (the same behaviour mutated elsewhere) or retired (the behaviour was removed by an approved decision), and say which.

A score is only reported together with the baseline results, the counts per outcome and the working-tree identity check.
