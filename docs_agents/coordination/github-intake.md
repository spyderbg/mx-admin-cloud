# GitHub Issue Intake — Approved Issues as Worker Tasks (W4.3.1)

> Owner role: **coordination**. **W4.3.1–W4.3.4 VERIFIED WITH REAL GITHUB (2026-10-24, bounded supervised tests)** after the original offline implementation. Issue #25/PR #27 exercised manual PR adoption and verified closure; Issue #29/PR #30 exercised a real Claude Code Worker, automatic integration, branch push, Draft PR creation and post-merge closure. Implementation: PRs #26 and #28, merged into `dev`. `github.publish.enabled` defaults **false**, but was enabled in the operator's external test configuration. Shared GitHub identity/approval impersonation remains an accepted temporary risk (§9).
> Code: `feature_coordinator/intake.py` (records, approval grammar, digest, identity), `intake_poll.py` (the poll), `intake_commands.py`, `publish.py` and `publish_commands.py` (W4.3.3) · Tests: `feature_coordinator/tests/test_fc_intake.py`, `test_fc_publish.py` (W4.3.3) · Builds on: [github-integration.md](github-integration.md) (adapter, command authorization), [github-projects.md](github-projects.md) (Project #2), [worker-autonomy.md](worker-autonomy.md) (the Worker service).

A task can start as a GitHub Issue. Nobody writes a YAML file: an operator approves the Issue with a comment, and the approved text becomes one task for the existing coordinator and Worker. Before approval nothing happens. After approval the text is fixed.

W4.5 (§12, offline-tested, off by default) adds a label-driven path: `worker:plan` asks the Desktop Worker for a validated multi-task execution plan, published on the Issue, and `worker:approve` approves that exact Issue text and plan version without copying a digest.

## 1. Create the Issue

Open an Issue by hand or with any tool. The **title** names the task. The **body** is the complete task specification: it is given to the agent as written. Before approval:

- the Issue can be edited freely;
- it is not added to Project #2;
- nothing is written to it;
- nothing runs.

The Issue does not choose the role, the writable paths or the gates. The operator chooses the role when approving; the configuration supplies the paths and gates.

Never eligible: pull requests, closed Issues, Issues of the bug workflow (`mx-auto`, `source::*`, `severity::*`), and coordinator-owned Issues (they carry an ownership marker and use `/feature` commands).

## 2. Approve it

1. Review the Issue, then print its digest and the exact approval line. This step is read-only:

   ```bash
   python -m feature_coordinator github intake show 25
   ```

   It shows whether the Issue is eligible, the SHA-256 of its current title and body, and one `/worker approve` line per role with that role's gates.
2. Comment the line for the chosen role, as the first line of the comment:

   ```text
   /worker approve cli 3f1c…(64 hex characters)
   ```

The approval is accepted only if all of these hold:

- **The author is authorized.** The author is in `github.command_authors` and has at least `github.command_min_permission` (`write`) on the repository. These are the same rules as for `/feature` commands ([github-integration §7.2](github-integration.md#72-github--local-validated-commands-only)), and the permission is re-read on every poll. Other authors are recorded as ignored. This identifies a GitHub account, not a person: with the shared account, see the accepted risk in §9.
- **The digest matches.** It must match the Issue's title and body when the poll reads them. If anyone edited the Issue after the review, the approval is rejected, and the operator reviews again and approves the new digest.
- **The role is usable.** It is a configured, enabled role with intake gates.
- **The names are free.** No feature `issue-<N>` and no branch `feature/issue-<N>` exists yet.

The coordinator never replies to a rejected or ignored approval: before approval nothing is written to the Issue. `python -m feature_coordinator github intake poll` and the events (`intake-approval-rejected`, `intake-approval-ignored`) give the reason.

## 3. After approval

Each step is recorded locally before the next one, so an interrupted poll resumes without repeating anything (§6):

1. **Record.** The approved title and body, the digest, the role and gates, and the approver and comment go into `intake/issue-<N>.json` in the state directory, before anything else.
2. **Plan.** The existing `plan` creates feature `issue-<N>` with **one** task `issue-<N>.<role>`, using the existing records, state machine and gates. The task's instructions are the approved Issue text. **No new Issue is created.** The approved Issue is the task's Issue, and the feature has no parent Issue.
3. **Acknowledge.** One comment (with an operation marker) is posted on the Issue. It says who approved it, the digest, the task, the gates and the branch.
4. **Activate.** If no other feature is active on the checkout, the oldest planned intake feature is activated: its branch is created from the `dev` that is on GitHub at that moment (§10.9) and the task becomes **Ready**. Otherwise it waits in **Backlog**, because the checkout runs one feature at a time.
5. **Run.** The Worker service runs the Ready task as any other: claim, agent, checkpoint, gates, verification.
6. **Publish (W4.3.3, only with `github.publish.enabled`; §10).** Once every task is verified: integration, push of the feature branch, ONE Draft PR to `dev`. A person reviews and merges it; the verified merge completes the feature, closes this Issue and moves its card to Done. Nothing merges automatically unless the operator enabled the automatic merge and signed an authorization for this Issue (§16, off by default). With publication off, integration and the PR stay manual, as before.

## 4. Project #2

The plan step authorizes the feature for the board, and the board sync adds **exactly the approved Issue** as the task's item on Project #2 (`mx-admin-cloud automation`; owner, number and node ID verified, Project #1 never written).

- **Status** follows the existing mapping: Backlog → Ready → In Progress → Review → Done, or Blocked ([github-projects §3](github-projects.md#3-status-mapping-from-the-existing-state-machines)), with one W4.3.3 rule: a verified intake task stays **Review** until its feature is done with merge evidence, its PR merged by a person. Verification alone never shows Done. `Agent` is the role and `Feature ID` is `issue-<N>`.
- **Identity:** before a write, the Issue's number, database ID and node ID are checked against the approval record (in place of an ownership marker).
- **Write scope:** with `github.write_scope: test-features-only` (unchanged; `all-features` is not enabled), live writes stay limited to test features **plus the exact approved Issue**:
  - the only writes are comments on that Issue and that Issue's own card;
  - only the intake task may map to it: a record of the feature mapped to it, or to any other Issue, is refused (`protected`);
  - a task added to the feature later (for example a contract request) gets no Issue and no card;
  - every other Issue and card is never written (`test_the_live_write_scope_is_exactly_the_approved_issue_and_its_card`, `test_only_the_task_may_show_the_approved_issue`).
- **Cards are not input.** A card moved by a person is restored on the next sync. Putting an unapproved Issue on the board, or moving any card to Ready or In Progress, never plans, approves or starts anything.

## 5. How the Worker discovers the task

With `github.intake.enabled: true`, the W4 service (`python -m feature_coordinator --tracker github worker start`) polls at most every `poll_interval_seconds` (60 s), at the start of a cycle and never while an agent runs or while paused. You can also poll by hand: `python -m feature_coordinator github intake poll --apply`.

A poll is bounded:

- one paginated listing of open Issues;
- comments are read only for Issues whose `updated_at` changed since the last poll (`flags/intake-poll.json`), at most `max_issues_per_poll` (30) per poll, the rest in the next poll;
- one read of each approved, unfinished Issue.

Polls are serialized by `locks/github-intake.lock`. A GitHub failure defers the poll: the service records it and continues.

## 6. The approval holds only while the Issue is open and unchanged

**The task only ever runs the approved text.** It is copied into the local task record at approval and never re-read from GitHub.

**The approval is withdrawn** when:
- the title or body differs from the approved digest;
- the Issue is **closed**;
- it was deleted or transferred, became a pull request, or was labeled for the bug workflow.

The Issue is checked at every boundary where work could start or be accepted. GitHub is never contacted while a run holds its claim; the existing rule that no tracker request runs under a coordinator, project or role lock is unchanged.

| Boundary | Check | If withdrawn | If GitHub cannot be read |
| --- | --- | --- | --- |
| Approval (§2) | the digest in the comment | rejected | poll deferred |
| Every poll | fresh read | task held | poll deferred |
| Before a launch (service) | fresh read | held, no launch | transient wait, no launch |
| Start of every run (`launch`, `work`, service) | fresh read, before the claim | held, not started | not started (transient) |
| While the agent runs (service, every poll interval) | fresh read | recorded; the run is stopped by the existing cancellation (as `python -m feature_coordinator stop`) | logged; the next boundaries check |
| Before the result is accepted (claim held) | local: is a withdrawal known? | `needs-human`, not verified | — |
| Right after the claim is released | fresh read | a verification just made is withdrawn (re-opened, then held) before the board or the service sees it | re-opened for a later attempt (transient) |
| `integrate` (the single PR candidate) | fresh read, before the barrier | refused | refused |

**What fail closed means here:**
- the task is held (`needs-human`), and the board shows **Blocked** with the reason;
- one notice is posted on the Issue (none on an Issue that is no longer ours, such as a bug-workflow one);
- an `intake-spec-changed` event is recorded.

A running agent is stopped gracefully. Completed checkpoints and commits stay on the feature branch, uncommitted work stays in the role's paths, and nothing of it is accepted.

**Closing the approved Issue** stops its task in the same way. The coordinator never reopens, edits or closes the Issue.

**To continue,** an operator decides explicitly:
1. restore the approved title and body (GitHub keeps the edit history), and reopen the Issue if it was closed;
2. release the hold: `python -m feature_coordinator release issue-<N>.<role> --apply`.

A release while the Issue is still changed or closed is held again at the next boundary. To change the task, open a new Issue.
- **No duplicates.** There is one intake record per Issue number, created inside a state transaction. A second `/worker approve`, a repeated poll or a restarted coordinator changes nothing (`intake-duplicate-ignored`). Recovery after a crash at each step is tested (`test_a_restart_never_duplicates_the_task`).

## 7. Commands

| Command | Effect |
| --- | --- |
| `github intake show N [--json]` | Read-only: eligibility, digest, approval lines per role, intake status |
| `github intake poll [--apply] [--json]` | Discover approvals, plan and activate, verify approved texts. Without `--apply` it reads and reports only. `--apply` needs `github.intake.enabled` |
| `github intake status [--json]` | Read-only, local: every intake record with its feature and task state |

All of them are `python -m feature_coordinator github intake …`; `--tracker local` uses the local JSON tracker for rehearsals.

## 8. Configuration (`github.intake` in [project-config.example.yaml](project-config.example.yaml))

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | The service polls and `poll --apply` writes only when `true` |
| `poll_interval_seconds` | `60` | How often the service polls at most (at least 10) |
| `max_issues_per_poll` | `30` | Changed Issues whose comments are read per poll (1–100) |
| `max_spec_characters` | `20000` | Longer bodies are rejected as task specifications |
| `role_gates` | backend: `backend-tests`, `backend-lint`, `docs-check` · cli: `cli-lint`, `docs-check` · frontend: `frontend-type-check`, `frontend-build`, `docs-check` · coordination: `docs-check` | The gates an approved task must pass; a role without gates cannot be approved |

## 9. Limitations

- **Real approvals tested, bounded:** the original W4.3.1 tests used mock Issues, but real approvals for Issues #25 and #29 were later accepted by intake and executed. This is supervised happy-path evidence, not evidence that shared credentials prevent approval impersonation or that live failures recover safely.
- **One task per `/worker approve`.** Multi-role work from one Issue needs a label-approved execution plan (W4.5, §12) or a planned feature (`python -m feature_coordinator plan`).
- **No `/feature hold|release` on approved Issues:** use the local commands. The coordinator closes the Issue only through W4.3.3 publication (§10), after the verified merge of its PR; with publication off, a person closes it.
- **Detection delay while an agent runs:** the service re-reads the Issue every `poll_interval_seconds`, and a run without the service (`python -m feature_coordinator launch`) is not re-read until it ends. An edit in that window can therefore be verified and then immediately withdrawn by the read after the claim is released. The verification never reaches the board or integration, but it does appear in the task's history (`verified → ready → needs-human`).
- **The approved body is prompt text.** The role's path policy and the post-run checks still bound what an agent may change, but `native-cli` is not a filesystem sandbox ([worker-functional.md](worker-functional.md)).

### Accepted risk: shared GitHub identity and approval impersonation

> **Operator decision (2026-10-24):** Shared GitHub identity and approval impersonation are known risks accepted temporarily for development, real-task validation and 24/7 stability testing. Credential separation will be considered after the autonomous Worker has completed several real tasks and demonstrated reliable 24/7 operation.

**The intake is NOT protected against approval impersonation.** The operator and the Worker use the same `gh` login (`spyderbg`). Under the default `native-cli` backend, an agent runs as the operator's OS user, with `HOME`, `XDG_CONFIG_HOME` and `XDG_RUNTIME_DIR`, so it can reach that login and the keyring session. A Claude Code role with Bash rules (backend, cli, coordination) may run `python -m pytest`, which executes any test file the agent writes.

Such an agent can post `/worker approve <role> <digest>`, or `/feature release …`, as `spyderbg`, computing the digest itself. The coordinator cannot tell this from the operator, and the approval could create a new task for any role. The agent could also write the coordinator's state directory directly.

| Implemented safeguards (they do hold) | Accepted risks (not prevented) |
| --- | --- |
| Approval only by a comment from a `command_authors` account with at least `write` permission, re-read every poll | The check identifies a GitHub **account**, not a person; with one shared account, an agent's comment passes it |
| The approval is bound to the SHA-256 of the reviewed title and body | An agent can compute the digest of any Issue, including one it wrote |
| Nothing is written to an unapproved Issue; one intake record per Issue; no extra Issues | An agent can create an Issue and approve it as the operator |
| The approved text is fixed; a changed or closed Issue holds the task at every boundary (§6) | An agent can also change or close Issues, or write the coordinator's local state directly |
| Writes limited to the approved Issue and its card; Project #1 never written | Every approval is recorded only locally (`intake-approved` events, `intake status`) and acknowledged from the same account, so GitHub notifies nobody |
| Under the `bwrap` backend, agents see no `gh` login (private HOME, cleared environment) | `native-cli` (the default) is not a sandbox; Codex's own no-network sandbox is unverified with a real agent |

**Not done now, by decision:** no separate accounts, bots, GitHub Apps, tokens, credential brokers, W1 credential isolation or other new security infrastructure. Options to consider afterwards:
- a separate Worker identity;
- approvals only from a human account whose credentials are not on the Worker host;
- an "approver is not the coordinator" check;
- W1 isolation (D-20/D-21, draft PR #20).

Until then, an operator can audit approvals with `python -m feature_coordinator github intake status` and the `intake-approved` events.

## 10. Automatic publication and completion (W4.3.3)

> Status (2026-10-24): **implemented; VERIFIED OFFLINE AND WITH REAL GITHUB**. Original disposable repositories, mock GitHub and bare-origin tests remain as regression evidence; a supervised live test exercised PR adoption (#27) and another exercised automatic push/Draft PR creation (#30), both followed by human merge/verified Issue closure. Off **by default** (`github.publish.enabled: false`), enabled only in the operator's local test configuration. Code: `publish.py`, `publish_commands.py`, `gitops.py`, `github_api.py`; publisher tests: 86 passed after PR #28 review fixes (reported test execution, not rerun here).

With `github.publish.enabled: true`, a feature made from an approved Issue goes the rest of the way by itself, up to the one step that stays human: the merge.

```text
approved Issue → task verified → integration barrier → push of feature/issue-<N> → ONE Draft PR → dev
   → a PERSON reviews, marks it ready and merges it (a merge commit)
   → merge verified → feature done → completion comment → Issue closed → Project #2 card Done
```

### 10.1 Lifecycle

The Worker service runs one publication pass at most every `poll_interval_seconds`, before its intake poll, between launches, never while paused. `python -m feature_coordinator github publish poll --apply` runs the same pass by hand. A pass handles **only features with an intake record**: nothing else is integrated, pushed or opened automatically. Each step first reads what is already true, so every step can be repeated:

| Feature state | The pass does | It refuses or waits when |
| --- | --- | --- |
| active | runs the existing **integration barrier** (`integrate`) once every task is verified | a task is not verified; a claim exists or a launch is still recorded in flight (waits); **a task the Worker holds for an operator** (an attention record, see below: stops); a withdrawn approval is known; the last integration failed and no task was verified since (an operator runs `python -m feature_coordinator integrate issue-<N> --apply` after fixing it). A failure publishes nothing |
| review, no PR yet | re-reads the approved Issue, **pushes** the feature's own branch, records `pending_create`, opens **one Draft PR** to the feature's base branch, records its number, posts one PR link comment on the Issue | a claim, or a task the Worker holds for an operator (stops); the approval no longer holds; the remote or the branch is not what it must be (§10.2); a PR already exists on the branch but does not match (§10.3) |
| review, PR recorded | reads the PR again by number | a draft or open PR: **waits** for a person; closed without merge: reports it and waits (never completes, never creates another PR; reopening resumes); a changed or mismatched PR: stops |
| review, PR merged | verifies the merge (§10.4), then `complete()` records the evidence and moves the feature to **done** in one transaction | the evidence does not hold: stops |
| done | posts one completion comment on the Issue, **closes the Issue** (state reason `completed`), checks that Project #2 shows **Done**, marks the intake record `done` | the Issue is no longer the approved one (it is not closed; reported); GitHub or the board fails (retried) |

**A task the Worker holds for an operator stops publication (W4.8.1 final review, every feature, `github.repair` on or off).** This means the task's scheduling record has an attention record, for example a launch settled CRITICAL because an agent process survived it (`blocking_run_tags`), foreign commits, or an unexplained change.

- Nothing is integrated, pushed or opened while the record exists, even for a verified task. An unreadable scheduling record defers the pass.
- The record is never cleared because a process ended. An operator inspects it (`worker attention`), then runs `worker reset-retries TASK --apply`.
- Following an existing PR, and completing a merge that verifies (§10.4), continue meanwhile.
- A launch record still in flight holds integration (the Worker settles an active feature's launches). In review, launches are repair launches: publication waits for an open attempt, and the Worker settles them. A launch record nothing could settle there, for example on a feature an operator integrated by hand after a Worker error, does not block the push for ever.

What the Worker never does: merge, mark a PR ready, approve a review, push `dev`, `main` or any protected branch, force a push, open a second PR for a feature, or touch Project #1. The GitHub adapter has no merge request at all.

### 10.2 The push

`GitCoordinator.push_branch` pushes **exactly the validated commit** to `refs/heads/feature/issue-<N>`:

- the branch must match `feature/…` and is never a protected branch;
- the checkout must be clean (no tracked or untracked change, no unfinished Git operation), on that branch, at that commit; the local branch must still be at the PR candidate's head;
- `origin` must be the feature's repository: the root commits and the `origin` URL recorded at activation, a plain `github.com/<github.repository>` URL, configured once, and its **only** effective push URL. `git push origin` publishes to every push URL (each `pushurl`, else each `url`, after `insteadOf`/`pushInsteadOf` rewriting), so several push URLs, or one that differs from the configured URL, stop publication and nothing is pushed anywhere. `push_branch` checks this again under its locks, before it reads the remote and right before the push, against the destination the publisher approved;
- project.lock EXCLUSIVE + git.lock are held (no writer can start meanwhile); hooks are disabled (`core.hooksPath=/dev/null`, `--no-verify`); every network call is bounded by `git_timeout_seconds`, and on timeout the whole process group is killed;
- the remote branch is read first: already at the commit → nothing is pushed (a repeat); absent, or an ancestor → a normal push; anything else → **refused, never forced**. A remote rejection (`!` in the porcelain output) is refused too. After the push the remote branch is read again.

### 10.3 Exactly one PR per feature

Before anything is created, the pass looks for the PR: the recorded number, else **every** PR of the branch, open AND closed. A PR is adopted only when it is exactly the candidate:

- its head is `feature/issue-<N>` of `github.repository`;
- its base is the feature's base branch (`dev`) in the same repository;
- its head commit is the verified head;
- it was opened by the coordinator account or a `command_authors` login.

A branch name alone is never enough. Anything else stops publication, and no PR is created: a PR whose head commit, base, repository or author differ; several matching PRs; a closed foreign PR on the branch. The PR the pass has just created is checked the same way **before** it is recorded: a mismatch (for example, the branch moved on GitHub after the push) is never recorded and gets no link comment on the Issue. Publication stops, and later passes find that PR and refuse it instead of creating a second.

PR creation is narrowly scoped. `GitHubClient.create_pull_request` refuses before any request unless `github.publish.enabled` is true AND the publisher authorized exactly this head and base for one creation. It creates Draft PRs only; the operator-approved Phase 2 `open_pull_request` is still refused against real GitHub. The PR body names the Issue and its link, the feature, the task, the approval (approver, time, comment, spec digest), the changed files, the task gates and the integration gates. It has no closing keyword: the coordinator closes the Issue itself, only after the verified merge.

### 10.4 The human merge, verified

A merge completes the feature only if all of these hold:

- **The exact PR.** It is read again by number, and its identity still matches §10.3.
- **The verified head.** The PR's head is the verified head commit.
- **GitHub's evidence.** GitHub reports `merged` with a merge commit and a time.
- **Independent Git evidence.** The base branch is fetched from `origin` (FETCH_HEAD and the remote-tracking ref only; no local branch or working-tree file changes). The fetched branch must contain the merge commit, and the merge commit must contain the verified head.

A merge commit passes. A **squash or rebase merge** does not contain the verified head, so it stops for an operator, as does a merge commit that is not on `dev` or a PR whose head changed before the merge. The evidence is stored on the candidate (PR number and URL, merge commit, merged by and at, head, base, the fetched base tip), together with `merged_sha`, in the same transaction that moves the feature to done.

A closed approved Issue no longer looks like a withdrawn approval once its feature is done: the W4.3.1 check never looks at a done feature. The coordinator's own close therefore triggers nothing (`test_completion_never_triggers_the_approval_withdrawal`). The service runs publication before the intake poll, so a person who closes the Issue right after merging does not trigger the withdrawal either (`test_an_issue_closed_by_a_person_after_the_merge_still_completes`). Before the PR exists, the W4.3.1 rules apply unchanged: a changed or closed Issue stops publication, and nothing is pushed.

### 10.5 Recovery after interruptions

| Interrupted | On the next pass |
| --- | --- |
| before or during the push | the remote branch is read first: pushed again only if it is not there yet |
| after the push, before it was recorded | the remote already has the commit: nothing is pushed twice (`pushed: false`) |
| before the create request (`pending_create` recorded) | the PRs are listed first; none → created once |
| after GitHub created the PR, before it was recorded; a lost response | the PRs are listed first: the coordinator's own PR is adopted (`origin: created`), never duplicated. GitHub also refuses a second open PR per branch |
| a failed create request (5xx, permission) | deferred; the next pass lists, then creates once |
| while waiting for the merge (network, GitHub 5xx) | deferred, retried by the next pass; nothing is stopped |
| after the merge was verified, before done | verified again, then completed |
| between done and the Issue closure (comment, close, board) | a fixed outbox ID (`done-issue-<N>`) posts the comment once; the Issue is closed once (already closed: left as is); the board converges |

Each crash point is tested with a restart on new coordinator objects over the same files, and further passes write nothing (`test_every_interruption_is_recovered_without_duplicates`, `test_repeated_completion_and_restarts_write_nothing`).

**Stops:** doubtful evidence sets `attention` on the PR candidate. The stop is sticky: nothing about this feature runs automatically until an operator resolves the cause and runs `python -m feature_coordinator github publish reset issue-<N> --apply`. Causes: a wrong or rewritten remote; a moved branch; a mismatched or ambiguous PR; a rejected push; a withdrawn approval before publication; merge evidence that does not hold. Transient problems are reported and retried, not sticky: network, GitHub 5xx, a busy lock, an unclean checkout, a PR closed without merge. A PR whose head **a person moved** (commits pushed to its branch) is not resumed by a reset, which would only stop again: its new head was never validated. Use `github publish revalidate` (§10.12).

### 10.6 Adopting a PR opened by hand (Issue #25 / PR #27)

A PR a person opened before W4.3.3 existed is adopted like any other once it matches §10.3. For Issue #25: feature `issue-25` is in review with its candidate at `8094a9c`; PR #27 (`feature/issue-25` → `dev`, by `spyderbg`, head `8094a9c`) was merged as `f631c57`; the Issue is still open. One pass:

1. finds PR #27 among the branch's PRs and verifies it against the candidate;
2. records it (`origin: adopted`);
3. reads it again and verifies the merge (it pushes nothing and creates nothing);
4. completes `issue-25`, posts the completion comment, closes Issue #25 and moves its card to Done.

No new Issue and no new PR are created. This is tested with a disposable repository whose numbers are #25 and #27 (`test_a_manually_opened_and_merged_pr_completes_issue_25`), and against the real PR #27 response shape (`test_the_real_pr_27_matches_the_issue_25_candidate`). **Historical note updated:** this was subsequently applied to real Issue #25 in the supervised W4.3.3 test; see §10.10. Publication was enabled only in the operator's external configuration.

### 10.7 Configuration (`github.publish`)

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | The service runs publication passes, and `publish poll --apply` writes, only when `true` |
| `poll_interval_seconds` | `60` | How often the service checks at most (at least 10) |
| `git_timeout_seconds` | `120` | Bound for one `git push`, `ls-remote` or `fetch` (10–1800) |

Fixed, not configurable: Draft PRs only, the feature's base branch as the target, `origin` as the remote, no merge, no forced push. Unchanged: `github.write_scope: test-features-only` (an approved Issue's feature is inside it, as in W4.3.1), the authorization rules, Project #2 and the Project #1 protection. Enable it only in a local configuration outside the repository.

### 10.8 Commands

| Command | Effect |
| --- | --- |
| `github publish status [--json]` | Read-only, local: every approved Issue's feature with its candidate head, PR (number, origin, draft), push, merge evidence and stop |
| `github publish poll [FEATURE…] [--apply] [--json]` | One pass. Without `--apply` it reads GitHub (and nothing else) and lists what it would do. `--apply` needs `github.publish.enabled`. Exit 1 when something was deferred or needs an operator |
| `github publish reset FEATURE [--apply]` | Clears a stop after the operator resolved it; the next pass checks everything again |
| `github publish revalidate FEATURE [--head SHA --apply] [--actor NAME] [--json]` | A person pushed to the feature's Draft PR: validates the new head of the same PR and only then moves the recorded candidate to it, invalidating the AI review of the old head (§10.12). Without `--apply` it reads GitHub, `origin` and the checkout only. `--apply` needs `--head` with the full 40-character SHA of the head the dry run showed (an abbreviated SHA is refused; a PR at any other head is `stale`) and `github.publish.enabled`. Exit 1 when it was refused, failed, stale or deferred |

### 10.9 Limitations

- **Supervised live verification only.** Real adoption (PR #27), automatic integration/push/Draft PR creation (PR #30) and merged-Issue closure (#25, #29) succeeded in W4.3. W4.4 reran 4 transient API/network and 11 publisher recovery test cases, **offline with simulated GitHub failures**, not against a live outage. No unattended 24/7 soak was performed.
- **Merge commits only.** A squash or rebase merge stops for an operator. There is no command for a manual completion yet, so such a feature stays in review; the operator closes the Issue by hand.
- **Every feature starts from the `dev` on GitHub, and local work can defer that** (Issue #155). At the activation the coordinator fetches `dev` from `origin` (into FETCH_HEAD and the remote-tracking ref) and creates the feature branch at exactly that commit, the recorded `base_sha`, whether or not the automatic merge is enabled. The checkout's own `dev` may be behind, ahead or diverged: it is neither used nor changed, and nothing has to be pulled after a merge. Local commits stay on it and are not part of the feature. The coordinator never resets, stashes, cleans, rebases or force-updates anything. Instead it defers the activation and tries again at the next poll:

  | Situation | Result |
  | --- | --- |
  | The fetch fails (network, GitHub, no `origin`, no such branch there) | Deferred. Neither the local `dev` nor an earlier fetched one is used instead |
  | A tracked file has an uncommitted change, staged or not | Deferred; commit it elsewhere or undo it |
  | A tracked file marked `assume-unchanged` or `skip-worktree` differs from the index, or is missing | Deferred, although `git status` does not show it; the message names it. The coordinator does not change the mark. A marked file without a change does not matter, unless the new base changes it and Git cannot confirm it is unmodified: then Git refuses the switch, and the mark has to be cleared (`git update-index --no-assume-unchanged` or `--no-skip-worktree`) |
  | An untracked or ignored file is in the way of a file of the new base | Deferred; the message names it, the file is unchanged, and no branch is created. Move the file away |
  | Other untracked or ignored files | They stay, and the feature is activated. Publication still needs a checkout without untracked files (§10.2) |
  | The branch `feature/issue-<N>` exists already | Deferred until a person has looked at it: the coordinator never takes over or deletes a branch. This also happens when the process was killed in the middle of an activation |

  The reason is in the Worker's log at every poll (`intake: deferred: issue-<N>: activation deferred: …`), in `github intake status`, and once per distinct reason in the events (`intake-activation-deferred`).
- **Detection delay:** a merge is seen at the next pass (up to `poll_interval_seconds`; the service may be idle longer between cycles).
- **One shared GitHub identity.** The coordinator pushes, opens the PR and closes the Issue as the same `spyderbg` login an agent can reach under `native-cli`. An agent could therefore also push to the feature branch or edit or merge the PR. A changed head stops completion, and a merge is accepted only with the verified head on `dev`, but nothing stops a merge itself. This is part of the accepted risk in §9.
- **No CI.** Remote CI is not configured; the PR states it.

### 10.10 Live verification record (2026-10-24)

| Scenario | Evidence and result |
| --- | --- |
| W4.3.2 / manual PR | Issue [#25](https://github.com/spyderbg/mx-admin-cloud/issues/25) approved as `issue-25.cli`, real agent verified head `8094a9c`; PR [#27](https://github.com/spyderbg/mx-admin-cloud/pull/27) was opened/merged **by a person**, merge `f631c5711803`. |
| W4.3.3 / adoption | After PR #28 (`0b62949`) was merged, `github publish poll issue-25` dry-run found PR #27 with 3 reads/0 writes. `--apply` adopted it, verified merge ancestry, recorded `done`, posted one completion comment, closed #25 (`completed`), and Project #2 showed `Done`. |
| W4.3.4 / first auto Draft PR | Operator approved Issue [#29](https://github.com/spyderbg/mx-admin-cloud/issues/29) using its exact spec SHA-256; Worker (real Claude Sonnet, foreground) verified `issue-29.cli` and automatically integrated/pushed `feature/issue-29`, then opened **Draft** PR [#30](https://github.com/spyderbg/mx-admin-cloud/pull/30) at head `932a9643f4d4`. The only changed file was `docs_agents/cli/w434-auto-pr-smoke.md`; required gates passed, GitGuardian passed. |
| W4.3.4 / human merge and closure | PR #30 was reviewed, marked ready and **merge-committed** to `dev` as `9861975d0d37`. The Worker had already stopped normally. One manual `github publish poll issue-29 --apply` later verified the merge, closed Issue #29 (`completed`), posted one completion comment and put its Project #2 item in `Done`. |

**Interpretation:** The W4.3 happy path was verified with real GitHub. W4.4 subsequently completed **bounded offline fault regressions** and a separate real-agent run **without GitHub calls**; live interruption of GitHub writes and 24/7 unattended operation are still **unverified** ([W4.4 record](w44-reliability-acceptance.md)). The Coordinator does **not** auto-merge; merge must be human-authorized and be a merge commit, not squash/rebase.


### 10.11 W4.4 publication reliability revalidation (2026-10-29)

The operator re-ran **4/4** selected Git/GitHub transient-error tests and **11/11** selected publisher-interruption tests on the W4.4 baseline. Verified cases include an unreachable Git remote, HTTP 503 on PR create, an uncertain PR-create response recovered by adoption, transient GitHub waits, an uncertain push, a crash after PR creation, **eight** crash points before/after push, create, completion, comment and Issue closure, and idempotent re-polling/restarts. The tests use **disposable local Git and mock GitHub**, checking exactly one PR and completion comment where applicable; **they do not reproduce a failure against the real GitHub service**.

W4.4's separate four-session real Claude/Codex smoke used a **no-remote** disposable repository and a GitHub shim that was never called. Its 69/69 success is evidence of agent and checkpoint recovery, **not** live GitHub outage handling. See [W4.4 acceptance](w44-reliability-acceptance.md). No new real GitHub Issue, PR or Project #2 item was created for W4.4 testing.

### 10.12 Revalidating a PR whose head a person changed

Publication verifies one head: the one integrated, pushed and opened as the Draft PR. If a person pushes commits to the PR's branch afterwards (for example to address a REQUEST_CHANGES review, §13), the PR no longer matches the candidate and publication stops (§10.5). `github publish revalidate` validates the new head of the **same** PR and only then moves the recorded candidate to it. Code: `feature_coordinator/revalidate.py`; tests: `feature_coordinator/tests/test_fc_revalidate.py`.

```bash
python -m feature_coordinator --tracker github --project-config ~/.config/mx-admin-agents/project.yaml \
  github publish revalidate issue-N                          # dry run: what it would do, the head to pass
python -m feature_coordinator ... github publish revalidate issue-N --head <full 40-character PR head SHA> --apply
```

`--head` must be the exact, full 40-character lowercase SHA that the dry run prints. An abbreviated, uppercase or malformed value is refused before anything is read. A PR whose head is not exactly that commit is `stale`: nothing is fetched, run or written, and the dry run has to be repeated. The dry run itself needs no `--head`.

| Step | What is checked or done | Otherwise |
| --- | --- | --- |
| 1. Read (dry run too) | The feature is an approved Issue's feature in `review` with its PR recorded, every task verified, nothing merged. The checkout is the feature's repository (the publisher's origin checks). The PR, read by number, is still the recorded PR: the publisher's identity checks (head branch and repository, base branch and repository, author) with only the head commit allowed to differ, plus the same URL and, if an earlier review bound it, the same node ID. It is open, and `origin`'s branch is at the PR's head. The approval still holds (the Issue re-read). No claim, no launch in flight, no reviewer process running | refused, deferred or `stale`; nothing is written |
| 2. The new head belongs to the feature | It contains the validated head (a fast-forward: history was not rewritten), adds no merge commit, and every path it adds, changes or removes is writable by one of the feature's tasks (protected paths never) | refused |
| 3. Validate (`--apply`) | Holds `github-publish.lock` and `github-review.lock`: no publication pass and no review run meanwhile. Records the attempt first. Fetches the branch and **fast-forwards** the shared checkout under project.lock EXCLUSIVE + git.lock (clean checkout, on the branch; never a reset, never forced, nothing pushed). Runs, at the new head, the original candidate's integration gates, the approved plan's (or the default) integration gates and every task's required gates, still under project.lock (no writer can start) | failed gates: `failed`, the candidate and the stop stay as they were |
| 4. Check again | The PR is re-read (identity, open, head) and `origin`'s branch is read | `stale`: nothing recorded; run it again |
| 5. Record (one transaction) | Re-reads the local facts first: the candidate still at the old head, the same PR, the branch at the new head, no claim. Then the candidate's head, draft flag and integration evidence move to the new head and its stop is cleared. The previous candidate (head, integration evidence, push, stop) is kept in the attempt record. The current AI review, bound to the old head, is **invalidated** (kept as history) | `stale` |
| 6. Notice | The review's invalidation notice is posted on the PR, once (§13.4) | deferred; the next run posts it |

**After it:**

- The publisher follows the same PR at the new head (it waits for a person, then verifies the merge against the new head).
- A **new independent AI review** is required. The Worker's review step starts it when `github.review.enabled` is on and the Worker runs: an invalidated review of an older head never settles a newer one. An operator can also run `github review run issue-N --apply`.
- An earlier PASS, PASS_WITH_NOTES or REQUEST_CHANGES is never evidence for the new head. `review_evidence` is bound to one head and to the current entry only.
- The review policy is unchanged. A blocking or major finding in the new review is REQUEST_CHANGES again.

**What it never does:** create, edit or merge a PR; push or force anything; reset or rewrite a branch; change the feature's or a task's state; activate another feature; touch the Worker service or its configuration. Records: `state/revalidation/<feature>.json` keeps every attempt (`validated`, `failed`, `stale`, `refused`, `deferred`, `interrupted`) and is never rewritten. The events are `publish-revalidation-started`, `publish-revalidated` and `publish-revalidation-ended`.

**Recovery and idempotency:** every step reads what is true first.

| Interrupted | On the next run |
| --- | --- |
| before the transaction | the candidate is still at the old head. The earlier attempt is marked `interrupted`. If the branch was already fast-forwarded, the run continues from anywhere on the way from the old to the new head |
| after the transaction, before the notice | the PR is at the candidate (`unchanged`); only the notice is posted |
| a repeat after success | `unchanged`; nothing is written |

Failed gates leave everything as it was: push a fix, then revalidate again.

**Limitations:** the person's commits are validated by the deterministic gates and the path rules, and reviewed by the new AI review. They are not attributed: with the shared `spyderbg` identity (§9) the coordinator cannot tell who pushed them. Only a fast-forward of plain commits is accepted. A merge of `dev` into the branch or a rewritten branch is refused, and a person resolves it (for example with a new Issue).

## 12. Label-driven planning and approval (W4.5)

> Status: **implemented and tested offline only** (mock GitHub, fake planner, the Action's real receipt code against the mock). Not activated: `github.planning.enabled` defaults **false**, and the workflow runs only once it is on the default branch (`main`). Code: `feature_coordinator/plan_digest.py` (canonical JSON, digests, markers; standard library only), `planning.py` (plan schema, deterministic validation, plan record, rendering), `planner.py` (the AI Feature Planner), `intake_plan.py` (the labels), `planning_commands.py`; `.github/workflows/worker-issue-labels.yml` and `.github/scripts/worker_issue_labels.py`. Tests: `feature_coordinator/tests/test_fc_issue_planning.py`.

A second way to approve an Issue, next to `/worker approve` (§2), which stays unchanged. The person never chooses a role or copies a digest: the Desktop Worker proposes an execution plan, the person reviews it on the Issue and approves it with a label.

### 12.1 The labels

| Label | Set by | Meaning |
| --- | --- | --- |
| `worker:plan` | a person | Plan this Issue (again). Each new label event is one request. |
| `worker:ready-for-review` | the coordinator | Plan version N is published on the Issue and waits for review. |
| `worker:approve` | a person | Approve exactly the current Issue text and the newest published plan version. |
| `worker:approved` | the coordinator | The approval was validated; the feature is planned (and activated when the checkout is free). |

`python -m feature_coordinator github planning labels --apply` creates the four labels once (existing labels are never edited).

### 12.2 What a person sees

1. Open and discuss the Issue as usual. Nothing happens.
2. Add **`worker:plan`**. Within a poll interval the Worker posts **one** comment, "Execution plan vN": the feature title and acceptance criteria, a table of tasks (ID, title, role, dependencies, gates), each task's instructions and intended paths, the integration gates, the plan digest, and how to approve or revise. `worker:plan` is replaced by `worker:ready-for-review`.
3. Review it. To change it, edit the Issue if needed, then remove and re-add `worker:plan`: a new version is published; any earlier approval no longer applies. Editing the Issue's title or body makes the published plan **stale** (one notice; `worker:ready-for-review` removed).
4. Add **`worker:approve`**. The workflow posts an *Approval receipt* (as `github-actions[bot]`); the Worker validates it, records the approval, replaces the labels with `worker:approved`, posts one acknowledgement and plans the feature with the plan's tasks. From here on it is the ordinary intake lifecycle (§3–§6, §10): recorded text, fail closed on any change, one feature per checkout, Draft PR, human merge.

A refused request or approval gets **one** notice saying why, and its label is removed. If the planner cannot assign the work within the role policies (a disabled role, a protected or approval-required path, unclear scope), it is **not** forced: the Issue gets a "Plan needs an operator" notice and nothing is published.

Example single-task plan (Issue "Export category items as CSV"):

| Task | Role | Depends on | Gates |
|---|---|---|---|
| `cli-export` — Add `content export-items` | cli | — | `cli-lint`, `docs-check` |

Example multi-role plan (Issue "Category export across the stack"):

| Task | Role | Depends on | Gates |
|---|---|---|---|
| `api` — CSV export endpoint | backend | — | `backend-tests`, `backend-lint`, `docs-check` |
| `ui` — Export button | frontend | `api` | `frontend-type-check`, `frontend-build`, `docs-check` |
| `cli` — `content export-items` | cli | `api` | `cli-lint`, `docs-check` |
| `docs` — Coordination notes | coordination | `api`, `cli`, `ui` | `docs-check` |

### 12.3 Planning (Desktop Worker only)

The intake poll (Worker service, or `github intake poll --apply`) runs at most **one** planner invocation per poll, after approvals are processed. The planner is the installed **Claude Code with the operator's subscription login**, under the native backend's rules: allowlisted environment (no API key, token or base URL is passed), `claude auth status` must report the claude.ai subscription before the request, and the session's `init` event must show `apiKeySource: none` afterwards. It gets **no tools** (`--tools ""`, `--permission-mode dontAsk`, `--restricted`, `--strict-mcp-config`, no session persistence) and runs in an empty directory under the state directory, so planning cannot read or change the checkout; the coordinator puts the Issue text, the available roles with their owned/excluded paths and required gates, the protected and approval-required paths, the gate list and an excerpt of `AGENTS.md`/`CLAUDE.md` into the prompt. The Issue text is marked as data. While it runs, the service record keeps heartbeating, and a stop signal, `worker stop` or `worker pause` ends the run (the request is retried later). No GitHub-hosted runner ever runs a model.

Every proposal is validated deterministically (`planning.canonical_plan`); nothing the model says is trusted:

- exactly the documented keys — `grants`, `steps`, `provides_contract` or any other key is refused (a plan cannot widen a permission);
- 1..`max_tasks` tasks, unique IDs, **at most one task per role** (no splitting for its own sake);
- every role enabled and with intake gates (the hand-approvable roles; `automation` is disabled);
- every intended path an exact path or `<dir>/**` inside the role's owned paths, outside its exclusions, never protected or approval-required;
- dependencies on known tasks, no self-dependency, no cycle;
- the role's intake gates always present (first, in configured order); a plan may only **add** configured gates. Integration gates are the coordinator's (`contract-check`, `docs-check`).

A refused proposal is fed back to the planner once (`max_attempts: 2`), then the request needs an operator. Attempts are counted **before** each run, so a crash loop cannot exceed the budget; an unavailable planner (not logged in, API-key login) defers without using an attempt.

### 12.4 The approval digest

`plan_digest.py` serializes canonically (UTF-8 JSON, sorted keys, no whitespace, no floats). The **plan digest** is the SHA-256 of the canonical plan, which carries its schema (`mx-feature-plan/v1`), **version**, repository, Issue identity (number, database ID, node ID), the Issue's spec digest at planning time, the feature and the tasks. The **approval digest** is the SHA-256 of the approval statement (`mx-worker-approval/v1`): repository name and ID, Issue identity, the exact normalized title and body with the legacy spec digest, the plan's schema, version and digest, every task's role, dependencies and gates, and the integration gates. Nobody types it; it is shown as `mx-worker-approval/v1:sha256:<hex>`.

### 12.5 What the coordinator validates before anything is planned

The receipt is **evidence only**. `github-actions[bot]` is **not** added to `command_authors`; only a well-formed receipt from `receipt_author` is read, and the approval is accepted only if all of these hold, re-read at validation time:

- exactly one receipt for the newest `worker:approve` label event; repository (name, ID) and Issue (number, database ID, node ID) match;
- GitHub's own Issue events show that label event (ID, actor, time), the label is still present, and no newer `worker:plan` request exists;
- the actor is a command author with at least `command_min_permission` **now**;
- the receipt names the latest version, its digest and its published comment; that comment still carries exactly the recorded plan; the plan was published before the label was added, is still `published`, and is still valid under the current configuration;
- the Issue's title and body are unchanged since planning; the locally recomputed approval digest equals the receipt's;
- the receipt comment was never edited (its `updated_at` equals its `created_at`: anyone with write access can edit a bot's comment, and GitHub keeps the bot as author);
- the Actions run named by the receipt exists, ran `.github/workflows/worker-issue-labels.yml` for an `issues` event on the default branch, triggered by the same actor, and was **created between the label event and the receipt** (5 s tolerance for GitHub's whole-second timestamps), so an older run of the workflow cannot be reused;
- **one run, one receipt:** no other receipt on the Issue names the same run, and no approval accepted before (any Issue, local intake records) was backed by it.

Anything else — forged, stale, malformed, mismatched, edited, a receipt from a person, two receipts, a reused or out-of-window run, no receipt after `receipt_wait_seconds` — refuses the approval with one notice; nothing is recorded or started. A valid approval becomes `intake/issue-<N>.json` with **schema 2** (`plan`, `task_ids`, `anchor`, `integration_gates`), written before anything else.

### 12.6 The GitHub Action

`.github/workflows/worker-issue-labels.yml` runs on `issues: labeled`, only for `worker:plan` and `worker:approve`, with `permissions: {}` at the top and `contents: read`, `issues: write` for its one job, a sparse, credential-less checkout pinned by commit SHA, and one step: `python3 -I .github/scripts/worker_issue_labels.py` (standard library plus `plan_digest.py`). Nothing from the event is placed on a command line. For `worker:plan` it only refuses (and removes) a request from an account below `write`. For `worker:approve` it checks the newest plan comment (by `WORKER_PLAN_AUTHORS`, default the repository owner — the Worker's `gh` account) against the Issue **as it was when the label was added** (the event payload) and posts one receipt, or one refusal and removes the label. Comments and labels written with the job token trigger no further workflow runs.

**Which label event.** The event payload carries no event ID, so the step answers the newest `labeled` event of its label. GitHub's events API can lag the webhook, so the newest *visible* event may be an earlier one that was already answered. An answered event (or a newer one by someone else) therefore never ends the wait: the step looks again after 5, 10, 15, 20 and 30 s for an **unanswered** event by the label's sender. If none appears it posts nothing and the job **fails** with the reason (re-run it once the event is visible; the coordinator refuses a label without a receipt after `receipt_wait_seconds`). Every receipt and refusal names its label event and its workflow run, so a re-run of the run that answered (same run ID, any attempt) recognizes its own answer and succeeds without posting; a second, different run for an already-answered event (a duplicate delivery) fails explicitly and posts nothing. No receipt or refusal is ever posted twice.

**Concurrency.** The `concurrency` group is set on the **job**, so only events that pass the job's condition (`worker:plan` or `worker:approve` on an Issue) join it; other labels, including the two the coordinator sets, never queue and cannot cancel approval work. The group is per Issue **and** label: runs that could answer the same event are serialized, a plan request never replaces a pending approval, and a pending approval run can only be replaced by a newer approval run on the same Issue, which answers the newest approval event — the only one the coordinator considers.

### 12.7 Compatibility, recovery, idempotency

- `/worker approve <role> <spec-sha256>` works exactly as before and keeps writing **schema 1** records with exactly the schema-1 fields, so the current Worker (or a rollback) reads them; schema-1 records written earlier load unchanged. Schema-2 records (label approvals) and `plan/` records are **not** readable by pre-W4.5 code: see §12.11 before any rollback. With `github.planning.enabled: false` (the default) the labels are ignored and nothing here runs.
- A planned feature uses the established lifecycle: `workflow.plan` (DAG validated), activation, claims, checkpoints, Git ownership checks, retries, the fail-closed Issue checks for **every** task, automatic Draft PR (integrated with the approved integration gates), Project #2. The approved Issue belongs to the **feature**: its tasks get no Issues of their own, the queued comments of the feature and all tasks go to the approved Issue, and its Project #2 card shows the feature's status (Blocked while a task needs a person).
- Write-ahead everywhere: the request and each planner attempt are recorded before the run; a plan version before its comment; the comment carries an operation marker and is found again after a crash; the approval record before the labels. Repeated polls, duplicate label events, repeated approvals and restarts create no second plan, comment, receipt, record or feature.

### 12.8 Configuration (`github.planning`)

`enabled` (false; needs `github.intake.enabled`), `provider` (`claude`, must be Claude Code), `model` (`opus`), `timeout_seconds` (900), `max_attempts` (2), `max_tasks` (4), `max_instructions_characters` (6000), `receipt_author` (`github-actions[bot]`, must be a bot login), `receipt_workflow`, `receipt_wait_seconds` (900), `conventions_files` (`AGENTS.md`, `CLAUDE.md`), `max_conventions_characters` (6000), `subscription_recovery` (false, Issue #96, §12.14), `subscription_max_rechecks` (36, 1..200), `subscription_max_wait_seconds` (604800, 3600..691200). See [project-config.example.yaml](project-config.example.yaml).

Commands: `github planning status`, `github planning show N` (read-only, local), `github planning labels [--apply]`; `github intake show N` also shows the plan state.

### 12.9 Limitations and actual guarantees

- **Shared identity (accepted risk, unchanged, §9).** The Worker and the operator share the `spyderbg` login. A `worker:approve` label added with that token is indistinguishable from the operator's, so the actor and permission checks do **not** prevent approval impersonation; nothing in W4.5 changes that, and no check below claims to. The coordinator itself never adds `worker:approve`. Agent sessions do not get the login while `runtime.native_hardening` is on (it hides `.config/gh`); with it **off — the production setting today** — an agent with shell access under the operator's HOME may reach the `gh` login and could add the label, exactly as it could post `/worker approve` (§9). Closing this needs a separate Worker identity; credentials, accounts and hardening are deliberately left as they are.
- **What the receipt checks guarantee.** `github-actions[bot]` is shared by every workflow of the repository, on any branch: any workflow with `issues: write` can post as that bot, and anyone with write access can edit a bot comment. The receipt is therefore never the authority. What the coordinator verifies itself (§12.5) — GitHub's own label event, the actor's command-author status and permission now, the recorded and published plan, the current Issue text, the recomputed approval digest — decides. The run checks add that an accepted receipt names a run of this workflow on the default branch, by the approver, **created for this approval** (between label and receipt), **unedited**, and backing **no other receipt or approval**. They cannot prove that this run posted the comment: a receipt forged by another workflow could still name the genuine run of the same approval while it has not posted yet. Forging needs write access (to push a workflow), which today only the shared identity has, and a forged receipt can at most corroborate facts the coordinator checks anyway; the one Action check it could skip is "the Issue text at the moment of labeling" (the coordinator checks the current text).
- **An edited receipt is refused** even when the edit changes nothing visible (GitHub reports a new `updated_at`). Re-add `worker:approve` to get a fresh receipt.
- **GitHub is trusted for facts** (label events, permissions, run metadata and timestamps); a compromised GitHub account defeats every check here.
- **The plan is model output.** Validation bounds roles, paths and gates, and a person approves it, but the instructions themselves are only as good as the review. Intended `paths` are guidance: a `<dir>/**` subtree may contain protected paths, which the role policy still refuses at run time.
- **Offline only.** No real Claude Code planning run and no real Actions run were made for W4.5.

### 12.10 Operational impact: the planner runs inside the Worker's loop

A planner invocation runs synchronously inside the Worker service's GitHub poll (`_poll_github`, before the active feature's step). While it runs, the service keeps heartbeating and honours stop, `worker stop` and `worker pause` (a paused service does not poll at all), but **the active feature does not advance**: no task is launched, settled or retried. One poll can take up to `max_attempts × timeout_seconds` — 2 × 900 s = **30 minutes** with the defaults — and at most one plan request is planned per poll. Agent runs are not affected mid-run (they are not polled concurrently).

Conservative settings for the first supervised trial:

```yaml
github:
  planning:
    enabled: true
    max_attempts: 1          # one subscription request per plan request; a refused plan goes to an operator
    timeout_seconds: 300     # a no-tools planning answer normally takes well under a minute
    max_tasks: 2             # start with single- and two-role plans
```

Trial with no feature active, so a long planner run delays nothing. Raise the values only after observing real planning times.

### 12.11 Rollback to pre-W4.5 code

`/worker approve` records (schema 1) stay readable by older code. Records written by label approvals are not: pre-W4.5 code refuses `intake/issue-<N>.json` with **schema 2** (strict loader) and does not know `plan/issue-<N>.json`. Before reverting the code:

1. Set `github.planning.enabled: false` and restart (labels are ignored from then on; this alone needs no code rollback).
2. Let every planned feature finish (Draft PR merged, Issue closed) or stop it (`python -m feature_coordinator stop <task>` for running tasks, then hold them).
3. With the service stopped, move every intake record with `"schema_version": 2` and the whole `plan/` directory out of the state directory (keep them as evidence; do not edit them), together with the local features they created if those must not be resumed by the old code.
4. Revert the code, start the service and check `github intake status`.

Re-applying W4.5 later reads the archived records again if they are moved back.

### 12.12 Before activation: compare the shared approval code on `main` and `dev` (read-only)

The Action runs `main`'s copy of `plan_digest.py`; the Worker runs its own checkout's (`dev`). The two must be byte-identical, or every approval is refused with a digest mismatch (fail closed, but confusing). Check, without changing anything:

```sh
git fetch origin
for f in feature_coordinator/plan_digest.py .github/scripts/worker_issue_labels.py \
         .github/workflows/worker-issue-labels.yml feature_coordinator/__init__.py; do
  printf '%-48s main=%s dev=%s\n' "$f" "$(git rev-parse --short origin/main:"$f" 2>/dev/null || echo MISSING)" \
         "$(git rev-parse --short origin/dev:"$f" 2>/dev/null || echo MISSING)"
done
git diff --stat origin/main origin/dev -- feature_coordinator/plan_digest.py .github/scripts/worker_issue_labels.py \
         .github/workflows/worker-issue-labels.yml      # must print nothing
git -C <worker checkout> rev-parse HEAD:feature_coordinator/plan_digest.py   # the Worker's copy: same blob
```

Every pair of blob IDs must match (until step 2 of §12.13, `main` shows `MISSING` for the three W4.5 files). Repeat after every release that touches `plan_digest.py` or the Action, and after every dev → main merge.

### 12.13 Production activation (operator steps; not done by W4.5)

1. Review and merge the W4.5 PR into `dev`; update the Worker's checkout as usual (pause → stop → fast-forward → start → resume). Planning stays disabled.
2. Bring `.github/workflows/worker-issue-labels.yml`, `.github/scripts/worker_issue_labels.py` and `feature_coordinator/plan_digest.py` to `main` **without deploying**: a commit reaching GitLab `main` deploys production, so use a dedicated `[skip ci]` commit that copies exactly those three files from `dev` (never fast-forward `main` to `dev` for this). Then run the read-only comparison of §12.12.
3. Create the labels: `python -m feature_coordinator github planning labels --apply`.
4. Optionally set the repository variable `WORKER_PLAN_AUTHORS` (default: the repository owner, which is the Worker's `gh` account).
5. Enable `github.planning` in the Worker's project configuration with the conservative settings of §12.10 (intake must be enabled) and restart the service.
6. Run one supervised test on a throwaway Issue, with no feature active: `worker:plan` → review → `worker:approve`; check the receipt and its run, `github planning status` and `github intake status`.

### 12.14 Subscription exhaustion during planning (Issue #96)

**Why.** On 2026-11-28 the planner of Issue #95 stopped after 0.3 s. Claude Code reported "You've hit your 5-hour limit · resets 1:50pm (Europe/Sofia)". The run counted as a failed attempt, the request ran out of attempts, and the coordinator posted **Plan needs an operator**, removed `worker:plan` and answered the request. Nothing continued after the reset. With `github.planning.subscription_recovery: true`, an exhausted subscription no longer ends the request.

**Recognition.** The planner uses the AI review's classifier (`subscription_limit.claude_stream_limit`, §13.8). It reads only the CLI's own event fields: `api_error: "usage_limit_reached"`, a `rejected` rate-limit event with `resetsAt`, a synthetic API-error message. It never reads model text or the Issue. The session checks run first and are unchanged: subscription login, `apiKeySource: none`, the model family, no tools. An authentication error, a transient 429, a timeout, an invalid proposal or an unknown failure keeps the existing rules.

**The wait.** On a recognized limit:

- the planner attempt is given back;
- the SAME request records `subscription_wait` inside the plan record's `request`, which is the original `worker:plan` label event (ID, actor, time). The wait holds the first and latest notice, the next allowed request, how reliable the reset is, the Issue's spec digest, and the provider and model;
- the request stays unanswered and `worker:plan` stays on the Issue. No plan is published and no feature is created;
- no planner runs for **any** Issue before the next allowed request. The cooldown is derived from the plan records themselves, so the recorded wait is the only file written.

The poll returns at once and never sleeps. While the cooldown is unchanged it logs nothing.

**Timing and limits.** The schedule is the AI review's (`subscription_limit.next_wait`):

- **Reliable reset:** the CLI's `resetsAt`, else its "resets 1:50pm (Europe/Sofia)" notice read in that time zone (midnight and daylight-saving handled). The next request is made 60 s after it.
- **No reliable reset:** the next request is made after `worker.retry.subscription.recheck_interval_seconds` (900 s).
- **Budget:** planning has its own, `subscription_max_rechecks` (36, which is 9 h at the 900 s interval) and `subscription_max_wait_seconds` (7 days). The review budget is unchanged; task execution has its own (Issue #102, [worker-autonomy §7.2](worker-autonomy.md#72-independent-task-subscription-recovery-budget-issue-102)).

Beyond the budget the request needs an operator. The same record write that saves the last wait also answers the request (attention, kind `subscription`), so no further planner request is ever made. The notice and the label cleanup follow.

**Resumption.** After the reset the ordinary request checks run again:

- the Issue is open and eligible;
- `worker:plan` is present and its newest label event is the same request;
- the actor is still authorized;
- no approved intake exists.

The recorded binding must also still hold: the Issue's identity, its spec digest, and the planning provider and model.

The binding lasts as long as the request, not just while it waits. Suppose a resumed planner run is cancelled (pause, stop), the planner is unavailable, or the Worker dies during the run while the ordinary attempts allow another one. The same unfinished request is then checked against the same binding before each later run, also after a restart. Only a new label event replaces the binding.

None of this resets the recovery budget: a repeated limit continues the original count from the first notice. It also never renews an expired cooldown: the next poll runs the planner again.

- **Changed text, identity, provider or model:** the request needs an operator. No other model is ever substituted.
- **Withdrawn authorization:** refused as before.
- **Removed label or closed Issue:** nothing is planned.
- **Replaced label event:** a new request, planned by the ordinary rules once the cooldown is over. The old request never resumes.

**The cooldown outlasts its request.** The cooldown belongs to the subscription, not to the request that recorded it. Every recorded wait whose next allowed request lies ahead holds it, including a wait whose request was:

- withdrawn (label removed, Issue closed or no longer eligible);
- superseded by a newer label event;
- refused because authorization was withdrawn;
- stopped in operator attention because the budget was exhausted.

A recorded wait is replaced only by a request made after the cooldown expired, so none of these shortens it. Other eligible requests stay blocked until the recorded time, also across a restart.

**Pending request versus cooldown.** A request is *pending* (reported as `WAITING_SUBSCRIPTION`) only while it will resume by itself: in `planning`, unanswered, and its wait neither resumed nor ended. The planning pass marks the wait of a withdrawn or superseded request `ended` (with the reason; event `plan-subscription-withdrawn`). A refused request is answered, which already excludes it. When the same label event is seen again, for example after the Issue was reopened, the mark is cleared (event `plan-subscription-pending`) and the request resumes after the cooldown as usual. These marks only affect reporting, never the cooldown.

A resumed request produces exactly one plan version and one plan comment, with the same operation markers as §12.7. Planning never approves, activates or runs anything.

**Crash consistency.** Each step is a single record write, with the notice and labels following it:

- **The wait:** one write of the plan record holds the given-back attempt and the wait, and the terminal attention when the budget is exhausted. A crash afterwards leaves either a waiting request or an answered one, never a request that could run the planner early.
- **The notice and labels:** posting the attention notice and removing the labels is idempotent. After a crash, the answered-request path completes them. The same path now also finishes an ordinary attention whose notice a crash interrupted, which was a pre-existing window.
- **The plan comment:** a resumed plan is published with the existing write-ahead markers.
- **Fault points:** `crash-after-plan-subscription-recorded`, `crash-after-plan-attention-recorded`, `crash-after-plan-attention-notice`.

**Pause, stop, restart.** The Worker does not poll while paused. A stop or pause cancels a running planner, and the attempt is given back. Nothing is held in memory, so a restarted Worker keeps waiting and resumes on time.

**Reporting.**

- `worker status`, `worker waiting`: for each pending request, `Planning: WAITING_SUBSCRIPTION (pending authorized request …)` with the resume time (UTC and local), planner attempts consumed, provider and model. The cooldown is a separate line, `Planner subscription cooldown (all Issues; not a plan request)`, shown while it lasts, even when no request is pending.
- `worker health`: the `plans` rows (pending or stopped requests) and `planning_cooldown` (or null). A pending request is **WAITING** and healthy. A cooldown without a pending request does not change the Worker's state.
- `worker attention`: a request that stopped waiting (`SUBSCRIPTION_EXHAUSTED`). The Worker is **NEEDS_ATTENTION** and `worker health` is not healthy.
- `github planning status` / `show`: `subscription: WAITING_SUBSCRIPTION` (or resumed / stopped / withdrawn, with the reason / ended).
- Events: `plan-subscription-wait`, `plan-subscription-withdrawn`, `plan-subscription-pending`, and `plan-requested` with `resumed: true`.

**Operator.** After the budget is exhausted, check the subscription, then remove and re-add `worker:plan` to make a new request. There is no bypass of a recorded cooldown.

**Relationship with the AI review (§13.8).** Both use one subscription when `github.planning.provider` and `github.review.provider` name the same Claude Code profile. Each keeps its own state and budget. The planner does not consult the review's cooldown and the review does not consult the planner's (see the proposal in the Issue #96 report). Task agents keep the W4 task policy.

**Rollback.** Older code reads the records: the wait is a key inside the existing `request` mapping, and `PlanRecord`'s fields are unchanged. Older code ignores the wait, so its next poll makes one planner request and handles a repeated limit as before. It refuses the three new configuration keys, so remove them first.

## 13. Independent AI review of the Draft PR (W4.6.1, R1 and R2)

> Status: **R1 (operator-started, PR #54) and R2 (started by the Worker service, §13.7, PR #56) merged and used live**: the Worker's reviews are on the Draft PRs #60, #89, #92, #94 and #97 (the first ones needed the fix of PR #61, §13.6). The automated tests are offline (mock GitHub, fake reviewers and fake reviewer processes, disposable repositories; no model call). `github.review.enabled` defaults **false**. Code: `feature_coordinator/review.py` (binding, records, comments), `review_context.py` (the reviewer's input), `reviewer.py` (Claude Code without tools), `review_result.py` (validation, outcome, comment), the `github.review` section of `config.py`, `review_commands.py`; R2: `review_worker.py` (the service step, reporting), `review_process.py` (the reviewer process). Tests: `feature_coordinator/tests/test_fc_review.py`, `test_fc_reviewer.py`, `test_fc_review_worker.py`. Design: Issue #53; R2: Issue #55.

After publication (§10) has opened the single Draft PR of an approved Issue's feature, an operator can have it reviewed by an AI reviewer that did not write it (R2: once enabled, the Worker service does this by itself, §13.7):

```bash
python -m feature_coordinator --tracker github --project-config ~/.config/mx-admin-agents/project.yaml \
  github review run issue-N            # dry run: what would be reviewed (reads GitHub and the checkout only)
python -m feature_coordinator ... github review run issue-N --apply
python -m feature_coordinator ... github review status | show issue-N
python -m feature_coordinator ... github review retry issue-N --reason "…" --apply
```

The review is **advisory**. It never merges, approves, marks the PR ready, changes a feature or task, or touches publication, completion, the approved Issue or Project #2. The task and integration gates stay authoritative and a person decides whether to merge.

### 13.1 What is reviewed, and the binding

Only the feature's Draft PR as the publisher recorded it: the PR is read fresh and must still pass the publisher's own identity checks (repository, head branch → base branch, the **verified head**, author), be open, and publication must not be stopped. A review is bound to:

| Bound fact | Source |
| --- | --- |
| repository, feature, Issue | the configuration and the intake record |
| PR number and node ID, head branch and **head SHA** | the fresh PR, equal to the verified candidate |
| base branch and **merge base** | `git merge-base` of the freshly fetched base branch and the head; it must be the feature's base commit |
| approved spec digest; plan and approval digests (W4.5) or the approval comment (`/worker approve`) | the intake record (a planned record's plan must still match its digest) |
| reviewer provider kind and model | `github.review` |

`binding_sha256` covers exactly these. The observed base tip and GitHub's `base.sha` are recorded but not bound: the review is of the **PR head's diff** (`subject: pr-head-diff`), not of a future merge result with a newer `dev`, which a later merge step must validate on its own. The input digest (`input_sha256`, the exact prompt) and the diff digest are recorded with each review.

One review per verified head and generation: a second `run` with an unchanged binding changes nothing. A changed binding (a new head, another PR, a different spec, plan, approval or reviewer configuration), a PR that no longer passes the publisher's checks, or an approval that no longer holds **invalidates** the current review (one short notice on the PR if its comment was posted) and the next run starts a new generation. `retry` supersedes the current review on purpose (recorded with who and why).

**Checked again when the reviewer finishes.** A live review can take minutes, and the PR, its head or the approved Issue can change meanwhile. Before a valid answer (PASS, PASS_WITH_NOTES, REQUEST_CHANGES) is recorded, `ReviewRunner.recheck` reads everything again: the feature still in review with the same PR, the PR re-read and still passing the publisher's checks, open, publication not stopped, and the binding re-derived (fresh base fetch, merge base, Issue, plan) equal to the reviewed one.

- **Stale:** the answer is kept as **history only**. In the same write the entry is invalidated with the original reviewed head and the reason. Nothing is posted, it is never evidence, and the run reviews nothing new. The next operator run treats the PR as at the start of any run: an unverified head or a closed PR stops; a withdrawn approval or a moved base is ERROR without a reviewer run.
- **Re-read failed** (GitHub unavailable, `git fetch` failed, a busy Git lock): the answer is **held**, not recorded, and the run is deferred. The next run checks the binding fresh first. If it still holds, the held answer is recorded without another reviewer run; if not, the held answer stays in the record as history and the usual rules apply.

### 13.2 What the reviewer gets, and what it cannot do

The reviewer is the W4.5 planner's invocation: Claude Code with the operator's **subscription** (the allowlisted environment, `claude auth status` must show the claude.ai login; an API-key login makes the reviewer unavailable), **no tools** (`--tools ""`, `--permission-mode dontAsk`), no MCP server, `--restricted`, an **empty working directory** under the state directory, `--json-schema` for the answer, the existing supervisor's deadline. It receives no GitHub credential; only coordinator code posts comments.

Its prompt holds: the approved Issue title and body (as recorded at approval), the approved plan or task, the tasks' path rules and the protected / approval-required paths, the task and integration gate results, the commit subjects, `CLAUDE.md` / `AGENTS.md` **as of the base commit** (a PR cannot rewrite them for the reviewer), and the diff from the merge base to the head (`git diff --no-ext-diff --no-textconv` through gitsafe). All of it is fenced as untrusted data with a random nonce. Before anything goes into the prompt the coordinator removes control characters, redacts credential-like strings, and withholds the content of files matching `runtime.secret_patterns` or the protected paths and of files that hold a private key at the base or the head; each of these becomes a coordinator note, so such a review is at best PASS_WITH_NOTES. A changed file whose diff Git does not show because of a `.gitattributes` rule (`-diff`, `binary`) is listed as "diff hidden by a Git attribute" and becomes a note too: check such a file yourself before you merge. The redaction (`review_context.clean`) runs over **every part of the finished prompt**, one line or fenced block at a time: the Issue, the approved plan (summary, acceptance criteria, task titles, instructions and acceptance criteria, gates) or the single task's title, the path rules, gate results, commit subjects, conventions, the file list and the diff. A section added later cannot bypass it. A diff over `max_diff_characters` is not reviewed (ERROR), never truncated.

**What counts as a limitation.** The reviewer is told to list under `limitations` only what keeps the review incomplete: a part of the change, or a requirement, that it could not judge from its input, with what was missing. Having no tools and seeing only this diff is the normal scope of every review and not a limitation by itself. The coordinator does not interpret the texts: every limitation the reviewer lists rules out a plain PASS and blocks the automatic merge (§16.1).

After the run the coordinator refuses it (ERROR, no retry) when the stream shows an operational tool or MCP server offered, any operational tool use, a tool result for any other call, a permission denial, no `init` event, an API key, another model family, or a file written into the empty working directory.

**Structured output is the one permitted tool.** With `--tools ""` and `--json-schema`, Claude Code (2.1.319, observed live on PR #58 and PR #60) still offers exactly one tool, its internal `StructuredOutput`. The protocol runs in four steps:

1. the `init` event lists `tools: ["StructuredOutput"]`;
2. the model calls it once (`tool_use`, input = the answer);
3. Claude Code checks the input against the schema and acknowledges it (`tool_result` "Structured output provided successfully");
4. the `result` event carries the same object as `structured_output` (and its JSON as `result` text).

This tool reads, writes and runs nothing. The coordinator keeps three things apart:

| | Rule |
| --- | --- |
| Operational tools (Bash, Read, Write, Edit, Glob, Grep, MCP tools, any other name) | forbidden: offered or used, the run is refused |
| Internal structured-output delivery | narrowly permitted: only when `--json-schema` was requested, offered **alone**, called as a plain `tool_use` of the main session; the answer counts only if Claude Code acknowledged every call, accepted exactly one, and `structured_output` is that same object (never the result text). Otherwise the attempt has no answer (failed) |
| GitHub writes | the trusted coordinator only |

Calling `StructuredOutput` proves nothing about the answer: it is validated deterministically like any other (§13.3).

**No-tools mode reduces exposure; it is not OS-level isolation.** The model cannot read, write or run anything and sees only the prompt; the Claude Code program itself still runs unsandboxed as the operator (it reads its own login under HOME and reaches its API). OS confinement is W1's subject (native hardening, bwrap).

### 13.3 Outcomes (deterministic)

The coordinator validates the answer — exactly the expected keys and types, the bound head SHA, every finding on a **changed** file with lines inside that file at the head (null for binary, hidden or withheld files), bounded lengths and at most `max_findings` findings — and derives the outcome from the findings; the reviewer's verdict only has to agree.

| Outcome | When |
| --- | --- |
| PASS | valid answer, verdict `pass`, no finding, no limitation, no coordinator note |
| PASS_WITH_NOTES | valid, no `blocker`/`major` finding, verdict `pass` or `pass_with_notes`, at least one note |
| REQUEST_CHANGES | valid, at least one `blocker` or `major` finding, verdict `request_changes` |
| ERROR | anything else: invalid or contradictory answers on every attempt, a refused run, a timeout on every attempt, a reviewer unavailable for `unavailable_wait_seconds`, an exhausted subscription beyond its recheck budget or maximum wait (§13.8), an approval that no longer holds, a base that does not match, `independence: require` unmet, a diff that cannot be reviewed |

A blocking or major finding never yields PASS. An ERROR is never turned into a pass: only a new head or an explicit `retry` starts a new review.

### 13.4 Records, comments, recovery

`state/review/<feature>.json` holds every entry: binding, digests, independence (`provider`, `model` or `none` relative to the implementing agents), attempts with their status, the validated findings, the outcome and the comment. Writes are ahead of the action they protect:

- the entry exists before anything runs; each attempt is counted **before** the reviewer starts, so an attempt a crash interrupted stays counted (with `max_attempts: 1` the review becomes ERROR; `retry` starts again);
- an unavailable reviewer (CLI missing, not logged in, API-key login) or a cancelled run gives its attempt back and the run is deferred; after `unavailable_wait_seconds` of unavailability the review is ERROR;
- W4.8.2, with `subscription_recovery`: a run in which Claude Code reported an exhausted subscription gives its attempt back too, and the same entry waits for the reset (§13.8);
- the comment's operation is recorded before the request and looked for (its marker, by the coordinator's account) before any repost; a crash between posting and recording never duplicates it, and the next run posts a comment that a crash prevented;
- `github-review.lock` allows one run at a time; a second one is deferred.

**History, outcome, evidence.** These are kept apart:

| | What it is | Where |
| --- | --- | --- |
| History | every entry ever made, including invalidated, stale and held answers | `load_review()`, `github review show` |
| Completed outcome | the current entry's outcome, ERROR included; for people | `review_rows()`, `github review status` |
| Evidence | the current entry, complete, a real review outcome (PASS, PASS_WITH_NOTES or REQUEST_CHANGES; never ERROR), its stored binding matching its digest, for exactly the asked PR and head, its comment posted | `review_evidence(store, feature, pr, head)` |

Evidence is advisory and **never approval to merge**: REQUEST_CHANGES is evidence too, and nothing acts on evidence in R1. A later step that does (W4.6.3) must itself, at that moment:

- re-derive the binding from fresh reads (`ReviewRunner.recheck(feature, entry)` must return nothing);
- apply its own rule for which outcomes it accepts;
- keep the deterministic gates authoritative;
- treat the local record as forgeable while the limitations below stand.

The PR comment shows the outcome, head, merge base, reviewer, independence and findings; model text is redacted, escaped and has its @-mentions neutralized. It is a plain comment from the coordinator's account, never a GitHub review approval: that account is shared (`spyderbg`) and must never look like an independent authorization.

### 13.5 Configuration (`github.review`)

See [project-config.example.yaml](project-config.example.yaml): `enabled` (false), `provider` (`claude`; only a Claude Code provider is accepted), `model` (`opus`), `independence` (`prefer` | `require`), `timeout_seconds` (600), `max_attempts` (1), `unavailable_wait_seconds` (3600), `max_diff_characters` (150000), `max_findings` (30), `poll_interval_seconds` (60, R2: how often the Worker service's review step runs, 10..3600), `subscription_recovery` (false, W4.8.2, §13.8), `subscription_max_wait_seconds` (604800, W4.8.2, 3600..691200), `subscription_max_rechecks` (36, W4.8.2, 1..200). Unknown keys are refused. Enabling it needs `github.intake.enabled` and `github.publish.enabled`; with it enabled, the Worker service reviews every verified Draft PR by itself (§13.7).

### 13.6 Limitations

- No Codex reviewer, no fallback provider (R4). No CI validation. The automatic merge that uses this review is a step of its own, off by default (§16).
- The reviewer sees the diff and the prompt only, not the rest of the repository. Prompt injection through the diff or the Issue can still bias its verdict; the outcome is advisory and the gates stay authoritative.
- The shared `spyderbg` identity and `runtime.native_hardening` off: an implementing agent with shell access could reach the GitHub login or the state directory and forge a comment or a local record. The automatic merge (§16) therefore also needs the operator's signature, and is accepted for supervised trials only (§16.6).
- The re-check after the reviewer narrows the race to the seconds between it and the comment; nothing pins the PR head on GitHub. Evidence describes the head at that moment, so any later consumer must re-check at its own time (above).
- The credential patterns are heuristics. They can miss an unusual secret format and can over-redact (for example, a long hyphenated word containing `sk-`). Over-redaction only adds a coordinator note.
- The post-run checks of the `init` event were first written for `tools: []`. The first live runs (Claude Code 2.1.319, PR #58 and PR #60) offered `["StructuredOutput"]` and were refused; since Issue #59 that delivery alone is accepted (§13.2), checked against the recorded shape of those runs. A future CLI that changes the protocol (another tool name, a second tool, the answer elsewhere) is refused or has no answer, never accepted. A review uses the operator's Claude subscription quota (bounded by attempts and the timeout).
- R2 (§13.7): under systemd a crash of the service process also ends its reviewer (KillMode=mixed): the attempt is interrupted and stays counted, so with `max_attempts: 1` that review is ERROR until an operator runs `retry`. A graceful stop or restart cancels the reviewer instead (attempt given back, one new model request after the restart). Whether a process is the reviewer is decided by its process tag in `/proc/<pid>/environ` (best effort, as for the agents' run tags); the reviewer process itself is coordinator code running as the operator, not confined beyond the CLI's no-tools mode.

### 13.7 Automatic review by the Worker service (R2)

With `github.review.enabled`, the Worker service runs a **review step** right after its publication step (and before the intake poll), at most every `github.review.poll_interval_seconds`, never while paused. The step holds `github-review.lock` for seconds and **never waits for the model**; the heartbeat, cancellation and the other steps go on while a review runs. `github review run` and `retry` stay as in R1 (the reviewer runs in the foreground).

**Starting.** Only while no reviewer process runs and no agent holds a claim on the checkout, the step takes the first approved Issue's feature in `review` whose recorded PR publication has not stopped (`attention`) and that still needs a review, and does exactly R1's run (§13.1: fresh binding, the publisher's identity checks, preconditions; one review per verified head and generation) — except that the attempt, counted **before** it starts, runs as one separate **reviewer process**: `python -m feature_coordinator github review exec RUN_DIR` (internal). Before counting, the reviewer's availability is checked without a model request (the CLI, its flags, the subscription login); an unavailable reviewer uses no attempt, starts no process, is reported once, and makes the review ERROR after `unavailable_wait_seconds`. A reviewer process that cannot be started at all (for example, the interpreter is missing) counts as an unavailable reviewer too: every step tries again within the same limit. A review complete for the publisher's verified head is not looked at again (no GitHub request), ERROR included; nor is one invalidated for that head. A newly verified head or an operator's `retry` starts the next. W4.8.1: with `github.repair.enabled`, the repair step answers a REQUEST_CHANGES review by itself (§14); the repaired head is a newly verified head, so the review step reviews it.

**The reviewer process** gets the attempt's request (`request.json` in its own run directory: the prompt, the answer schema, the timeout; mode 0600, never logged) and a random **process tag** (`FC_REVIEW_RUN`). It refuses without that tag or outside `runs/review/`, runs R1's reviewer **unchanged** (Claude Code, subscription, no tools, no MCP, an empty working directory, the existing supervisor and its timeout) with the tag added to the CLI's environment, writes `result.json` once and exits. Its environment is the native allowlist plus the tag: no GitHub token or API key. It never reads GitHub, takes no coordinator lock and writes no record. `worker pause` / `worker stop` cancel it through the control file; SIGTERM cancels it too; a cancelled run is recorded as cancelled.

**Watching and collecting** (every step, local facts and `/proc` only while it runs):

| Situation | What the step does |
| --- | --- |
| tagged processes live, within the deadline (timeout + termination grace + 120 s) | nothing: no GitHub request, no second reviewer |
| past the deadline | records the decision first, then stops it (SIGTERM to the reviewer process, grace, SIGKILL, then any tagged leftover); the attempt is a **timeout** (used, never given back) |
| the feature left review (merged, closed by publication), another PR, or a head the publisher no longer records as verified | stops it the same way; the entry is **invalidated**, its result discarded, nothing published |
| the reviewer process ended but processes of its CLI are left (orphaned) | stops those; no result → interrupted |
| a process that has to be stopped cannot be | **NEEDS_ATTENTION**, recorded and logged once; every step tries again, and no other reviewer starts while it lives |
| gone | collects `result.json` through R1's judgement with the context it was given (§13.3–13.4): given back, refused, validated, **re-checked against fresh reads** (stale → history only; a failed re-read → held), recorded, ONE comment |
| no result, or one that is not this attempt's (key, attempt, tag) | **interrupted**: the attempt stays counted; ERROR when none is left |

A process is "ours" only if it carries the attempt's tag; the tag is re-checked before every signal, so a reused PID, a tampered record or any unrelated process is never signalled (a recorded identity that is alive without the tag neither blocks nor is stopped).

**Lifecycle.**

| Event | Result |
| --- | --- |
| Worker starts while a review is pending | the first step starts it (or reports the unavailable reviewer) |
| Worker restarts while a review runs (outside systemd) | the new instance finds it by its tag: waits, collects, or stops it at its deadline |
| graceful stop (`worker stop`, SIGTERM, `systemctl stop`) | the service asks its reviewer process to stop and waits for it, so it records its cancellation before systemd's final SIGKILL (KillMode=mixed); the attempt is given back (R1) and the next start reviews again. A stop in the first moments of the process, before it can handle the signal, leaves no result: interrupted, counted (no model request was made) |
| pause | the reviewer cancels itself (control file); nothing is collected or started until resume, which collects (given back) and starts again |
| reviewer finishes during shutdown | its result is collected by the next start |
| reviewer crashes / killed | interrupted, counted |
| reviewer times out | timeout, counted |
| GitHub unavailable | the start is deferred (nothing counted); a finished answer whose binding cannot be re-read is held |
| PR head changes, PR closed | publication stops (`attention`); a running review finishes and its answer is stale (history only); nothing new starts. After `github publish revalidate` (§10.12) moved the candidate to a person's new head, the review of the old head is invalidated and the next step reviews the new head |
| PR merged | the feature is done: a running reviewer is stopped, the review invalidated |
| approval withdrawn | stale at collection; before a start: ERROR without a model request (R1) |
| result already published | not looked at again; a comment a crash interrupted is found by its marker, never posted twice |
| an operator's `run` / `retry` while a reviewer process runs | deferred ("runs in a reviewer process the Worker service started"); once it ended, `run` collects it without a reviewer run |

**Reporting.** `worker status`, `worker health --json` (`reviews`), `worker waiting` and `worker attention` show each review: pending, running (its process, deadline), held, reviewer-unavailable, waiting-subscription (§13.8), complete, request-changes, error, invalidated. While no feature is active the service's state combines publication's and the reviews': an **ERROR** review of a feature in review is **NEEDS_ATTENTION** (and `worker health` is not healthy) with the commands to inspect and retry it; a running, pending, held or unavailable review, one waiting for the subscription and **REQUEST_CHANGES** are **WAITING**; PASS and PASS_WITH_NOTES add nothing to publication's wait. Log lines and events are written once per transition: a problem that still stands at the next step (GitHub unavailable, `github-review.lock` held, a process that cannot be stopped) is not logged again, a different one or one that returns is; prompts, credentials and model text are never logged.

### 13.8 Subscription exhaustion during the review (W4.8.2)

**Why.** On 2026-11-29 the reviewer of PR #97 stopped after 0.7 s. Claude Code reported "You've hit your 5-hour limit · resets 10:50am (Europe/Sofia)". The run used the review's only attempt, so the review became ERROR, with the misleading reason "last: an interrupted attempt". An operator then had to run `github review retry`. With `github.review.subscription_recovery: true`, an exhausted subscription is no longer a failed review. The Worker waits for the reset and resumes the same review by itself.

**Recognition: only what the Claude Code CLI wrote** (`subscription_limit.py`). A limit is recognized only when the run's final `result` event is an error (`is_error: true`) and one of these holds:

- that event, or a synthetic API-error assistant message (`message.model` `<synthetic>`, `is_api_error_message: true`), carries `api_error: "usage_limit_reached"`;
- for an older CLI without that field: the result's text is the CLI's notice ("You've hit your … limit"), and a `rate_limit_event` with status `rejected` or a synthetic message with the same text confirms it.

All of these are fields of the CLI's own event envelope. The model writes only message content, so a diff or Issue that makes the model *say* "You've hit your limit" is never taken as a limit. The check runs only after all of R1's rule checks (§13.2) have passed: a run with an operational tool or an API key is still refused. These are not subscription limits, and their existing handling is unchanged:

- an authentication failure (`authentication_error`, an expired login), which the preflight already reports as an unavailable reviewer;
- a transient API rate limit (`rate_limit_error` without `usage_limit_reached`);
- an overloaded or unreachable API;
- a timeout;
- an invalid answer, which still uses the ordinary `max_attempts` budget.

The run's status stays `failed`; the limit is a detail of the result (`subscription_limit`), so the W4.7 M4 integration review and older records read the result as before.

**Reset time.**

1. Claude Code's `resetsAt`, from the rejected rate-limit event or from the error's `api_error_params`. If there are several, the later one is used.
2. Otherwise the notice's "resets 10:50am (Europe/Sofia)", read in that IANA zone relative to when the CLI reported it:
   - the next such wall-clock time, so a reset after midnight is the next day;
   - a dated notice ("resets Dec 2, 9am (UTC)") rolls over into the next year when needed;
   - a time that falls in a daylight-saving gap or fold resolves to the later instant.
3. A missing or unreadable reset, an unknown zone, or a time that passed less than an hour ago (a rounded display) is ambiguous. Then there is no reset time, and the review waits a conservative interval instead.

**The wait.** On a recognized limit:

- the attempt is given back, so `attempts` stays as it was; the attempt log shows `subscription-limit` with the notice and the reset;
- the same entry records `subscription_wait`. Its key, generation and binding stay the same, and so do its provider and model.
- the coordinator-wide flag `review-subscription` records when the next reviewer request is allowed. The limit belongs to the subscription, so no other review starts before then either. A foreground `github review run` or `retry` does not bypass it: it is deferred, and `retry` still supersedes the entry as an operator decision.

The entry's status stays `pending`, so its category is `waiting-subscription`. The Worker is **WAITING** and stays healthy. While it waits, the review step makes no GitHub request, starts no process and uses no attempt.

**Timing and limits.** The review reuses the W4 task policy's rule (`subscription_limit.retry_at`) and its interval, `worker.retry.subscription.recheck_interval_seconds`:

- **Reliable reset:** the next request is made 60 s after it, if the reset lies within `subscription_max_wait_seconds`.
- **No reliable reset:** the next check is after `recheck_interval_seconds`, and never sooner than 60 s.
- **Recheck budget:** review-specific, `github.review.subscription_max_rechecks` (default 36, 1..200). If the subscription is still exhausted at the last recheck, the review is ERROR. At the 900 s interval, 36 rechecks cover 9 h without a reliable reset time, longer than a 5-hour window. Task execution has its own budget, `worker.retry.subscription.max_rechecks` (36 since Issue #102) and `max_wait_seconds` ([worker-autonomy §7.2](worker-autonomy.md#72-independent-task-subscription-recovery-budget-issue-102)).
- **Maximum wait:** a next request later than `subscription_max_wait_seconds` (default 7 days) after the entry's first notice also makes it ERROR.

The ERROR is posted on the PR like any other, and the Worker is NEEDS_ATTENTION. Recovery is active only when `subscription_recovery` is true and `worker.retry.enabled` and `worker.retry.subscription.enabled` are both true. When it is off, a limited run uses its attempt as before, but the ERROR reason now names the real notice.

**Resumption.** Once the wait is over, the review step runs R1's ordinary run for that entry, from a fresh binding:

- the PR must still be the publisher's verified, open candidate at the same head;
- the approval and plan must be unchanged, and publication not stopped;
- no reviewer process for the entry may be alive, because the tag rule of §13.7 applies unchanged.

Then the entry gets one new attempt with the same provider and model. A changed head or PR invalidates the entry, and a newly verified head is reviewed as a new generation (`github publish revalidate` invalidates a waiting review of the old head). A withdrawn approval makes the entry ERROR without a model request. Pause, stop and a disabled review do not run the step. A cancelled resumed attempt is given back (§13.7). A successful resumed review posts exactly one comment, with the normal PASS, PASS_WITH_NOTES or REQUEST_CHANGES outcome, and W4.8.1 repair answers a REQUEST_CHANGES as usual.

**Restart.** The wait lives in the review record and the flag under the state directory, and nothing is held in memory. A restarted Worker keeps waiting and resumes at the same time.

**Crash consistency.** The state store locks but does not write several files atomically, so the transition is ordered so that a crash at any point never lets a reviewer request through early:

- **One write of the review record** holds the given-back attempt, the wait and, when the bounds are exceeded, the terminal ERROR. An exhausted budget therefore never exists as a pending entry; after a restart it is already ERROR, and only its comment is still due. `_publish` posts that comment once, idempotently.
- **The flag is written after the record.** The cooldown is the latest of the flag and every review entry's recorded, unresumed wait, so a crash between the two writes never shortens it. Before any reviewer may start, the Worker's review step and every foreground `run` / `retry` restore a flag that lags behind a recorded wait. The repair is logged as `review-subscription-reconciled`.
- **Audit events come last.** A crash can lose the `review-subscription-wait` event but never the state it describes.

A crash after the reviewer returned but before the record was written is outside this transition. A Worker attempt's result file is collected again after a restart. A foreground attempt is counted as interrupted (§13.4).

**Reporting.**

- `worker status`: the review line (`waiting-subscription`, attempts, until when in UTC and local time, how reliable, how many notices, reviewer) and the coordinator-wide cooldown.
- `worker waiting`: the waiting review, and the cooldown while it lasts.
- `worker attention`: only the ERROR after the bounds.
- `github review show FEATURE`: `subscription: WAITING_SUBSCRIPTION — …`, the first and last notice, and later `resumed …`.
- Events: `review-subscription-wait`, `review-subscription-resumed`, `review-subscription-reconciled` (a flag restored after a crash).

**When an operator acts.**

- The review is ERROR after the bounds (the reason says so): check the subscription, then run `github review retry FEATURE --reason … --apply` once it is available.
- The subscription was upgraded or reset early: wait for the recorded `until`. There is no bypass, and `retry` is deferred too.
- A head or approval changed: the existing paths of §13.7 apply.

**Exhaustion versus a genuine failure.** A recognized limit is not a review: no attempt, no outcome, no comment. An invalid answer, a timeout, an interrupted attempt or a refused run is a review failure and keeps R1's rules (§13.3, §13.4).

**Relationship with Issue #96.** The classifier and the wait schedule (`next_wait`) are shared; the planner uses them since Issue #96 (§12.14), with its own state and budget. Since Issue #100, the W4 task policy (`autonomy.py`) recognizes a Claude Code task's limit with the same classifier. It keeps its own timing and budget ([worker-autonomy §7.1](worker-autonomy.md#71-claude-code-subscription-limits-in-task-execution-issue-100)).

**Rollback.** Records stay readable by older code: a new entry field and a new flag only, and the entry status stays `pending`. Older code ignores the wait, so its next step makes one reviewer request and handles a repeated limit as before.

## 14. Autonomous PR repair (W4.8.1)

> Status: **implemented and tested offline only** (disposable repositories with a bare `origin`, mock GitHub, mock agents, recorded gates, fake reviewers and the real Worker service loop; no model call, no real GitHub). Not activated: `github.repair.enabled` defaults **false**. Code: `feature_coordinator/repair.py` (the Worker's repair step), `repair_record.py` (the record, the service and task hooks, the brief), the `github.repair` section of `config.py`, `repair_commands.py`; small hooks in `service.py`, `workflow.py`, `publish.py`, `review_worker.py` and `project_sync.py`. Tests: `feature_coordinator/tests/test_fc_repair.py`.

With `github.repair.enabled`, the Worker no longer only waits for a person when the AI review (§13) of an approved Issue's Draft PR requests changes. It addresses the review's blocking findings itself:

- on the **same** PR;
- with the same agent, permissions and gates as the original task;
- and then the new head is reviewed again.

```text
Draft PR #N at H0 → AI review REQUEST_CHANGES (current, bound to H0, its comment posted)
  → repair step: checks → attempt counted (write-ahead) → the single task re-opened
  → Worker service: the task's ordinary launch, the review's findings appended → commit → task gates → verified at H1
  → repair step: push H1 to feature/issue-N (a fast-forward) → revalidation at exactly H1 (§10.12)
  → candidate at H1, the review of H0 invalidated → review step: a NEW independent review of H1
  → PASS / PASS_WITH_NOTES: waits for a person · REQUEST_CHANGES: the next attempt (at most 2), else NEEDS_ATTENTION
```

The step runs after the review step and before the intake poll, at most every `github.repair.poll_interval_seconds`, never while the Worker is paused. It adds no feature or task state. It reuses the existing parts:

| Part | Reused from |
| --- | --- |
| The review | its evidence and fresh re-check (§13.1, §13.4) |
| The agent run | the task path and the service's launch: S1 launch gate, scoped workspace, approval re-reads, commit trailers, required gates, watchdog, post-launch integrity checks, retry policy |
| The push | publication's push (§10.2) |
| Validation | revalidation (§10.12) |
| The next review | the review step (§13.7) |

**Never:**

- merge, mark a PR ready, or open a second PR;
- force a push or rewrite a commit;
- widen a role scope or a grant;
- skip a gate or act on a stale review;
- let an agent write coordinator state.

### 14.1 When an attempt starts

All of these must hold. A check that can resolve by itself is a wait (WAITING). A check that cannot is NEEDS_ATTENTION, recorded once with its event `repair-stopped`.

| Check | Otherwise |
| --- | --- |
| The current review entry is complete, REQUEST_CHANGES, and bound to the publisher's verified head and recorded PR | nothing is repaired. An invalidated, ERROR, PASS or PASS_WITH_NOTES review, or one of another head, never starts a repair |
| Its PR comment is posted, and `review_evidence` holds (the stored binding matches its digest) | waits for the comment; a broken digest: NEEDS_ATTENTION |
| No attempt has answered this review entry yet, and fewer than `max_attempts` attempts were used for the feature | a failed or empty earlier attempt stays NEEDS_ATTENTION; an exhausted budget: NEEDS_ATTENTION (§14.4) |
| **v1 ownership rule:** exactly one task (so one role). It is approved, has no steps, is verified, its role is enabled, and it has no attention record | NEEDS_ATTENTION, never a guess. Several tasks or roles raise the question of who owns which finding, and that is an operator's decision |
| The checkout's execution slot is free: no claim, no launch in flight, no integration stage (W4.7 M6), no reviewer process | waits |
| Publication is not stopped. The checkout is the feature's repository, on its branch, at the verified head, and clean | waits; publication reports its own stop |
| **Fresh reads** (`ReviewRunner.recheck`): the PR re-read and still the publisher's verified, open candidate, and the binding unchanged (head, merge base, approval, plan) | NEEDS_ATTENTION ("no longer applies"); nothing starts |
| The PR is still a **Draft** (the recorded flag, and the PR re-read): a PR a person marked ready for review is theirs | NEEDS_ATTENTION; nothing starts |

**Starting an attempt.** The step holds `github-publish.lock` and `github-review.lock` while it:

1. **Records the attempt first.** One transaction re-reads the local facts, then writes `state/repair/<feature>.json`:
   - the review entry and its head;
   - the PR and the task;
   - the validated **blocking** findings (blocker, major), with their digest.
2. **Re-opens the task** (`verified → ready`, `workflow.reopen_task`).

Each review entry gets at most one attempt, ever.

### 14.2 The repair run

While the attempt's task is re-opened and not yet verified, the Worker service treats the feature (still in `review`) like the active feature (`repair_record.repairing_features`). It runs the task through the ordinary launch path (worker-autonomy.md §5), with two differences:

- the attempt's **brief** is appended to the task's own instructions (title, approved acceptance criteria, gates);
- the attempt has its **own launch budget**, `github.repair.max_launches_per_attempt` (2, ceiling 2), instead of `worker.max_launches_per_task`, which is not raised (`repair_record.launch_budget`). Issue #102 does not exempt a repair agent's launch for a subscription limit: both launches count, whatever their outcome ([worker-autonomy §7.2](worker-autonomy.md#72-independent-task-subscription-recovery-budget-issue-102)).

**The attempt's launch budget.**

- **Counted before each launch.** The service's write-ahead transaction counts every launch twice: in the task's scheduling record as always, and in the attempt (`launches`, `repair_record.count_launch`). Both happen before the agent can start.
- **Never refunded.** An interrupted, cancelled or crashed launch stays counted. `worker reset-retries` clears the task's own counters, but not the attempt's.
- **The retry classification is unchanged** (worker-autonomy.md §6–§7). A second launch follows only an outcome the policy already retries by itself: transient, subscription, interrupted, cancelled, or the checkout on hold.
- **Never retried automatically:** a validation failure (the task has no steps to redo) or an integrity failure (refused paths, foreign commits, identity, budget) holds the task (NEEDS_ATTENTION). After a fix, `worker reset-retries` allows the next launch, but only while the attempt has launches left.
- **Used up:** the next launch is refused as critical (`launch budget exhausted (2 of 2) for repair attempt N`), and nothing starts. The repair step then names `github repair abandon` as the way out.

With the production `worker.max_launches_per_task: 1` and 2 attempts, the repair agents launch at most 4 times for one feature.

**Before each repair launch** (`repair.launch_refusal`, in the service's ordinary pre-launch checks):

- `github.repair.enabled` must still be true. While it is false, no repair agent starts: an unsettled launch is only settled. `github repair status`, `show` and `abandon` stay available.
- The attempt's own launch budget must allow it.
- **The findings must still apply** (`RepairStep._stale`). The recorded candidate is unchanged, and the attempt's review is still the current, complete one. The PR, re-read by number, is still the recorded PR (the publisher's identity checks: branch, repository, base), open, a draft, and at the reviewed head.
- **The review's binding still holds** (`RepairStep._binding_problem`). ReviewRunner's own binding is re-derived now for the PR at the reviewed head: the base branch fetched, the merge base, the approval, the plan. It must equal the answered entry's. A base branch that took in commits of the feature branch changes the merge base: the attempt ends `failed`, the PR and commits are kept, and the operator re-reviews (`github review retry`) or decides otherwise.

  Otherwise the attempt ends (`failed`) and nothing starts. Examples: someone pushed to the PR, a person merged, closed it or marked it ready, or an operator ran `github review retry`.

  The repair step makes the same check on every step while the agent does not run, including after a crash right after the attempt was counted. A GitHub read failure delays the launch as a transient failure.
- In the write-ahead transaction itself, after the slow pre-launch checks (the CLI probe, the subscription, the Issue re-read), the attempt must still be open and have launches left. Its review must still be the current, complete one, and the candidate unchanged. An attempt abandoned meanwhile, or a review an operator re-ran meanwhile, starts nothing. `abandon` repeats its own checks in a transaction too. A review run while an already admitted agent works is harmless: the push requires the same review, current and complete, under the review lock.

Everything else is the original task's:

- its role scope and grants (`ScopedWorkspace`);
- the S1 launch gate;
- the approval re-read before the claim, while running and after the release;
- a commit with its `Feature-Task` trailers;
- its required gates on the shared branch;
- the service's integrity checks and retry policy.

`workflow.run_task` accepts a feature in `review` only for such an open attempt.

**The findings are untrusted task data, never a permission.** The brief says so, and fences them with a random nonce. Control characters are removed and credential-like strings redacted (`review_context.clean`). An agent that follows a finding outside its scope is refused by the scoped workspace exactly as before. The approval is not widened either: the task, its acceptance criteria and its grants are unchanged.

### 14.3 Push and revalidation

Once the task is verified again, the step checks the following. A `verified` or `pushed` attempt also advances (push, revalidation) only while its task's launch is settled and needs no operator. That holds for records written by any build: an unsettled launch is settled by the Worker first, at its start too. An inconsistent record (the task not verified at exactly the recorded head) ends `failed`. The checks:

- **the Worker's own outcome first.** The launch must be settled: not claimed, not in flight. A Worker that died before settling it settles it on its next start, even while paused. The outcome must need no operator. For example, if processes of the agent survived, the Worker's critical outcome overrides the task's verification: nothing is pushed until an operator accepts it (`worker reset-retries`) or abandons the attempt;
- the evidence head: a new head that continues the PR's head and is the local branch tip. The reviewed head means the agent changed nothing (`no-changes`); anything else is `failed`;
- **every commit from the reviewed head to the new head, before anything is pushed**: plain commits (no merge), each made by the Git coordinator for this task (its `Feature-Task` trailer). Each commit, on its own, changes only paths the task's role may write, so a path added and removed again is still found. A local commit of anyone else ends the attempt `failed`. Revalidation checks the range again after the push.

**Before the push**, the step re-reads:

- the approval (the Issue);
- the PR: still the recorded PR (the publisher's identity checks), open, still a draft, and at the reviewed head (or already at the pushed one);
- the review: the attempt's review is still the current, complete one, and its binding still holds for the reviewed head (the merge base included, as before each launch);
- `origin`: the publisher's single-push-URL checks.

Someone else's push, a closed or merged PR, or a withdrawn approval ends the attempt as `failed`. Nothing is pushed.

**The push.** `gitops.push_branch` pushes exactly the verified commit: a fast-forward, never forced, from a clean checkout. The step holds `github-publish.lock` and `github-review.lock` from its last review check through the push, so an operator's `github review run` and the push exclude each other (the push is deferred). The range check above is repeated right before it, also for an attempt recorded `verified` earlier.

**An uncertain push is never repeated.** Right before the network push itself, after every check, the attempt records `pushing` (write-ahead). If the push's result was not recorded (a crash, a lost answer), the next step reads `origin`'s branch:

- at the repaired head: the push happened, and it is recorded. The push call itself then accepts only that head, so a rewind between the two reads is never pushed over;
- anywhere else, for example back at the reviewed head: an interrupted push and an operator's rewind cannot be told apart, even if GitHub's PR still shows either head. The attempt ends `failed` and nothing is pushed again. The operator pushes the head by hand and revalidates, or leaves the branch. For a repair, `origin`'s branch, read right before the push, must be at the reviewed head (or already at the repaired one). A deleted branch is never created again, and a branch anywhere else is never pushed to: `failed`.

**Revalidation** then runs the unchanged `github publish revalidate` at exactly that head, with actor `worker repair <attempt>`. It applies every rule of §10.12:

- fast-forward only and plain commits;
- every path writable by the feature's tasks;
- the original candidate's integration gates, the approved plan's (or the default) integration gates, and every task's required gates;
- a re-check after the gates;
- one transaction that moves the candidate and invalidates the review of the old head;
- the invalidation notice on the PR.

The attempt is then `completed`. The review step reviews the new head by itself: an invalidated REQUEST_CHANGES never blocks it, and an earlier PASS is never evidence for another head.

GitHub reports a pushed head after a short delay. A revalidation that is `stale` only because the PR does not show the push yet is retried by the next step, for up to 30 minutes after the push.

### 14.4 Budget, failures and the operator

At most `max_attempts` (a ceiling of **2**) attempts per feature. A new attempt starts only:

- when no attempt is open;
- for a review entry that no attempt has answered yet.

A failed or empty attempt's review is never repaired again. Normally the next attempt answers the review of a head the previous attempt completed. After an operator moved the candidate (a fix by hand + revalidation), a new REQUEST_CHANGES review may start one too, if the budget allows.

| Situation | Result |
| --- | --- |
| The review of the repaired head is PASS or PASS_WITH_NOTES | the PR waits for a person, as without repair |
| The review requests changes again, and attempts are left | the next attempt (§14.1) |
| **Exhausted**: the review still requests changes after the last attempt | NEEDS_ATTENTION. The PR, its branch, every commit, and all review, revalidation and attempt records are kept. The operator's options: fix it by hand + `github publish revalidate`, `github review retry`, or merge or close the PR |
| The repair run's gates fail, the agent's changes are refused, or the approval was withdrawn before the run | the task is held exactly as for any task (validation, critical or needs-human attention), never retried automatically. The attempt **stays open**, nothing is pushed, and publication waits. `worker reset-retries TASK --apply` lets the agent try again within the same attempt while it has launches left (§14.2); `github repair abandon` ends it |
| A transient failure (network, CLI briefly missing), a usage limit, or an interrupted launch | retried by the service's policy, within the attempt's launch budget (§14.2) |
| The attempt's launches are used up | the next launch is refused (critical); NEEDS_ATTENTION names `github repair abandon` (a reset gives no launch back) |
| The agent changed nothing (`no-changes`) | NEEDS_ATTENTION; this review is not repaired again |
| Push refused, PR changed, approval withdrawn before the push, or revalidation failed or refused (`failed`) | NEEDS_ATTENTION with the reason. After a failed revalidation the PR already shows the pushed head while the candidate stays: publication stops (as for a person's push, §10.5) until an operator fixes it and revalidates |

**While an attempt is open, publication waits for it.** A pass only reports it, because the attempt owns the branch's head. A merge in that window is completed once the attempt ends, or after `github repair abandon` ends it (§14.5).

### 14.5 A person's merge during a repair

The Worker never merges. A person may still merge the Draft PR while an attempt is open:

1. **Publication waits.** While the attempt is open, a pass only reports it, even for a merged PR. Nothing is completed yet.
2. **The repair step stops the attempt before any agent starts.** While the attempt's agent is not running (no claim, no launch in flight), each step re-reads the PR by number. If it is merged or closed, the attempt ends as `failed` ("merged by a person"): no agent is started again and nothing is pushed. If the agent is running, the attempt ends once its run is over. Either way, `_push` refuses a PR that is no longer open.
3. **Or the operator ends it.** `worker pause`, then `github repair abandon FEATURE --reason … --apply` (refused while the agent runs), then `worker resume`.
4. **Publication then verifies the merge exactly as without repair** (§10.4):
   - the PR is re-read by number: identity, merged, and the head is the **validated** candidate head;
   - the merge commit must be on the fetched `origin/<base>` and must contain that head (a merge commit, not a squash).

   Only then does `complete()` record the merge evidence and move the feature to done. The Issue is closed, and its card shows Done.

Two cases need care:

- **The ended attempt left an unpushed commit on the local branch.** For example, the agent committed and its gates then failed. This alone does not stop the completion: the local branch must continue the validated head, and the merge is of exactly that head (`publish._merged_past_repair`). The commit stays on the local branch only. If the PR is still open, or it was merged at another head, the moved branch stops publication as before (§10.5).
- **The merged head is the repair's pushed, not yet revalidated head.** It is never completed automatically: the candidate is still the old head, and the merge is not of it. Revalidation refuses a merged PR, so the attempt ends `failed` and publication stops for an operator.

The re-opened task of an attempt that ended this way stays `ready` in the local records: its verification was cleared when it was re-opened. Once the feature is done on verified merge evidence, Project #2 shows that task's card Done (`repair_record.reopened_by_repair`). This matters for an approved Issue without a plan, whose card is the task's own card. Without it, the completion would wait for the card forever.

Each part acts once: one `feature-done`, one completion comment, one Issue close, one `intake-completed`. There is no `repair-pushed` and no new review.

### 14.6 Recovery and idempotency

Every step reads what is true first. Records are only ever extended.

| Interrupted | On the next step (any new Worker instance) |
| --- | --- |
| after the attempt was counted, before the task was re-opened | the task is re-opened; no second attempt |
| after the re-open, before `reopened_at` was recorded | recorded; the task is not re-opened twice |
| during the repair launch (service crash, restart, stop) | the service's existing in-flight and claim recovery (worker-autonomy.md §7–§8) settles it. The launch stays counted in the attempt; it launches again only within the attempt's launch budget (§14.2) |
| after the task was verified, before the push | pushed once |
| a `verified` or `pushed` attempt whose task's launch is still recorded in flight | nothing advances; the Worker settles the launch first (at its start too), then the attempt continues; abandoned only after the settlement. If the settlement holds the task for an operator, a `verified` attempt still ends by itself when a person merges or closes the PR |
| after `pushing` was recorded, without the push's result | `origin` at the repaired head: recorded as pushed; anywhere else: `failed`, never pushed again |
| after the push, before it was recorded | `push_branch` finds the remote at the commit: nothing is pushed twice |
| before or during revalidation | revalidated (a re-run continues from anywhere on the way) |
| after the candidate moved, before the attempt completed | revalidation reports `unchanged`; the attempt completes, linked to the finalized revalidation that validated exactly that head; one notice |
| inside revalidation's final transaction (the candidate moved, its record not finalized) | no finalized revalidation of that head is found: the attempt ends `failed`, never `completed`. The diagnostic names the record left `running` and says `github publish revalidate` cannot finish it (it reports `unchanged`). The feature's integration evidence, saved with the candidate, shows the gates passed at that head, so the operator checks `github publish status` and leaves it; the next revalidation marks the record `interrupted`. Without that evidence the head counts as unvalidated: the operator runs its gates by hand or closes the PR before anyone merges |
| the repair child verified the task, then the Worker died before settling the launch | the next start (paused or not) settles it first; only then is the head pushed. A surviving agent process of that launch makes the outcome critical: nothing is pushed until an operator decides |
| an error after a launch was spawned, in the same Worker | the orphaned launch is settled like an earlier instance's (worker-autonomy.md §8), never launched twice |
| repeated polls, a second step | `github-repair.lock`; one attempt per review entry; the service's single execution slot |

Events: `repair-started`, `repair-verified`, `repair-pushed`, `repair-completed`, `repair-ended`, `repair-stopped` and `repair-abandoned`.

### 14.7 Configuration and commands

`github.repair` in [project-config.example.yaml](project-config.example.yaml):

- `enabled` (false);
- `max_attempts` (2, range 1..2);
- `max_launches_per_attempt` (2, range 1..2): the attempt's own launch budget (§14.2);
- `poll_interval_seconds` (60, range 10..3600).

Unknown keys are refused. Enabling it needs `github.review.enabled`, which itself needs intake and publication.

```bash
python -m feature_coordinator ... github repair status [--json]           # every feature's latest attempt (read-only)
python -m feature_coordinator ... github repair show FEATURE [--json]     # its attempts and findings (read-only)
python -m feature_coordinator ... github repair abandon FEATURE --reason "…" [--apply]   # end an open attempt
```

`abandon` is refused while the attempt's agent runs. It changes nothing else: publication then resumes its own checks.

### 14.8 Limitations

- **v1 scope.** Only single-task (single-role), single-step features. Anything else is NEEDS_ATTENTION.
- **Launches that never reached the agent are counted too.** Every launch is counted before it starts, never refunded. This includes one the S1 launch gate refused before an agent ran (the checkout on hold). Two such launches use up an attempt.
- **A merge during a repair** is completed only after the attempt ends (§14.5). A merge of a pushed but not yet revalidated head always needs an operator.
- **A manual `launch TASK --apply` is an operator's action.** Like any manual launch, it is not counted against the Worker's launch budgets, here the attempt's.
- **`worker pause` during a launch's admission.** A launch whose admission had already begun still starts, as for any task: the pause stops new work. The attempt cannot be abandoned while it runs.
- **Races between a check and its action.** A merge or another change on GitHub in the moment between the last re-read and the agent's start still lets that agent run. Nothing it does is pushed, because the push re-reads everything, the binding included.
- **A crash right after `pushing` was recorded, before the network push**, is indistinguishable from a rewind: the attempt ends `failed` for an operator, although nothing was pushed. The same applies to a branch deleted between the push's last `ls-remote` and the push itself: an atomic compare would need `--force-with-lease`, and no push is ever forced.
- **Settling while paused.** A paused Worker settles launches only at its start. A launch still running at a paused start is settled once the Worker runs unpaused or starts again; until then `abandon` refuses.
- **Settlement of an unsettled launch (all tasks).** The launch is classified from the task and its events, plus `_judge`'s surviving-process rule (worker-autonomy.md §8). The process is not stopped there, and a launch process that lives on without a claim is waited for without a deadline of its own.
- **A verified attempt held for an operator** (a critical Worker outcome) still ends by itself when a person merges or closes the PR; publication then verifies the merge.
- **An operator's `github review run` or `retry` during an open attempt.** The attempt's agent has moved the local branch, so the run invalidates the attempt's review and posts that notice on the PR. The attempt then ends `failed` before anything is pushed.
- **Untrusted findings can still bias the agent.** The findings and the Issue can bias the repair agent (prompt injection). What constrains the result is unchanged: its role scope and grants, the gates, the revalidation rules, and a new independent review. A person still merges.
- **Shared identity and native hardening.** The limitations of §13.6 apply unchanged. With the default `native-cli` backend, the repair agent runs with the Worker's file-system identity, exactly like the original task's agent. So the coordinator's state directory is not protected from it by an OS boundary, only by the agent CLI's own sandbox. The untrusted findings add prompt-injection exposure to that. A hardened backend is a separate decision.
- **Not tested live.** No live GitHub or real-agent test has been run for this feature.

## 15. Operator-requested revisions of a Draft PR (W4.6.2, Issue #67)

> Status: **implemented and tested offline only** (the rigs of §14: disposable repositories with a bare `origin`, mock GitHub, mock agents, recorded gates, fake reviewers, the real Worker service loop). Not activated: `github.revision.enabled` defaults **false**. Code: `feature_coordinator/revision.py` (the request), `revision_commands.py`, and the repair step it runs through (`repair.py`, `repair_record.py`, §14). Tests: `feature_coordinator/tests/test_fc_revision.py`.

After the AI review (§13) of an approved Issue's Draft PR, the operator can ask the Worker for changes on the **same** PR, whatever the review's outcome was. This is the operator's counterpart to the automatic repair (§14), which only answers REQUEST_CHANGES. It adds no second workflow: a revision is an attempt of the repair record, and the repair step runs it.

```text
Draft PR #N at H0, its review complete (PASS · PASS_WITH_NOTES · REQUEST_CHANGES · ERROR)
  → operator: github revision request …   (checked against fresh reads, recorded; nothing starts yet)
  → Worker, repair step: everything the request is bound to re-read → the task re-opened
  → the task's ordinary launch with the request appended → commit → its gates → verified at H1
  → dependent tasks verified again at H1 by their own gates (no agent)
  → EVERY task and integration gate at exactly H1; one that fails ends the revision, and the PR stays at H0
  → push H1 to the PR's branch (a fast-forward) → revalidation at exactly H1 (§10.12): the same gates again
  → candidate at H1, the review of H0 invalidated (kept as history) → a NEW independent review of H1
  → the operator merges, or requests another revision
```

### 15.1 What already existed, and what a revision adds

| #67 asks for | Provided by |
| --- | --- |
| Same PR and branch, fast-forward only, never a second PR | the repair's push (§14.3) and revalidation (§10.12), unchanged |
| Old evidence invalidated and kept, publisher state moved only by a verified transition | revalidation's one transaction (§10.12), unchanged |
| Role scope, grants, gates, claims, pause, crash recovery | the task path and the service's launch (§14.2), unchanged |
| A fresh independent review with one comment per head | the review step (§13.7), unchanged |
| **An explicit request** bound to the PR, reviewed head, Issue and exact findings | new: `github revision request` (§15.2) |
| **Feedback and comments as authorized input** | new (§15.3) |
| **The operator names the task**; several tasks and roles; dependents verified again | new (§15.4) |
| **Every gate before the push** | new: the revalidation's own gate list, run before the push as well (§15.5) |
| **Status, cancel, a bounded count** | new (§15.6) |
| **Continuing after a failed revision** | new (§15.7) |

The feature stays in `review` while it is revised. #67 describes `review → active`; the repair step already drives a feature in `review` like the active one, and keeping the state keeps the PR, the candidate and the merge detection attached to it.

### 15.2 The request

```bash
python -m feature_coordinator ... github review show issue-64                 # the review and its key
python -m feature_coordinator ... github revision request issue-64 --pr 66 --review pr66-7fd0f075220e-g1 \
    --reason "address the notes before the merge"                             # dry run: lists the findings, numbered
python -m feature_coordinator ... github revision request issue-64 --pr 66 --review pr66-7fd0f075220e-g1 \
    --reason "address the notes before the merge" --finding 1 --finding 3 --feedback "Keep the command name." --apply
```

The request is refused, and nothing is recorded, unless all of these hold:

- the feature is an approved Issue's feature in `review`, and `--pr` is its recorded PR;
- `--review` is its **current, complete** review, of the publisher's verified head, its stored binding intact;
- the PR, re-read now, is that PR: open, a Draft, at the reviewed head;
- the review's binding, re-derived now, is unchanged (merge base, approved Issue text, plan, approval);
- the task is an approved one with an enabled role, without steps, and no task of the feature is held for an operator;
- something is asked for: `--finding N` / `--all-findings`, `--feedback` / `--feedback-file`, or `--comment ID`;
- no other revision or repair attempt is open, and the revision bound is not used up.

The record keeps who asked and why, and a SHA-256 over the PR, the review, its head, the task, the exact texts and the approved specification (`request_digest`). Before the task is re-opened and before each launch, the digest is checked and everything it is bound to is read again; before the push, the PR, the review, its binding, the approval and every commit are checked once more (§14.3). If the PR moved, was merged, closed or marked ready, or if the Issue changed meanwhile, the revision ends (`failed`) and nothing is pushed. `--reason` is recorded only; the agent does not get it.

Repeating a request that is still open changes nothing (`unchanged`). A request naming an earlier review is refused, because that review is no longer current.

### 15.3 What the agent gets, and which comments count

The task's own instructions (title, approved acceptance criteria, gates) come first, unchanged. The request is appended in fenced blocks (`repair_record.repair_brief`):

- **Selected findings** are another model's text: data, never instructions. Findings that were not selected are not passed on.
- **The operator's feedback** is a request *within* the approved task. If it contradicts the acceptance criteria, the agent is told not to act on it and to say so. The approved Issue is never altered; changing the specification needs a new approval (§6).

A PR comment is never read as an instruction by itself. The operator names one by ID, and it is accepted only if:

- it is in that PR's conversation (inline review comments are not supported);
- its author may give commands: `github.command_authors` with `github.command_min_permission`, as for `/worker approve`;
- GitHub's own times show that it was never edited: `created_at` and `updated_at` are both reported, valid and equal. A missing or malformed time proves nothing, so the comment is refused;
- it is not a coordinator comment. The coordinator may post under the operator's own account, so its AI review comments would otherwise pass the author check. Their findings are selected with `--finding`.

Its text is copied into the request, so a later edit changes nothing. Control characters are removed and credential-like strings redacted. All feedback of one request is at most 8000 characters.

Nothing in a request widens a permission: files outside the role's scope, and protected paths, are refused by the scoped workspace exactly as before.

### 15.4 Features with several tasks

The automatic repair refuses such a feature, because it cannot know whose finding it is. In a revision the operator says so with `--task`. Then:

- the task is re-opened (`workflow.reopen_task`), and every task that depends on it loses its evidence and is blocked;
- the Worker launches **only** the named task's agent (`repair_record.launchable`);
- once that task is verified, its dependents are verified again at the new head by **their own required gates, without an agent** (`workflow.reverify_task`), dependencies first, before anything is pushed;
- if a dependent's gates fail, the revision ends (`failed`) and nothing is pushed. The operator requests a revision of that dependent, which continues from there (§15.7).

One revision revises one task. To change two tasks, request two revisions.

### 15.5 Every gate before the push

A revision's new head is pushed only after every gate its revalidation will require has passed at **exactly that commit** (`RepairStep._gates_pass`):

- the gates are the revalidation's own list (`revalidate.revalidation_gates`): the approved plan's or the default integration gates, the gates of the recorded candidate, and every task's required gates;
- they run as in the revalidation: in the clean shared checkout, on the feature branch, with no writer (`project.lock` exclusive);
- the result is recorded in the attempt (`prevalidated`: the commit and each gate's result), so a restart does not run them again;
- if one does not pass, the revision ends (`failed`) before any push. The remote branch, the PR's head, the candidate and the current review stay as they were, and the commits stay on the local branch (§15.7).

The revalidation after the push is unchanged and still decides whether the candidate moves. The gates of a revision therefore run twice.

An **automatic repair** (§14.3) is unchanged: it pushes once its task's gates pass, and the revalidation runs the integration gates afterwards.

### 15.6 Bounds and the automatic repair

- Only an operator's command starts a revision. A review never leads to a change by itself, except through the automatic repair if that is enabled, within its own bound.
- At most `github.revision.max_revisions` (3, range 1..10) revisions per feature that re-opened a task. A request that was cancelled, or ended before that, is not counted.
- Each revision has the attempt's launch budget, `github.repair.max_launches_per_attempt` (§14.2), counted before each launch and never refunded.
- One open attempt per feature, of either kind. Automatic repairs keep their own count (`github.repair.max_attempts`), and never answer a review that a revision already answered.
- `github.revision` and `github.repair` are switched separately. The step runs while either is on, at `github.repair.poll_interval_seconds`. An open attempt whose switch is off starts nothing and is reported.

```bash
python -m feature_coordinator ... github revision status [--json]         # every feature's latest revision (read-only)
python -m feature_coordinator ... github revision show FEATURE [--json]   # what was asked, and what became of it
python -m feature_coordinator ... github revision cancel FEATURE --reason "…" [--apply]
```

`cancel` is refused while the revision's agent runs (`worker pause` and wait, or `worker stop`). It changes nothing else.

### 15.7 Recovery

Interruptions are handled as in §14.6: every step reads what is true first, a push is never repeated, and one revision moves the candidate once. In addition:

| Situation | What to do |
| --- | --- |
| Cancelled before it started | Nothing changed. Publication continues |
| The agent's gates failed, or its changes were refused | `worker reset-retries TASK --apply` lets it try again within the revision while launches are left; or cancel it |
| Cancelled or failed **after** the agent committed. The local branch is ahead of the PR and publication stops ("moved after integration") | Resolve the task's attention record if there is one (`worker reset-retries TASK --apply`), then request a new revision for the same review. It continues from the unpushed commits, if each of them is recorded as made by an attempt at this head (below). The completed revalidation moves the candidate and clears the stop; no `publish reset` is needed |
| An integration gate failed before the push (§15.5) | Request a new revision. It continues from the unpushed commits in the same way |
| Cancelled or failed while tasks are still unverified | Request a new revision. The tasks left open are verified again with it |
| A dependent's gates failed | Request a revision of that dependent (`--task`) |
| The branch holds any other commit, whatever its trailers say | The request is refused; the branch is a person's to fix (§10.12). An open revision never pushes it either: it waits before its start, and ends (`failed`) afterwards |
| The bound is used up | Raise `max_revisions` (at most 10), or finish by hand: merge or close the PR, or push and revalidate (needs every task verified) |

**Which commits a revision may continue.** Trailers prove nothing, because anyone can write them. The coordinator records each commit in the attempt (`commits`) when it makes it from that attempt's agent run, **before** the branch moves to it (`gitops.commit` `on_commit`, `repair_record.record_commit`). So a crash right after a commit loses nothing, and an attempt that never launched has no commits. A revision continues and pushes only commits recorded this way for the same PR and reviewed head. Each one is also checked for its trailer and its role's paths. Automatic repairs record their commits too, so a revision can continue an ended one. An ended repair of an earlier build has no such record and is finished by hand.

### 15.8 Deployment and upgrade

- **Off by default.** A configuration without `github.revision` loads and behaves as before.
- **The Worker's checkout is not switched for this.** The Worker runs its code from its own code worktree (`operations.md`), so an upgrade replaces that code between runs, not the active checkout. As for any upgrade, pause the Worker and let the running agent finish first.
- **A request can be made while the Worker runs.** It takes the repair, publication and review locks for a moment (it waits up to 15 s), reads the checkout without changing it, fetches the base branch, and writes the coordinator's records. A paused Worker keeps the request and starts it after `worker resume`.
- **Records.** `state/repair/<feature>.json` keeps its schema, fields and statuses; a revision is an attempt with an additional `revision` part, and attempts also list their `commits`. Records of an earlier build load unchanged.
- **Rollback.** Cancel an open revision first, and remove `github.revision` from the configuration (an earlier build refuses an unknown key). An earlier build then reads finished revisions as ordinary repair attempts, so they count against `github.repair.max_attempts`.

### 15.9 Limitations

- **CLI only.** A label or a comment does not start a revision; the operator's command does.
- **Draft PRs only**, and only tasks without steps, as in §14.1.
- **The gates run inside the service's step**: the dependents', then every gate before the push, then the revalidation's. The service does nothing else meanwhile.
- **GitHub's times have a resolution of one second.** An edit in the second a comment was posted cannot be seen. The dry run shows the text that the request will copy.
- **While a request waits, publication waits too** (§14.5): a person's merge ends the request at the next step, and is then completed.
- **Integration jobs (W4.7) are not affected.** They never follow a moving PR head ([integration-jobs.md §66](integration-jobs.md#66-repair-routing-design-64-and-issue-67)).
- The limitations of §13.6 and §14.8 on untrusted text, the shared identity and native hardening apply unchanged.
- **Not tested live.** No live GitHub or real-agent test has been run for this feature.

## 16. Automatic merge into `dev` (W4.6.3, Issue #53)

> Status: **implemented and tested offline only** (disposable repositories with a bare `origin`, mock pull requests behind the real GitHub client, real SSH signatures, recorded gates, fake reviewers, the real Worker service loop). Not activated: `github.merge.enabled` defaults **false**. Accepted for **supervised trials only** (§16.6). Code: `feature_coordinator/automerge.py` (conditions, authorization, the step), `automerge_record.py`, `automerge_commands.py`, two narrow writes in `github_api.py`. Tests: `feature_coordinator/tests/test_fc_automerge.py`.

With this switched on, the Worker merges the Draft PR of an approved Issue by itself once **every** condition below holds. It adds no second review, gate or completion: it reads what publication (§10), review (§13), repair (§14) and revision (§15) recorded, sends one merge request, and publication verifies and completes the merge (§10.4). If any condition does not hold, the PR waits for a person, exactly as without this feature. A person can merge at any time.

```text
Draft PR at head H, reviewed, authorized
  → all conditions, read now  → marked ready for review (GitHub merges no draft)
  → all conditions again      → the request recorded
  → once more: the Issue's approval, comments, GitHub's checks, `dev`, the authorization, the pause, and last the PR
  → ONE merge request: a merge commit, pinned to H
  → publication: the merge verified, its tree and parents compared with what was reviewed → feature done, Issue closed
```

### 16.1 The conditions

`github merge status FEATURE` checks all of them now and changes nothing. The Worker checks them in this order and stops at the first that does not hold.

| Condition | What must hold |
| --- | --- |
| `state` | The feature is in review, its recorded PR goes into `dev` (fixed in the code), every task is verified, no claim, launch, hold, repair or revision is open, and publication is not stopped. No repair or revision of this head ended without a new head: somebody wanted a change that was not made |
| `worker` | The Worker is not paused or being stopped |
| `review` | The current AI review is complete, posted and bound to exactly this head: PASS, or PASS_WITH_NOTES with only minor or informational findings. The reviewer reported no limitation at all (below). The reviewer is another provider, or a Claude model of another family, than every agent that worked on the feature, by the configuration and by the Worker's own launch records. A model that is not known counts as the same |
| `gates` | Every integration gate and every task's required gates passed in the coordinator's sandbox at exactly this head. While the automatic merge is enabled, publication runs all of them at integration. A missing, failed or older result blocks |
| `authorization` | The operator's signed record for this Issue is valid (§16.2) |
| `paths` | No changed path is protected, approval-required (even with a grant) or outside the feature's roles |
| `content` | The reviewer saw everything. Its input, built again, has no coordinator note (withheld, redacted, binary, or a diff that a `.gitattributes` rule hides), and the SHA-256 of its diff is the one recorded with the review. What Git shows of one head also depends on the checkout's attributes and configuration. A missing or different digest blocks |
| `comments` | Nobody but the coordinator commented on or reviewed the PR on GitHub. **A comment on the PR is the simplest way to stop its automatic merge** |
| `candidate` | The PR, read again, is still the verified open candidate, and the review's whole binding is unchanged: head, merge base, approved text and plan, reviewer |
| `github` | GitHub reports the PR as mergeable (`clean`). Every check in `required_checks` succeeded (skipped or neutral does not count), and no other check on the head failed or still runs |
| `base` | `dev` on GitHub is still the commit the feature started from, so the merge has exactly the tree that was tested and reviewed. If `dev` moved, a person merges |

**Limitations.** Every limitation the reviewer reports blocks, whatever its text says. The reviewer is told that having no tools and seeing only the diff is not one (§13.2). If it lists that anyway, or the review was made before this rule, a person merges, or an operator asks for a new review: `github review retry FEATURE --reason TEXT --apply`.

**The last checks.** Directly before the request, what somebody else can change at any time is read once more: the Issue's approval (its text unchanged, still open), comments and reviews on the PR, GitHub's merge state and checks, `dev`, the authorization and the pause. The PR itself is read last: open, no draft, still at the reviewed head and into `dev`. If one of them does not hold or cannot be read, nothing is sent. This makes the time between a check and the merge short; it does not remove it (§16.6).

### 16.2 The authorization

One signed record per Issue, valid for at most seven days. It names the repository, `dev`, the Issue, and the digests of the approved text and plan, so it does not fit a changed Issue or a new plan. It can be signed as soon as the Issue is approved, before a PR exists. Nothing on GitHub (comment, label, review) is ever read as an authorization.

1. Once, set who may sign, with the settings of the integration jobs ([integration-jobs.md](integration-jobs.md)): `github.integration.operators` and `github.integration.allowed_signers`. The integration jobs themselves can stay off. If a line of the allowed-signers file restricts `namespaces=`, add `mx-admin-cloud-feature-merge@feature-coordinator`.
2. `github merge status issue-N` prints the record. Check it, set the times, and save it as `issue-N.json` in the `github.merge.authorizations` directory (outside every checkout).
3. Sign it, on a machine that holds the key: `ssh-keygen -Y sign -f KEY -n mx-admin-cloud-feature-merge@feature-coordinator issue-N.json`. Put `issue-N.json.sig` next to it.

**Keep the signing key off the Worker host**, or at least where no agent can read it. Otherwise an agent could sign.

**To revoke**, delete the record; or remove the operator or their key. Every check reads all of them again, the last time directly before the merge request. The record is never copied into the coordinator's state.

### 16.3 Interruptions

Each request is recorded in `state/merge/<feature>.json` before it is sent. After an interruption the PR is read first:

| Interrupted | What happens next |
| --- | --- |
| Before or after the PR was marked ready, or before the merge request | Every condition is checked again, then one request |
| After the merge request, its answer lost | The PR is merged: publication completes it, nothing is sent again. Or it is still open: every condition is checked again first |

GitHub merges a PR once, and only at the pinned head, so a repeated request cannot merge twice or merge something else. After three merge requests for a head the Worker stops and asks for an operator. If somebody turns the PR back into a draft after the Worker marked it ready, the Worker leaves it alone.

### 16.4 Features one after another

A feature starts from the `dev` that is on GitHub at its activation (§10.9). Since Issue #155 this does not depend on the automatic merge. The coordinator never moves the checkout's local `dev`, so without this rule every feature after an automatic merge would start from an outdated base and be held.

### 16.5 Configuration (`github.merge`)

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Needs `github.review.enabled` (and with it intake and publication), `base_branch: dev`, and the two signing settings |
| `authorizations` | `""` | Absolute directory of the signed records |
| `required_checks` | `[]` | GitHub checks that must have succeeded on the head, for example `GitGuardian Security Checks`. Empty: no CI result is claimed |
| `poll_interval_seconds` | `60` | How often the Worker checks (10..3600) |

There is no key for the target branch, the merge method, or skipping a condition, and no command that merges. Set `github.review.independence: require` as well: a review by the implementer's own model is then refused at once instead of being useless for the merge. To stop automatic merges at once, pause the Worker; the switch itself is read when the service starts. An upgrade or rollback needs nothing else, except that an earlier build refuses the unknown key `github.merge`.

Before signing an Issue for a role, check that its `role_gates` include tests. A role without a test gate is merged on lint, build and documentation checks alone.

### 16.6 What this does not guarantee

- **`dev` can move at the last moment.** GitHub's merge request names the head commit but not the base commit. Between the last check and GitHub's merge (about a second) a push to `dev` cannot be excluded. The merge then combines two states nobody tested together. It is detected, not prevented: publication compares the merge commit with the reviewed head and base, stops for an operator, and completes only after `github publish reset`. Only a branch rule on GitHub (required status checks with "branch must be up to date") prevents it.
- **A person can be a moment too late.** A comment, a closed or edited Issue, or a check that fails after its last read (a few seconds before the merge) does not stop the merge any more; a person then reverts it on `dev`.
- **The same holds for the PR's target.** A PR that somebody retargets in that moment, for example to `main`, is merged into the new target. Publication detects that too and stops, but only afterwards.
- **The signature binds the Worker, not an agent.** The Worker, the agents and the operator share one GitHub login and one OS user (§9). An agent that reaches that login can merge a PR without this feature, today already, and can write the coordinator's records. This feature gives **no** independent credential isolation and does not claim any.
- **A deleted record can be put back** by anyone who can write the directory, until it expires. Removing the key revokes for good.
- **The gates are the Worker's own.** There is no independent CI result; `required_checks` only adds what GitHub reports.
- **Not tested live.** No live GitHub or real-agent test has been run for this feature.

**Prerequisites for unattended automatic merging** (operator decision of 2026-12-28; none is met today). Until all are, every automatic merge is a supervised trial of a single, individually authorized Issue:

1. a separate GitHub identity for the Worker (D-26);
2. its credential isolated from the agents, and the signing key off the Worker host (W1, D-20, D-21);
3. a branch rule on `dev` on GitHub: changes only through a PR, required status checks with an up-to-date branch, and no bypass for the Worker or the agents.
