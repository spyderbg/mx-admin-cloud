# Unified Subscription Availability (Issue #104)

One Claude Code subscription is shared by Task Execution, the Feature Planner and the AI Review. Without this feature each component notices a usage limit on its own, waits on its own schedule, and lets the other components keep sending requests into the same exhausted subscription. With it enabled, a trusted limit observed by **any** covered component holds back covered launches of **every** component that uses the same subscription account. After the cooldown, exactly one launch (the **probe**) checks whether the subscription works again.

It is **off by default** (`worker.retry.subscription.shared: false`). Turning it on is a separate operator decision ([runbook](subscription-availability-runbook.md)).

Evidence tags follow the [docs rules](../README.md#rules-for-this-tree): **[S]** read from source, **[V]** verified by the Issue #104 test suite (fake CLIs, no model request).

Contents: [1 Architecture](#1-architecture) · [2 Identity and scope](#2-subscription-account-identity-and-scope) · [3 Trust model](#3-the-native-cli-trust-model) · [4 Configuration](#4-configuration-and-activation) · [5 Components](#5-component-integration) · [6 Cooldown and probe](#6-shared-cooldown-reset-timing-and-the-single-probe) · [7 Crash consistency](#7-generation-bound-observation-crash-consistency-and-reconciliation) · [8 Reporting](#8-worker-status-health-waiting-and-attention) · [9 Operator commands](#9-operator-commands-clear-and-rebuild) · [10 Migration and rollback](#10-migration-and-rollback) · [11 Limitations](#11-known-limitations) · [12 M4](#12-m4-integration-review-a-future-integration-stage) · [13 Module size](#13-architecture-decision-d-30-the-3000-line-module-policy)

## 1. Architecture

Two layers, both kept **[S]**:

| Layer | What it does | Where |
|---|---|---|
| **Local** (unchanged) | Each component's own recovery budget and deadline: the task's subscription window and recheck budget (Issues #100, #102), the planner's wait (Issue #96), the review's wait (W4.8.2). | `task_budget.py`, `planning_subscription.py`, `review_subscription.py` |
| **Shared** (new) | One record per state directory says, per subscription account, whether covered launches may start. | `subscription_*.py`, `component_availability.py`, `task_availability.py` |

A covered launch needs **both** layers to allow it. The shared layer never extends a local deadline and never spends a local recovery budget. A shared deferral is never a failure, a limit notice or a recheck. A request deferred **before** anything is counted (selection, write-ahead, the planning and review prechecks) uses nothing at all. A **late** deferral, at the authoritative gate right before the CLI starts, comes after the launch's write-ahead; what that launch keeps is described in §5.2 and §5.6.

Modules **[S]**:

| Module | Responsibility |
|---|---|
| `subscription_scope.py` | The verified account identity, the HMAC scope id, the protected key, activation, the preliminary identity cache |
| `subscription_availability.py` | The record's schema and the pure policy: states, admission, overlap rules |
| `subscription_ledger.py` | Every durable write: `observe`, `admit`, `start_probe`, `release`, `recover_probes`, `clear`, `complete_clears`, `rebuild` |
| `subscription_runs.py` | The durable binding of a covered run to its scope; recovery of a limit whose observation never reached the record |
| `task_availability.py` | Task Execution: the Worker's task selection, the launch write-ahead, the authoritative launch gate, the run record, the settlement |
| `component_availability.py` | Planner and AI Review: precheck, the per-run `Gate`, reconciliation, local deadlines |
| `subscription_deferrals.py` | The reporting note of what is deferred **now** (informational only, §8) |
| `subscription_report.py` | The read-only, redacted view used by `worker status/health/waiting/attention` and `worker subscription status` |
| `subscription_commands.py` | `worker subscription status | clear | rebuild` |

Durable files **[S]**: `<state>/subscription/availability.json` (the record), `<state>/subscription/scope.key` (32 random bytes, mode 0600), and new event kinds in `<state>/events.jsonl` (`subscription-initialized`, `-observed`, `-probe-reserved`, `-probe-started`, `-probe-released`, `-probe-abandoned`, `-recovered`, `-clear-requested`, `-cleared`, `-rebuilt`, `-deferred`, `-run-admitted`, `-run-settled`); the existing Issue #100 `subscription-evidence` event of a task run additionally carries the scope and observation id. The coordinator flag `flags/subscription-deferrals.json` holds the reporting note.

## 2. Subscription account identity and scope

**What identifies an account [S][V].** Before every covered model request the CLI itself is asked, with exactly that run's environment: `claude auth status --json`. A run has a scope only when all of these hold:
- `loggedIn` is true, `authMethod` is `claude.ai` and `apiProvider` is `firstParty` (the subscription; an API-key login is refused by the existing preflight anyway);
- `email` is one plain address, and `orgId` is present (an organization alone is never an identity: members of one Team organization have their own limits);
- `storedLoginOrganizationUuid`, when reported, is bound too.

Deliberately ignored: the model, `orgName`, `subscriptionType`, `planTier` (an upgraded plan is the same account), directories and `loginExpiresAt`. Anything missing or malformed means **no scope**: that run keeps local recovery only.

**HMAC protection and redaction [S][V].**
- The identity never leaves memory. It is a SHA-256 digest of the canonical fields, held only inside `SubscriptionCheck`, outside its `repr` and comparison.
- What is persisted is the **scope id**: `cc1-` plus 24 hex digits of HMAC-SHA256 under the local key `<state>/subscription/scope.key`. The key is created once under the coordinator lock, a regular file of this user, mode 0600, in a directory nobody else can write. The record keeps a fingerprint of it (`key_check`, an HMAC of a constant: it reveals neither the key nor an identity) and is written **before** the key. A key is created only while nothing durable depends on an earlier one; a missing, unreadable or different key is never regenerated automatically and fails closed (§7, §9).
- People see only the **redacted form** `claude-code #<first 8 hex digits>`. No output of any command (text or `--json`) contains an email address, organization, identity digest, full scope id, key or token **[V]**.

**Preliminary versus authoritative checks (D14) [S].** Checks that only decide whether to look further (the Worker's task selection, a planning or review precheck) may use an identity cached for 600 s. The **authoritative** boundary, right before the CLI starts, always verifies afresh with the run's own environment.

## 3. The native-cli trust model

Shared availability runs under the existing trust model of the `native-cli` backend, with native hardening on or off (operator decision, Issue #104 B3) **[S]**:
- Only coordinator processes write the record.
- An agent that runs code as the operator's OS user (for example an allowlisted `{python} -m pytest` executing tests the agent wrote) **can modify any coordinator state, this record and its key included**. The key's mode, the strict reader and the HMAC protect against accidental damage, other OS users and an identity leaking from a copied record. They do **not** isolate the state from processes of the same user.
- Native hardening or the `bwrap` backend would keep agent tools away from the state directory. That is a possible future improvement, **not** a prerequisite for activation.
- The planner and the reviewers run Claude Code without tools.

## 4. Configuration and activation

```yaml
worker:
  retry:
    enabled: true
    subscription:
      enabled: true
      shared: false        # Issue #104: true activates the shared availability
```

- `worker.retry.subscription.shared` is a strict boolean, default `false` **[S][V]**. A non-boolean value is refused by the config loader.
- It takes effect only together with `worker.retry.enabled` and `worker.retry.subscription.enabled`. Otherwise it is **inactive**, and every report says why (for example `INACTIVE — worker.retry.subscription.shared is false`).
- It does not depend on the execution backend or on native hardening.
- No other key changed. The shared layer reuses `worker.retry.subscription.recheck_interval_seconds` (900 s) for an observation without a reliable reset time.
- Fixed constants **[S]**: reset margin 60 s; a reported reset is believed up to 8 days ahead; preliminary identity cache 600 s; history 50 entries.
- While inactive: no `subscription/` directory and no key are created, nothing is recorded, the reporting note is not written, and behaviour is identical to the code before Issue #104 **[V]**.

**What is covered [S].**
- **Task Execution:** the native Claude Code runner on the subscription only. Codex, the OpenAI-compatible runner (Qwen), the `bwrap` runner (brokered API key) and in-process runners are never covered. Their tasks stay schedulable whatever a Claude Code subscription's state **[V]**.
- **Planning:** when `github.planning.provider` is a Claude Code CLI profile.
- **AI Review:** when `github.review.provider` is a Claude Code CLI profile (the Worker's asynchronous reviewer process and foreground `github review run/retry`).
- **Not covered:** the W4.7 M4 integration review (§12).

## 5. Component integration

### 5.1 Independent component recovery budgets

Unchanged **[S][V]**: each component keeps its own budget and deadline (`max_rechecks`, `max_wait_seconds`, the planner and review waits). A shared deferral never spends them and never extends them. Once a component's own deadline has passed while the shared availability still defers it, the request ends in that component's **existing** operator-attention outcome, without a model request: a task's attention, plan attention (`subscription-attention`), or a review ERROR.

### 5.2 Task Execution

1. **Selection** (every Worker cycle): a ready task whose launch would be deferred is left out. Nothing is written, re-read from GitHub or preflighted. A local, network-free refusal (its ordinary budget, a pending retry the policy no longer allows, its repair attempt's cap) is still selected, so that refusal is recorded as before. The Worker waits until the shared cooldown ends or the earliest local deadline of a deferred task.
2. **Write-ahead** (`begin_launch`): with the fresh identity of the preflight, `defer` writes nothing (no launch identity, ordinary charge, repair launch, attempt or notice); `probe` reserves the single probe in the same transaction as the write-ahead.
3. **Authoritative gate** (inside the S1 launch gate, coordinator lock held, right before the CLI starts): this run's own verified identity decides. A deferral writes `subscription-deferred` and nothing was started. An admitted run is bound durably (`subscription-run-admitted`).
4. **Record** (right after the run, in the launching process, ledger first): the run's own trusted limit becomes the observation; a successful completion is the probe's success; anything else releases the probe inconclusive.
5. **Settlement** (the service's `_apply`): the evidence is observed again idempotently; a run the launch process could not record is reconciled from its own bound CLI output, never for a critical (integrity, security), cancelled or watchdog outcome.

**Late-deferral accounting [S][V].** A deferral at the authoritative gate (step 3) comes after the write-ahead, so that launch already has its launch number (`launches` is never decremented) and its ordinary charge. Its settlement is the non-failure outcome `deferred`: no failure, no notice, no recheck, and the recovery window is untouched. The ordinary charge is exempted only when the deferral is bound to exactly that launch in flight and nothing changed: the workspace verified unchanged and no progress. So a multi-step task whose earlier step completed before a later step was deferred **keeps** the charge (Issue #102 rules; production `max_launches_per_task: 1` can then leave the task to its existing attention outcome). A repair agent's launch already counted in its repair attempt (`max_launches_per_attempt`) at the write-ahead is **never refunded** (§5.6).

### 5.3 Foreground launch and work

`launch` and `work` pass only the authoritative gate (holder `task:<task>:fg:<execution>`) **[S][V]**:
- A shared deferral before a model launch prints `DEFERRED: <task>: <reason> (no model request, no attempt used; run `work` again later)`. It does not consume `work`'s attempt budget and does not busy-loop: the command returns, and the operator runs it again later.
- A foreground run that crashes between the CLI's exit and its record is **not** reconciled by a later Worker cycle (accepted limitation, §11).

### 5.4 Planning

- At the start of each planning pass, earlier planner runs that never settled are reconciled from their own output (`reconcile`).
- An authorized request (`worker:plan`) is prechecked before anything is counted. A deferral uses no planner attempt, makes no GitHub write and no model request; the request stays pending and visible as `waiting-shared` (§8).
- The authoritative `Gate.admit` runs inside `ClaudeCodePlanner.plan`, after its fresh login check. A probe run's CLI carries `FC_RUN_TAG` (only while shared availability is active).
- A probe succeeds only when the validation accepted the output (a plan or an operator question).
- Label and authorization binding are unchanged: a withdrawn label ends the request as before.

### 5.5 AI Review

- The Worker's review step reconciles earlier reviewer runs, prechecks before any GitHub request or entry, and holds a review back as `waiting-shared` (also before its first entry exists).
- The reviewer **process** admits itself (`FC_REVIEW_RUN` tag), persists under the coordinator lock and records its trusted limit before `result.json`.
- A late deferral inside a reviewer run ends as `cancelled` with `details.shared_deferral`. Older code reads that as a given-back attempt.
- A probe succeeds only for an answer `review_result.validate_output` accepted (`REQUEST_CHANGES` included).
- PR head, generation and approval binding are unchanged.

### 5.6 Automatic PR Repair compatibility

A repair agent is a task launch **[S]**: it passes the same task gates. A deferral before the write-ahead (selection, `begin_launch`) spends no repair launch (`max_launches_per_attempt`) and no attempt. A **late** deferral at the authoritative gate comes after the write-ahead counted the launch in its repair attempt: that repair launch stays counted, never refunded (github.repair keeps its cap); only the ordinary charge follows §5.2. The repair limits are unchanged.

### 5.7 Subscription smoke integration

`python -m feature_coordinator subscription-smoke [--apply]` is a **top-level** command, registered by `worker_commands.register` next to `work`. It is not a subcommand of `worker`; that form exits 2 with "invalid choice" **[S]**. The behaviour below is **[S][V]**: the Issue #104 suite runs exactly this top-level form (`test_fc_shared_reporting.py` §6):
- The dry run checks the operator's shared availability **read-only** and prints it as `shared_availability` in the plan (verdict `allow | probe | defer`, redacted scope, state, until, reason).
- While the account is cooling, another launch holds the probe, or the record is unreadable, the dry run prints `BLOCKER: shared subscription availability …` and exits **1**. `--apply` is refused before anything is created or requested. There is no force flag.
- With `--apply`, every Claude Code launch of the smoke run admits itself against the **operator's** state directory (`FC_SHARED_STATE_DIR`, set only for the smoke's own coordinator launch processes), using its own verified login. It may be the single probe, and a limit or a success is recorded where the Worker sees it. Without this, the smoke run's disposable state directory would have had an empty record and bypassed the operator's cooldown.
- `FC_SHARED_STATE_DIR` must name an absolute coordinator state directory that is not a symlink, owned by this user and not group/other writable; anything else fails closed **[V]**. The variable is **never** passed to an agent: the CLI environment is built from an allowlist **[V]**.
- With shared availability inactive, the smoke test behaves exactly as before.

## 6. Shared cooldown, reset timing and the single probe

**States (per scope, from the record and the clock alone) [S]:**

| State | Meaning | Covered launches |
|---|---|---|
| `AVAILABLE` | no unsettled observation | allowed |
| `COOLING` | an unsettled observation's `until` lies ahead | deferred |
| `PROBE_DUE` | the cooldown is over, unsettled observations remain, no reservation | exactly one may reserve the probe |
| `PROBING` | a probe reservation exists | only its holder runs |

**Reset timing [S][V].** `until` is the CLI's reliable reset time plus a 60 s margin, when it lies within 8 days. Otherwise it is the observation time plus the recheck interval (900 s). Overlapping observations: the latest `until` wins, and a later observation that ends earlier never shortens the cooldown. A deferral writes nothing, so it never extends a cooldown.

**Probe lifecycle [S][V].**
1. `admit` records the reservation (holder, the generation it is authorized against, the reserving process, the process tags its launch will carry) **before** anything starts.
2. `start_probe` records the process that starts the CLI and its tags **before** it starts. It refuses when the holder lost the reservation or the scope is cooling again.
3. Only the current holder settles it: a limit (`observe(..., holder=)`, a new cooldown), a success (`release(success)`, a recovery of exactly the authorized generation; a newer observation stays) or an inconclusive end.
4. Cancellation, timeouts, malformed output, unrelated failures and abandoned probes are never a recovery.
5. `recover_probes` keeps a reservation while its probe process or any process carrying its tags lives, or while its component has not judged its result yet. It releases it, never as a success, once all are gone. While `github.review.enabled` is false no review step collects the Worker reviewer's result, so only its processes count then: switching the review off (after a stop, or a crash) never leaves its probe holding back the other components. An unreadable process identity keeps it reserved (fail closed: `probe-ownership-unknown`, §8).

There is no lease time: a probe never expires by the clock alone.

## 7. Generation-bound observation, crash consistency and reconciliation

**Generations [S][V].** Each accepted observation gets the next generation number of its scope (never reused or decremented). A successful probe settles the generations up to the one it was authorized against, and nothing observed before its reservation. An operator clear settles every generation up to the one recorded with its intent. `floor_epoch` makes sure a resolved or cleared observation is never re-added, by any later reconciliation or rebuild. A scope's counter is never below any generation it records — an observation, `resolved`, `cleared` or the probe reservation's — and a record that breaks this is refused as unreadable (fail closed): otherwise the next accepted limit could get a generation at or below a settlement and count as settled. A rebuild restores the counter from **every** generation the surviving events establish (observations, clears, recoveries, reservations, released or abandoned probes), so a lost observation event never lowers it; a clear intent completed into a scope raises its counter to the intent's generation.

**Ledger first [S][V].** Every change is one atomic replacement of `availability.json` under the coordinator lock (temporary file, fsync, rename, directory fsync). The shared record is written **before** the component's own record, and the matching events.jsonl line follows it. A crash therefore leaves the cooldown in force (the safe side), and the component's own recovery observes the same observation id again later (a duplicate changes nothing).

**Crash gap between the CLI's exit and its observation [S][V].** Every covered run is bound at its authoritative boundary (`subscription-run-admitted`: scope of the run's own identity, run directory, run tag, observation id). An admitted run without a `subscription-run-settled` marker whose processes are all gone is recovered from its **own** CLI output (same classifier, same id, observed at the CLI's report time). It is reconciled at the task's settlement, at the start of the next planning pass, or at the next review step. Nothing else is inferred, and outcomes that are cancellations, security, integrity or watchdog outcomes are never overridden.

**Initialization and the scope key [S][V].** The first record write creates the key: the record with the new key's `key_check` first, then the `subscription-initialized` event, then the key (exclusive create). A key therefore never exists without its record, and:
- An **absent record** is a first initialization only while there is no key, no set-aside record and no earlier shared event. Otherwise it fails closed (`unreadable or missing` attention) until `rebuild`.
- An **absent key** may be created only while nothing durable depends on an earlier one: no scope in the record, and no event naming a scope since the last initialization. That covers a first initialization and one a crash interrupted (the record exists, the key not yet): it is completed with a new key.
- Otherwise a missing key, an unreadable one (wrong mode, size or owner) or another key than `key_check` names fails closed for covered Claude Code launches only (`key` attention). It is never regenerated: the operator restores the matching backup ([runbook](subscription-availability-runbook.md) §K), or, when none exists, runs `rebuild --new-key` (§9).

**Rebuild crash consistency [S][V].** A rebuild runs entirely under the coordinator lock and decides again there. It first copies the unreadable original aside (`availability.json.aside-<time>`, written and synced while the original stays in place), then writes the rebuilt record in **one** atomic replacement, then appends `subscription-rebuilt`. A crash at any point leaves either the unreadable original (still fail closed; rerun the rebuild) or the complete rebuilt record with its `rebuilt_epoch`. The record is never absent, and never readable without the rebuild's conservative epoch. A `--new-key` rebuild writes its record (no scope, `rebuilt_epoch`) **before** it sets the old key aside and creates the new one. A crash in between fails closed (rerun it) or leaves an initialization that the next covered launch completes. Tests inject a crash at every one of these boundaries.

**Operator clear [S][V].** The clear intent is appended first; a crash before the record write leaves the cooldown until `complete_clears` (the Worker, or the next `clear --apply`) or a rebuild applies **exactly** that intent.

## 8. Worker status, health, waiting and attention

All of these are read-only, make no GitHub request and change no file **[V]**. Every scope is shown only redacted.

| Surface | What it shows |
|---|---|
| `worker status`, `worker waiting` | Per scope: state, until when and how long still, the source observation (component, subject, when observed, the reset Claude Code reported when reliable), the next eligible launch, the probe and its holder; what is deferred now, with each item's own local wait and deadline |
| `worker health` / `--json` | The `subscription` key (the whole view) and a one-line summary; `healthy` includes it |
| `worker attention` | An unreadable record or a probe no process can be attributed to, each with its action |
| `worker subscription status [--json]` | The full view, plus pending clears and the last recovery / clear per scope |
| `github planning status`, `github review status` | `waiting-shared` rows for deferred requests, also those with no record or entry yet |

**Health semantics [S][V]:**

| Condition | Healthy? | Action shown |
|---|---|---|
| cooling, probe due, probing, probe not yet settled, probe abandoned | yes (a wait) | none — resumes by itself |
| a shared deferral | yes (a wait) | none |
| a component's local budget or deadline exhausted | no (existing semantics) | the existing component action |
| record unreadable, invalid, or missing although it was initialized | no; no scope shown as available | `worker subscription rebuild --reason …` (dry run first) |
| scope key missing while durable state depends on it, unreadable, or another key (`key`) | no; covered Claude Code launches defer, other providers unaffected | restore the matching backup (runbook §K); only when none exists `worker subscription rebuild --new-key --reason …` |
| a probe whose processes cannot be identified | no | make sure none of it runs, then `worker subscription clear '<shown scope>' --reason …` (dry run first) |

A shared cooldown never suggests `worker reset-retries`, and `clear` is never offered as the normal recovery. One scope's condition never blocks unrelated work (another account, Codex tasks).

**Statuses.** A ready task held back shows as `waiting-shared`. Planning tells apart `waiting-shared` (held by the shared availability), `waiting-subscription` (its own local wait; once that wait is over while the shared cooldown still holds it, it carries the shared hold and its own deadline), `withdrawn` (a stale binding) and `subscription-attention`. Review shows `waiting-shared`, including before the first entry exists.

**Reporting metadata and its freshness [S][V].** A request deferred by a precheck is in no record by design. So the components that defer one (the planning pass, the review step and run, the Worker's task selection) keep the coordinator flag `subscription-deferrals`:
- It is written only when the set of deferrals changes, and only while shared availability is active. A component that is no longer covered drops its entries.
- It is **informational only**. No admission, budget or availability decision reads it; a test enforces that only the report functions read it **[V]**. Removing or forging it neither authorizes nor holds back any launch **[V]**.
- Stale entries never override current state: an entry is shown only while the ledger still holds its scope back (not AVAILABLE), a task entry only while the task is ready, a review entry only while its feature is in review **[V]**. An unreadable record keeps them shown (fail closed).
- **Freshness:** otherwise an entry is as fresh as the last planning pass, review step or Worker cycle that wrote it. A plan request withdrawn on GitHub disappears at the next pass.

## 9. Operator commands: clear and rebuild

```
python -m feature_coordinator worker subscription status [--json]
python -m feature_coordinator worker subscription clear SCOPE --reason TEXT [--apply] [--json]
python -m feature_coordinator worker subscription rebuild --reason TEXT [--new-key] [--apply --quiescent] [--json]
```

**`clear`** ends a shared cooldown early. It is an operator decision, recorded with its actor and reason **[S][V]**:
- SCOPE is the shown form (`claude-code #1a2b3c4d`, `#1a2b3c4d`, `1a2b3c4d`), a longer hex prefix, or the full id. It must name **exactly one** recorded scope, at least 8 hex digits; unknown, ambiguous and too-short identifiers are refused, **before** anything is written (exit 1). If two scopes ever share a shown form, both refuse it: use a longer prefix or the full id from `availability.json`.
- **Telling two colliding scopes apart (read-only).** Nothing below writes anything:
  1. Run `worker subscription status` and note the colliding rows' `until`, the component that reported the limit and the probe holder.
  2. List the recorded ids next to the same facts, by reading the record only:
     `jq -r '.scopes | to_entries[] | [.key, (.value.observations | length), ([.value.observations[].until] | max // "-"), (.value.probe.holder // "-"), (.value.cleared.at // "-")] | @tsv' <state>/subscription/availability.json`
     (columns: scope id, observations, latest `until`, probe holder, last clear). Match each row to its status row by `until` and probe holder.
  3. Run the dry run `worker subscription clear <enough hex digits of that id to name only it, 12 or more> --reason …` **without** `--apply`. It names exactly one scope and shows what would be settled. Check it is the intended row, then repeat with `--apply`.
  The full scope id is an HMAC value, not an account identifier. Keep it out of tickets and chat all the same: the redacted form is what reports use.
- Without `--apply` it is a dry run: it shows the state and what would be settled, and writes nothing.
- With `--apply` it first completes any clear intent already recorded (an earlier operator decision interrupted by a crash), then records its own intent and settles every observation of that scope recorded so far (generation-bound) and drops a probe granted before it. Nothing observed before it is ever re-added. A repeated request id is recognized.
- It is the **only** way to end a shared cooldown early: restart, pause, resume, stop, `worker reset-retries`, `github review retry` and a re-added `worker:plan` never do. It does not touch any component's local cooldown or recovery budget.

**`rebuild`** is the action for an **unreadable, invalid or missing** record, and with `--new-key` for a lost scope key **[S][V]**:
- Without `--apply`, a dry run: it shows what the rebuilt record would contain (per redacted scope: state, unsettled observations, floor) and how many bound component limits it adds. It writes nothing.
- It replays events.jsonl in order (observations with their original generations, clears, recoveries, reservations and probe starts), then adds the **run-bound component evidence** under the acceptance rules:
  - a task run's Issue #100 `subscription-evidence` event that carries the scope, the observation id and the observed time the run itself recorded (original identity, timestamp and reset timing);
  - every admitted run (`subscription-run-admitted`: planner, reviewer and task runs) whose **own** bound CLI output proves a limit, read with the same session checks and classifier as the crash-gap recovery (observed at the CLI's report time, under the id the run uses).
  Nothing else is inferred: an unbound limit, another run's directory, an API-key session or arbitrary output adds nothing. A duplicate id changes nothing, nothing at or below a settlement floor comes back (a cleared or resolved limit stays settled), and a probe ends only with its own run's limit. Replayed probe reservations are kept.
- **Quiescence (operator prerequisite) [S][V].** `--apply` (with or without `--new-key`) requires `--quiescent`: the operator's confirmation that the Worker is **paused and stopped** (`worker pause`, then `systemctl --user stop mx-admin-worker`) and that no foreground Coordinator, planner, reviewer, smoke or task launch remains active. Without it nothing is written. The command also checks what it can, and refuses (naming each item; the dry run reports the same) while:
  - the Worker's recorded service process lives (or its identity cannot be judged), or a service has run here and is not paused (a restart would schedule work again);
  - an admitted, unsettled covered run (`subscription-run-admitted`) has a live tagged process, **or its launching process lives** — the run is bound under the lock before its CLI starts, so between admission and process start only the launcher exists — or its launcher is not recorded or cannot be judged;
  - a probe reservation is active or starting, judged as `recover_probes` judges it (a live probe or tagged process, or — not started yet — a live reserving process) or cannot be judged. The reservations inspected are the **original record's own** (the readable record when only the key is broken; whatever an unreadable record still parses to, a reservation that is not sound counting as live) as well as the replayed ones, so an incomplete events.jsonl never hides one.

  Ambiguous ownership fails closed. These checks are deliberately simple process-identity checks (no new supervision): the `--quiescent` confirmation covers what they cannot see. Ownership of a run or probe that is still active or starting is therefore never invalidated by a rebuild or key replacement.
- With `--apply`, it runs under the coordinator lock and decides everything again there. A second, concurrent rebuild, or one whose dry-run snapshot is stale, then finds a sound record and refuses (`nothing to rebuild`); it never overwrites newer state. The original is kept aside and replaced atomically (§7). Every scope then stays out of AVAILABLE until a probe granted after the rebuild succeeds or an operator clears it. `subscription-rebuilt` records actor, reason, what was set aside and how much evidence was added.
- A sound record and key: it refuses (`nothing to rebuild`). A key problem without `--new-key`: it refuses and points to the backup; a rebuild never replaces a key by itself.
- **`--new-key`** is only for a missing, unreadable or mismatched key with no matching backup. The new record holds no scope (scope ids of the old key match nothing) and carries `rebuilt_epoch`: every account probes once again, so no launch starts unverified. The old record and key are kept aside. It is refused while the key is sound.

**Exit codes [S][V]:**

| Command | 0 | 1 |
|---|---|---|
| `worker subscription status` | always (read-only) | a state directory problem |
| `worker subscription clear` | dry run shown, or cleared | unknown / ambiguous / too-short SCOPE, missing reason |
| `worker subscription rebuild` | dry run shown, or rebuilt | nothing to rebuild (record and key sound), a key problem without `--new-key`, `--new-key` with a sound key, `--apply` without `--quiescent`, the Worker running or not paused, covered runs or probes active or starting, missing reason |
| `subscription-smoke` (dry run) | no blocker | a blocker, including a shared deferral |
| `worker health` | healthy | not healthy (now also: unreadable or missing record, a scope key problem, an unattributable probe) |
| `worker attention` | nothing needs an operator | something does |

## 10. Migration and rollback

**Migration [S][V].** None needed. With `shared: false` nothing is created. When enabled, the first covered launch creates the key and the record. Records written before Issue #104 carry no scope, so nothing is shared retroactively; old local waits keep protecting their own components.

**Disable (fast rollback) [S][V].** Set `worker.retry.subscription.shared: false` and restart the Worker. The gates and recording stop; the record, key and events stay inert. The reporting note is dropped by each component's next pass. Re-enabling later finds the old observations again (still generation-bound and floor-bound).

**Code rollback to the pre-Issue #104 code (`711ed61`) [V].**
1. Pause, confirm idle, stop the Worker (the [runbook](subscription-availability-runbook.md) §R).
2. **Remove `worker.retry.subscription.shared` from the project configuration.** The older config loader refuses the unknown key (it would fail to start, exit 78).
3. Deploy the older code and start the Worker.

What older code finds and ignores: `subscription/` (never read), the `subscription-deferrals` flag (flags are read by name only), the new event kinds (free-form events), `deferred` outcomes in task history (free-form), `details.shared_deferral` on a cancelled reviewer result (read as a given-back attempt). Verified (B6): the older code's strict record readers and views read 65 state directories written by this code's scenario tests, and its CLI commands (`status`, `worker status|waiting|attention|health`, `github planning|review status`) behaved as documented in 455 of 455 runs; the older loader refuses the configuration with the key and accepts it once the key is removed. Rolling forward again finds the record unchanged.

## 11. Known limitations

- **Same-user agents** can modify the record and the key (§3). Not isolated without native hardening or `bwrap`.
- **Foreground crash gap.** A foreground `launch`/`work`, `github review run/retry` or `subscription-smoke` run that crashes between the CLI's exit and its record is not reconciled by the Worker; its limit stays local.
- **Reporting freshness.** Deferred items are as fresh as the last pass, step or cycle that noted them (§8).
- **Scope key appears at the first covered launch.** Before it, `worker subscription status` shows no scope, and the smoke dry run shows `scope: null`.
- **Shown-form collisions.** Two accounts whose scope ids share the first 8 hex digits show the same `claude-code #…`; `clear` then needs a longer prefix (§9).
- **Reconciliation cost.** A planning pass or review step reads events.jsonl to find unsettled bound runs.
- **Rebuild evidence.** A subscription smoke run binds itself in its own disposable state directory, so a smoke limit whose events.jsonl line was lost with the record is not recoverable by a rebuild. The same holds for a run whose run directory was removed, and for foreground runs (§5.3). `rebuilt_epoch` keeps every scope probing once regardless.
- **Rebuild needs quiescence.** The operator pauses and stops the Worker and lets every foreground launch end; the command refuses while it can see a live or starting covered run or probe, and never stops one. Its own checks are process-identity checks: a foreground launch it cannot see is covered only by the operator's `--quiescent` confirmation. A reservation in an unreadable record that cannot be judged blocks the rebuild (fail closed); the recovery is then restoring the record from a backup.
- **`--new-key` forgets cooldowns.** Old scope ids cannot be matched under a new key; the conservative epoch makes every account probe once instead. Keep a backup of `scope.key` (runbook §K).
- **Clock.** The service's clock governs; a forward jump can end a cooldown early (the probe then confirms).
- **M4 integration review** is not covered (§12).

## 12. M4 Integration Review: a future integration stage

The W4.7 M4 integration review (`integration review`) runs `github.review`'s Claude Code reviewer in a separate process, but passes **no** shared gate: it neither defers nor records into the shared record **[S]**. The seam exists (`review_process` gates only when no M4 binding is given). Integrating it — admission, binding to the candidate, recovery and reporting — is a separate, future stage.

## 13. Architecture decision D-30: the 3000-line module policy

Approved 2026-12-06 with Issue #104 ([decision register](../architecture/README.md), D-30): at most **3000** lines per Python module, enforced by Pylint `max-module-lines` in `.pylintrc`, `backend/pyproject.toml` and `cli/pyproject.toml` (previously Pylint's default of 1000). The module-length check stays enabled. It is an upper bound, not a target: functional cohesion decides module boundaries, and nothing is split off only to stay under a line count. The older `too-many-lines` suppressions and the consolidation of earlier splits are left to a separate Module Cohesion Audit.
