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

## Harness (`scripts/mutation_harness.py`)

[`scripts/mutation_harness.py`](../../scripts/mutation_harness.py) (Issue #109) is the repository's reusable harness. It enforces the twelve requirements above, the review requirements R1, R2 and R6, and the coverage requirements MC1–MC6 below. Mutation checks of security-sensitive code (Phase F: F4, F5, F6 hooks, F8.1, F10, F11, F13) use it. It imports nothing from `feature_coordinator`, uses only the standard library, and needs `bwrap` (bubblewrap).

```text
python3 scripts/mutation_harness.py check     --repo REPO --inventory FILE
python3 scripts/mutation_harness.py preflight --repo REPO --scratch DIR --python PY --evidence DIR
python3 scripts/mutation_harness.py run       --repo REPO --scratch DIR --python PY --inventory FILE --evidence DIR \
                                              [--workers N] [--timeout SECONDS] [--only ID[,ID...]]
python3 scripts/mutation_harness.py compare   --before RESULTS --after RESULTS --out FILE
```

- **Paths.** Every path argument must be absolute; the caller's working directory is never used. `--python` is the interpreter that runs the tests (pytest installed); its prefix is exposed read-only.
- **More options** (`preflight`, `run`): `--allow-dirty` (copy tracked changes and untracked files; the fingerprint records them), `--protect PATH` (one more path that must be invisible), `--expose-ro PATH` (one more read-only toolchain path, e.g. Node.js), `--path DIR` (a `PATH` entry inside `/usr` or an exposed path), `--socket-reserve N` (bytes reserved below the basetemp for AF_UNIX sockets, default 48).
- **Refused locations.** A scratch or evidence directory inside the repository, its Git directories (including a worktree's shared Git directory), a protected path, a real `HOME`'s sensitive directories, or each other; an evidence directory that the sandbox could read; an evidence or scratch directory that is not new or empty (evidence is never overwritten). A scratch path whose deepest expected socket (`<scratch>/w<N>/t` plus the reserve) would exceed 107 bytes is refused before anything runs.
- **Scratch.** Each worker gets `<scratch>/w<N>/`: the disposable copy `r/`, `HOME` `h/`, pytest's basetemp `t/`, the JUnit report `j/`, `/tmp` `x/` and `/dev/shm` `m/`. The copies are kept after the run for inspection; nothing is deleted automatically.
- **Exit status of `run`.** 0: a valid campaign whose every survivor is dispositioned as equivalent. 1: a valid campaign with findings (an undispositioned survivor, an INVALID mutant, a contradicted equivalence claim, or a partial `--only` run). 2: usage or inventory error. 3: refused before any mutant (unsafe configuration, isolation not established). 4: a baseline failed, no mutant was applied. 5: a mutant ended INFRASTRUCTURE (the campaign stopped there) or INCONCLUSIVE. 6: the campaign failed (the original repository changed, a copy could not be restored, a sandbox's termination could not be confirmed, an integrity failure or a harness exception stopped it, the final baseline failed, or the run was interrupted).

### Copies and fingerprints (rules 1, 2, 6, 11; R2)

- The copy is standalone: the files of `git ls-files -co --exclude-standard`, verified entry by entry (content hash, permission bits, link target) against the source manifest, with no Git metadata, no ignored file and no bytecode. The harness never uses `git worktree add` and never writes to any Git directory: its Git commands on the original repository are read-only, run with `GIT_OPTIONAL_LOCKS=0`, and read a private temporary copy of the index (`GIT_INDEX_FILE`). The copy is needed because `git diff` rewrites the index of a stat-dirty file even with `GIT_OPTIONAL_LOCKS=0`; for a worktree that index lies in the main checkout's shared Git directory.
- Symlinks are copied only when they stay inside the tree. Untracked files with credential-like names (`.env`, `*.pem`, `*.key`, `auth.json`, …) are refused.
- After every sandboxed run the copy's complete state (every directory, file and link, ignored and untracked entries included) is compared with the expected state. Any difference is the infrastructure class `filesystem`: for example a `.pyc` written by a child started with `python -I` (which ignores `PYTHONDONTWRITEBYTECODE`), an ignored log file or an untracked file. The harness never relies on `PYTHONDONTWRITEBYTECODE` to keep bytecode out; it detects bytecode. A copy that changed is rebuilt from the original repository before the next mutant, after its evidence is kept.
- The mutated file is restored after every mutant and verified by hash and by the copy's whole state; a restoration that cannot be verified stops the campaign.
- The original repository is fingerprinted before the campaign and again after it, also after a refused, aborted or failed run: `HEAD`, `git status --porcelain --ignored -uall`, the hash of `git diff --binary HEAD`, and the hash of every untracked and every ignored file. Both fingerprints are kept in the evidence; if they differ, the run fails (exit 6).

### Host-side filesystem boundary (R2 of the F3 review)

The tests run in the sandbox, but the harness itself runs outside it and reads, writes and removes paths that a sandbox could write: the worker's scratch directory (the copy, `HOME`, the basetemp, the reports, `/tmp`, `/dev/shm`). It never trusts such a path because the sandbox was established:

- A sandbox's scratch directory is examined only after the sandbox is **confirmed terminated**, by positive evidence only (R5 of the F3 review): the verified pidfd of the sandbox's init became readable (the init of a PID namespace cannot finish exiting before the kernel has killed and reaped every other process of the namespace); the reported init no longer exists; bubblewrap reported its `exit-code` (it writes it once the init has exited); or bubblewrap ended by itself, never signalled by the harness, without ever reporting a sandbox (it reports one as soon as it creates it). The exit of a launcher the harness killed proves nothing about its sandbox, and neither does the end of a worker's thread: the registry of sandboxes records, per scratch directory, every sandbox still registered and every one whose termination was not confirmed.
- The harness records the identity (device and inode) of the worker directory and of every scratch part it creates. After each run it checks that each part is still that real directory: a symlink, a special file, a missing part or another directory under the same name (for example a replaced copy root) is a **containment violation**.
- Reports (`report.xml`, the collector's `collected.json`) are read component by component from the worker directory's descriptor with `O_NOFOLLOW` (and non-blocking), and only when the file is a regular file of the harness's user with a single link and at most 64 MiB. A JUnit report that declares a document type or entities is not parsed. The evidence keeps the bytes the harness read, never a copy made through a path.
- The copy's state is walked without following anything: the root must be the recorded directory, every directory is entered through its parent's descriptor and must be the entry that was listed, and only regular files are opened (symlinks and special files are recorded as entries).
- The original of a mutated file is written back only when the copy is exactly the mutated copy, again component by component without following a symlink and only into the existing regular file; in every other state the copy is rebuilt from the original repository instead. Removals (`reset`, rebuilds) remove a symlink or special file itself and real directories with `shutil.rmtree`, which never follows a symlink inside the tree (the harness refuses to run on a platform where it could).
- Every containment violation is the infrastructure class `filesystem` (its detail starts with `containment:`); like every infrastructure failure it stops the campaign. The worker directory itself cannot be replaced from inside (it is a mount point there); if it ever is, the harness touches nothing below it and fails (exit 6).
- Out of scope: content a test writes into its own report (a forged report in the expected place is indistinguishable from a real one) and kernel or bubblewrap defects.

**Every started launcher is accounted for (R5.1 of the F3 review).** The reader threads of a launch start on its pipes before the process exists, so a reader that cannot start fails before anything is launched ("nothing was started"); the launch is registered the moment `Popen` returns. Any exception after that (or an interruption) first stops the sandbox and then either positively confirms its termination or quarantines its scratch directory, also when stopping or the confirmation itself raises; the exception then ends the campaign as an integrity failure (exit 6). Every operation on a scratch directory (reset, stray check, report reading, copy state, restoration, rebuild, the final verification) first asks the registry: a sandbox of that directory still registered or never confirmed terminated quarantines it.

**Quarantine (R5 of the F3 review).** When a sandbox's termination is not confirmed, its scratch directory is quarantined: from then on the harness never inspects, resets, restores, rebuilds or removes anything below it (every such operation refuses), the copy is reported as **not** restored (`copies_restored` is decided after all sandbox activity, the final baseline included, so a quarantine there overrides an earlier verification: R5.2), and the campaign fails (exit 6) with the reason, the launcher's pid, the sandbox init's pid and its PID namespace in `results.json` (`quarantined`, `operator_action_required`) and in `QUARANTINE.md` in the evidence directory. The operator must establish that no process of the sandbox remains before removing or reusing the directory: look for processes using it (`grep -l <dir> /proc/[0-9]*/mountinfo`, `ls -l /proc/[0-9]*/cwd | grep <dir>`, `ps -p <pid>` for the recorded pids), kill a remaining sandbox through its init, and only then remove the directory without following symbolic links (`rm -rf -- <dir>`). The original repository's fingerprint and all evidence are kept as for every campaign.

### Isolation (R1)

Every test process runs in a bubblewrap sandbox: new user, mount, PID, network, IPC, UTS and cgroup namespaces; user namespaces disabled inside; no capabilities; a new session; `--die-with-parent`. There is no degraded mode: if isolation cannot be established, nothing is run (exit 3). A Landlock-only mode is not offered: a Landlock domain cannot hold bubblewrap's mount setup, and Landlock does not cover UDP.

| Class | What the sandbox provides | Preflight canary (before any mutant, in every worker's sandbox) |
|---|---|---|
| Environment | A cleared environment with an exact allow-list: `PATH`, `HOME` and `XDG_*` inside a fresh, empty per-run `HOME`, `USER`/`LOGNAME` = `mutation`, `LANG`, `TERM`, `TMPDIR`, `PWD`, `PYTHONDONTWRITEBYTECODE=1`, `PYTHONHASHSEED=0`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CEILING_DIRECTORIES`. No `FC_*`, token, `GH_*`/`GITHUB_*`, `CLAUDE_*`, `ANTHROPIC_*` or other credential variable. | Synthetic canary variables with credential-like names are set in the launcher's own environment; the child must see exactly the allow-list, none of them and none of their values, and an empty `HOME`. |
| Filesystem | A read-only root that shows only `/usr` (and its merged `/bin`, `/lib`, … links), a synthetic `/etc` (one `passwd`/`group` entry for the harness's own ids, `localhost`, no resolver), the interpreter's prefix and `--expose-ro` paths read-only, a private `/proc` and `/dev`, and the worker's scratch directory as the only writable place (`/tmp` and `/dev/shm` are bound into it). The real `HOME` is never exposed as a whole. | Creating a file fails in `/`, `/usr`, `/etc`, `/dev`, `/proc/sys`, every read-only exposed path and the scratch root; it succeeds in the copy, `HOME`, `/tmp`, `/dev/shm`. A synthetic sentinel file created in every real `HOME` for the canary (and removed after it) is unreadable; a real `HOME` lists only the components of exposed paths; `/proc` shows no host process. |
| Production state | Invisible: the repository itself and its Git directories (a worktree's `--git-dir` and `--git-common-dir`, i.e. the main checkout's shared `.git`), every real `HOME`'s `.config`, `.local/state`, `.local/share` (with the Worker code worktree), `.cache`, `.ssh`, `.gnupg`, `.claude`, `.codex`, `.git`, `.gitconfig`, credential files, `/run/user/<uid>`, `/run/dbus`, `/var/lib`, `/etc/ssh`, and every `--protect` path. An exposed path may not contain or lie inside one. | Each protected path must not exist inside the sandbox. The harness never reads protected contents: it only compares paths. |
| Network | A network namespace with only the loopback interface: no route, so TCP, UDP and DNS cannot leave the sandbox. | Harness-side TCP and UDP endpoints, plain and DNS-shaped, on loopback and on every local IPv4 address; positive controls first show that the harness itself reaches every endpoint. Inside, only `lo` exists, there is no route and no resolver configuration, every TCP connect fails, and no endpoint receives a connection or a datagram. No external service is contacted. |

Also checked in the preflight: a socket bound at the deepest expected AF_UNIX path below the basetemp, and whether a nested sandbox can start (on Ubuntu 24.04 with `kernel.apparmor_restrict_unprivileged_userns=1` and the `bwrap-userns-restrict` profile it cannot; the harness reports this and never weakens its sandbox to allow it). The host's mechanisms (bubblewrap version, AppArmor sysctls, LSM list) are recorded; the harness never changes them (`scripts/setup/setup-bwrap-apparmor.sh` remains the operator's tool).

**Every launch is verified, not only the preflight.** A sandbox counts as established only when both hold:

1. bubblewrap's own status report (`--json-status-fd`) names the sandbox's namespaces, every one different from the harness's, and an exit status equal to the launcher's;
2. the process inside the sandbox wrote exactly one confirmation to a pipe of the harness, before the tests started: this launch's random nonce, the same namespaces as bubblewrap reported, a different user namespace, only the loopback interface, exactly the allow-listed environment, no protected path visible and no inherited file descriptor. It then closes the pipe and executes pytest.

A missing, duplicated or contradicting confirmation is the infrastructure class `isolation`. So is a launcher that exits with status 1 without establishing a sandbox: bubblewrap uses status 1 for its own setup failures, the same status pytest uses for failed tests. On a timeout, and when the campaign stops, the harness kills the sandbox's init through a pidfd verified against the reported PID namespace (which ends every process in that namespace), then the launcher, and confirms that no process of the namespace is left. The results record how many sandboxes were launched and how many were confirmed terminated; any difference fails the campaign (exit 6).

### Outcomes

Each mutant gets exactly one of five outcomes. This resolves the overlapping names of rule 5, Issue #109 and R6 without weakening any of them: every class that rule 5 calls inconclusive and that is an infrastructure signal (collection errors, timeouts) is the stricter INFRASTRUCTURE, and both INFRASTRUCTURE and INCONCLUSIVE are never KILLED or SURVIVED, never count toward a kill set, and block acceptance.

| Outcome | Meaning |
|---|---|
| **KILLED** | All of: a passing, complete baseline with the same selection; the mutation verifiably applied; a verified sandbox for every run; a normal exit with pytest status 1; a complete and consistent JUnit report with the baseline's exact test identities, no skip and no error; failed tests that fail again in a **second** run with the mutant still applied (only tests that fail in both runs count); a verified restoration; a run on the restored copy in which every test, the failing ones included, passes; no infrastructure class in any run; no unexpected file system change. A non-zero exit status alone is never enough. |
| **SURVIVED** | A verified sandbox, a verified mutation, a normal exit with status 0, and a complete, consistent report with the baseline's exact test identities, every test executed and passed. |
| **INVALID** | The mutant is demonstrably unusable and its tests never run: the target does not occur (not applicable), occurs more than once (ambiguous), the replacement equals the target (ineffective), the result does not parse, or the mutated module cannot be imported while the unmutated module can (checked by importing it in the sandbox before the tests). A general collection error is not INVALID. |
| **INFRASTRUCTURE** | One of the six classes below; the first applicable class in this order is reported, all of them are recorded. |
| **INCONCLUSIVE** | The evidence establishes neither KILLED nor SURVIVED: a required test was skipped, deselected or missing; errors instead of failures (attribution ambiguous); a failure that did not repeat with the mutant; a failure that persists after restoration; a mutant whose suite is listed as unsupported under full isolation; a harness exception. |

| Infrastructure class | Recognised by |
|---|---|
| `timeout` | the per-run `--timeout` expired (the sandbox is killed and reaped) |
| `isolation` | the preflight failed, or the launch verification above failed for this run |
| `abnormal-termination` | the test process ended by a signal (bubblewrap reports 128+N; SIGSEGV, SIGABRT, SIGBUS, SIGKILL including the OOM killer) or with a status pytest does not define (outside 0–5), even after a complete failing report |
| `af-unix` | `AF_UNIX path too long` in the output (the preflight refusal is earlier) |
| `filesystem` | the copy's state after the run differs from the expected state, or the run left an entry in the worker directory |
| `collection` | pytest status 2, 3, 4 or 5; a missing, malformed or self-inconsistent JUnit report; a report that contradicts the exit status |

There is no automatic retry: every run's evidence is kept and an infrastructure failure is reported as it happened (the second run of a kill candidate is part of establishing KILLED, not a retry). Any INFRASTRUCTURE or INCONCLUSIVE mutant makes the campaign exit non-zero (5) and keeps it from being acceptable evidence. Equivalent mutants are reported separately with their reason (rule 9); an equivalence claim on a mutant that was killed is reported as contradicted.

**Fail-closed termination (R3 of the F3 review).** The first failure that is not a mutant's own result stops the whole campaign: an INFRASTRUCTURE outcome of any class (isolation, a containment violation or other unexpected file system change including bytecode, abnormal termination, a timeout, AF_UNIX, collection), an integrity failure (a copy that cannot be restored, a sandbox whose termination cannot be confirmed) or a harness exception; in the preflight and the baselines, the first failed check. Then:

- the first failure is kept as `first_failure` (phase, worker, mutant, class, detail, evidence directory) with all its evidence;
- no further mutant is scheduled and no new sandbox may start: the registry of sandboxes is closed. Starting and registering a sandbox and this stop transition take the same lock (R6 of the F3 review), so once the stop has completed no sandbox starts, and a launch that was in progress is registered before the stop sees it and is killed with the others; a SIGINT or SIGTERM that arrives during a launch is handled once the sandbox is registered;
- every running sandbox is killed and reaped as on a timeout; a mutant whose run was killed this way is reported as **interrupted**, with no outcome: it is never KILLED, SURVIVED or INFRASTRUCTURE because of the stop;
- every copy is restored and verified (rebuilt when needed), and the original repository is fingerprinted, as after every campaign;
- mutants never started are reported as **not executed**, with no outcome; no final baseline runs.

INCONCLUSIVE mutants (skips, errors, failures that do not repeat or that persist after restoration, unsupported suites) do not stop the campaign; they keep it from being acceptable.

### Baselines, skips and exclusions (rules 3, 7; D6, D7)

- Before the first mutant, in every copy, every selection is collected (`--collect-only`) and run unmutated, and every file to be mutated is imported. A selection that collects nothing, or whose run has any failure, error or skip, or whose executed tests differ from its collection or between workers, aborts the campaign (exit 4). A skipped test is never a passing test.
- **A failed collection is never followed by its test run (R7 of the F3 review).** The collection's result is validated before the test sandbox starts: a status other than 0, any infrastructure signal (isolation not confirmed, a file system change, a timeout, an abnormal termination), a missing or invalid collection record, an empty collection, duplicate identities, or (after the first baseline) other identities than the first baseline's stop the campaign with the collection's evidence; no test run and no mutant follow.
- **Test identities, not counts (R4 of the F3 review).** The collection runs through a small collector inside the sandbox (`pytest.main` with a plugin; the same options and deselections as the test run) that records every collected node id together with the test identity its JUnit entry carries, computed by the installed pytest's own functions (`mangle_test_address`, `bin_xml_escape`). The collected identities must be unique and **equal** to the executed identities of the JUnit report: equal counts are not enough. The first baseline's identities are then the reference: every other worker's baseline, every mutant run, the repeated run of a kill candidate, the run on the restored copy and the final baseline (its collection and its run) must have exactly these identities; a mutant run with a missing, extra, other or skipped test is INCONCLUSIVE.
- An inventory may exclude a test only with a documented reason (`exclusions`); every excluded test must exist in the collection. Exclusions are recorded in the evidence.
- Selections whose tests use pytest **subtests** cannot be used: the JUnit report counts subtests in its declared totals without recording them as test cases, which the harness treats as an inconsistent report (infrastructure class `collection`); such a baseline fails closed (exit 4).
- A suite that cannot run under full isolation (for example because it starts bubblewrap itself, which needs a nested sandbox) is listed in `unsupported_suites` with its reason; mutants that need it are INCONCLUSIVE and never run, so a security-sensitive campaign that depends on it cannot be accepted. The harness also reports which selected suites mention bubblewrap.
- After the mutants, every copy must equal its pristine state and the baseline must pass again (exit 6 otherwise).

### Inventory schema

```json
{
  "schema": "mutation-inventory/1",
  "name": "redaction",
  "security_sensitive": true,
  "description": "optional free text",
  "exclusions": [{"test": "path/test_x.py::test_name", "reason": "why it cannot or need not run"}],
  "unsupported_suites": [{"suite": "path/test_y.py", "reason": "why it cannot run under full isolation"}],
  "mutants": [
    {"id": "RED-001", "file": "pkg/module.py", "target": "exact text, occurring once",
     "replacement": "the mutated text", "suites": ["path/test_x.py"], "rationale": "what it breaks",
     "equivalent": {"reason": "optional: why no test can observe it"},
     "retargets": {"from": {"file": "old/module.py", "target": "old exact text", "replacement": "old mutated text"},
                   "reason": "optional: the move", "approval": "needed when the edit itself changed"}}
  ],
  "coverage_reductions": [{"test": "path/test_z.py or a node id", "reason": "why it no longer runs", "approval": "who"}]
}
```

- `id` is unique (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`); a duplicate id refuses the inventory. Mutants that apply the same change with the same suites under different ids are reported as duplicates (and still run).
- `file` is a clean relative path of a Python source file; `suites` are pytest paths or node ids relative to the repository root, run from the copy's root. The mutant's selection is the sorted set of its suites.
- `status` is optional: `active` (default), `superseded` (with `superseded_by`, the id of an active mutant that mutates the same behaviour elsewhere, plus `reason` and `approval`) or `retired` (the behaviour was removed by an approved decision: `reason` and `approval`). Superseded and retired mutants keep their id and are reported, never run (rule 12).
- `exclusions` may carry an `approval`; a comparison requires one for every exclusion that the previous campaign did not have. `coverage_reductions` (optional; `reason` and `approval` required) declares suites, test files, directories or node ids that the previous campaign ran for a mutant and this one does not.
- Unknown keys are refused; a subject named twice in `exclusions`, `unsupported_suites` or `coverage_reductions` is refused. The results embed the inventory's text (and its hash), so a comparison can verify every mutant's definition.

### Comparison (R6, MC3)

`compare` reads two `results.json` files (before and after a relocation) and writes the comparison. Strict equivalence (R1 of the F3 review):

- **Both results are verified first:** acceptable evidence (complete, not partial, no INFRASTRUCTURE or INCONCLUSIVE, no interrupted or not-executed mutant, original repository unchanged); every mutant id exactly once and well formed; exactly the mutants of the inventory the results name, each with the inventory's definition (the inventory is embedded in the results, or, for results of the first harness version, read from the `inventory.json` next to them, and verified by its hash); outcomes, kill set and counts that agree; every KILLED mutant with its failing tests; one set of unique test identities per selection on which all workers agree. Any inconsistency is a problem and fails the comparison.
- **The inventories must be equivalent:** the same ids, none missing and none added. An unchanged id cannot silently stand for another mutation: when a mutant's `file`, `target` or `replacement` changed, `retargets.from` must name exactly its previous file, target **and replacement**, with a reason. The change is classified: *moved* (another file or indentation only), *retargeted* (another target with the same edit, compared as the differing segments of target and replacement), or *changed* (another edit: changed mutation semantics, for example an easier replacement), which also needs `retargets.approval`. Valid retargeting (policy rule 12) stays possible with a reason alone.
- **Retirement and supersession stay explicit:** every change of status, `superseded_by`, `reason` or `approval` is listed with its before and after values.
- **Test coverage cannot silently decrease:** for every mutant, the executed test identities of its selection after must include those before. Added suites and tests are permitted and reported. A removed suite, a test no longer executed and a new exclusion each need an approval: a `coverage_reductions` entry (a node id, a test file or a directory) or the new exclusion's own `approval`.
- **Kill set after ⊇ kill set before:** every mutant killed before must be KILLED after, or be superseded by a mutant that is KILLED after, or be retired with its approval. A previously killed mutant that is INVALID, INCONCLUSIVE, INFRASTRUCTURE, SURVIVED or missing after is a lost kill.

The comparison lists the problems, missing, added, retargeted (with their kind, reason and approval) and unexplained or unapproved changes, status changes, added and removed suites, added and lost tests, added and removed exclusions, the unapproved reductions, the lost kills, and the kills accounted for by supersession or retirement. Its exit status is 0 only when both results are consistent, the inventories are equivalent, coverage is preserved and the kill set is preserved.

`compare` does not look at which tests killed a mutant. When that must not change either, use the strict comparison.

### Strict comparison

For a change that must leave every mutant's result as it was (Issue #129):

```text
python3 scripts/mutation_strict_compare.py --before RESULTS --after RESULTS --out FILE
```

**What the harness records.** A kill candidate's tests run twice with the mutation. The summary of a killed mutant states four numbers, on the console and in `report.md`: `14 tests failed in both runs with the mutant (first run 15, second run 14, in one run only 1)`. `results.json` holds the identities: `failing_tests` (*stable*: failed in both runs) and `unstable_failures` (failed in one run only), and the failed count of each run in `runs`. Only stable failures make a kill.

**Policy.** The strict comparison passes (exit 0) only when all of this holds:

| Requirement | Finding in the report |
| --- | --- |
| `compare` (above) passes; the strict comparison contains it and does not change it | `comparison` |
| No change that `compare` accepts and only reports: status, suites, executed tests, exclusions | `other_changes` |
| Every mutant has the same target, replacement, suites and rationale (the file may change, declared by `retargets.from`) | `definition_changes` |
| Every mutant has the same outcome and the same stable failing tests, compared by identity, not by count | `differences` |
| No INVALID mutant | `invalid` |
| No unstable failure in either campaign. Each one is listed with its mutant and its side (`before` or `after`), also when both campaigns have the same one | `unstable` |
| Every killed mutant's record shows its unstable failures: the list is there, and it agrees with the failed counts of both runs. Every recorded failure is a test of the mutant's baseline. Missing, malformed or contradictory evidence is never read as "none" | `incomplete_evidence` |

An unstable failure does not make the stable sets differ, and it does not change the kill. It means that "the same tests fail" is not established for that mutant. Whether that is acceptable is the reviewer's decision, recorded as an explicit exception; the tool has no option for it.

**Limits.**

- Two runs show only the instability that happened in them. A test that fails most of the time can fail in both runs, and it then counts as stable. Passing is no proof of determinism.
- A surviving mutant's tests run once, so nothing is known about their stability.
- The policy applies to comparisons made with this tool. Earlier campaigns and their comparisons stay as they were recorded. PH-NEG-1 of F6 (Issue #112) did not pass the strict identity comparison; it was accepted by an exception recorded on PR #127, and that stays so. Under this policy it has the unstable failures as a further finding.

### Evidence (rule 8, MC6)

The evidence directory holds `results.json` (deterministic: sorted keys; configuration, toolchain, host mechanisms, selections and commands, the inventory's hash and text, preflight verdicts, baselines with their test identities, every mutant's runs, outcome, execution and restoration, counts per outcome and per infrastructure class, kill set, survivors, the first failure, the interrupted and not-executed mutants, the launched and confirmed-terminated sandboxes, the copies' restoration), `timing.json`, `report.md`, the inventory, the copy manifest, both fingerprints of the original repository, the preflight details per worker, and per mutant `mutation.diff` plus one directory per run (`1-import`, `2-tests`, `3-repeat-tests`, `4-restored-tests`; `1-collect` and `2-tests` per baseline selection) with the command, the environment, the sandbox command line, stdout, stderr, bubblewrap's status, the confirmation, whether the run was aborted and its termination confirmed, the containment check, the JUnit report or collection record as read, and the file system changes. Keep it with the PR, not in the repository.

### Review requirements R1, R2 and R6

Approved in Issue #106 (09-phase-e-closure.md §3) as binding Phase F requirements; quoted verbatim:

| ID | Requirement (summary) | Enforced in |
|---|---|---|
| R1 | Mutation harness isolation:<br>- distinguish and validate **environment** isolation, **filesystem** isolation, **production state protection** and **network** isolation;<br>- a temporary `HOME`/`XDG_*` alone is not filesystem isolation;<br>- account for Ubuntu 24.04's `kernel.apparmor_restrict_unprivileged_userns=1`, the `bwrap-userns-restrict` profile and the nested-sandbox limitation;<br>- security-sensitive mutation testing **fails closed** when isolation cannot be established;<br>- never a silent fallback to an unsafe mode. | F3 (#109): implementation scope, tests, acceptance; 08 MC5 |
| R2 | Subprocess filesystem effects:<br>- regression coverage for subprocess-generated bytecode and other unexpected writes;<br>- disposable isolated copies;<br>- original repository and production state unchanged. | F3 (#109); MC5 |
| R6 | Mutation coverage:<br>- **kill set after ⊇ kill set before**;<br>- equivalent inventories before and after;<br>- timeouts, collection errors and infrastructure failures are never KILLED;<br>- passing targeted tests as baselines;<br>- no weakened tests. | VM in every issue; F3 (#109); 08 MC3–MC5 |

### Mutation coverage requirements MC1–MC6

Approved in Issue #106 (08-architectural-decisions.md, D6) for security-sensitive relocation; quoted verbatim. Where they say INCONCLUSIVE, infrastructure failure or "Four verified isolation classes", the classes and outcome names above apply.

| ID | Requirement |
|---|---|
| MC1 | **Before the move:** run a mutant inventory on the pre-move commit. Cover every moved security-sensitive function and regular expression with at least: one mutant per function from each applicable class (negated condition, replaced return value, removed or changed exception, off-by-one boundary) and two per regular expression (quantifier or character class, anchor or alternative). |
| MC2 | **After the move:** the same inventory, re-targeted to the new location (policy rule 12). Nothing is dropped silently. |
| MC3 | **No regression (R6):** the inventories before and after are equivalent (same mutant IDs, re-targeted; none added or dropped silently), and kill set after ⊇ kill set before. A mutant killed before the move must be killed after it. Timeouts, collection errors and infrastructure failures are **never** counted as KILLED. |
| MC4 | **Every survivor dispositioned:** an equivalent mutant (reason documented), a coverage gap (focused test added in the same PR, or recorded with operator approval) or a defect (stop and report). Tests are never weakened to obtain a passing mutation result (R6). |
| MC5 | **Harness validity:** all 12 policy rules. Unmutated baselines are **passing targeted tests**, green before and after (R6). Four verified isolation classes, failing closed (R1): environment (allow-listed, isolated `HOME`/`XDG_*`, no `FC_*` opt-in, no credential variables), filesystem (writes confined by a kernel mechanism to a disposable copy and scratch; a temporary `HOME` alone is not enough), production-state protection and network. Disposable whole-tree copies outside the repository and every state directory; subprocess bytecode and other unexpected writes detected (R2). |
| MC6 | **Evidence:** inventory, per-mutant diff, command, outcome and the before/after kill-set comparison are kept with the PR's evidence, not in the repository. |
