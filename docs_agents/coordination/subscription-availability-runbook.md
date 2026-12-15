# Unified Subscription Availability — Deployment, Activation and Rollback Runbook (Issue #104)

**Status:** prepared, **not executed**. Each phase needs the operator's approval; activation (phase B) is a separate decision from the deployment (phase A). Architecture and semantics: [subscription-availability.md](subscription-availability.md).

**What must not change:** `worker.max_launches_per_task: 1`, provider selection, authentication (subscription logins, no API keys), the independent recovery budgets (`max_rechecks`, `max_wait_seconds`, planning and review recovery settings), the Automatic PR Repair limits, the native hardening settings and sandbox permissions. Native hardening is **not** a prerequisite for activation.

**No model requests.** Nothing in this runbook sends a model request: `claude auth status` (inside the commands below) is a local login check.

## Placeholders

Copy `<CODE>`, `<PY>`, `<REPO>` and `<CFG>` from the installed unit (`systemctl --user cat mx-admin-worker`, [operations §11](operations.md#11-test-environment-relocation-updating-the-desktop-worker-2026-10-30)). Do **not** copy `<STATE>` from it: operations §11 shows a unit with `--state-dir`, but the production unit, at the time of writing, has none. Derive `<STATE>` as below and confirm it in A0.

| Placeholder | Meaning |
|---|---|
| `<CODE>` | the service's `WorkingDirectory` (the Worker code worktree) |
| `<PY>` | the interpreter in `ExecStart` |
| `<REPO>`, `<CFG>` | `--repo`, `--project-config` from `ExecStart` |
| `<STATE>` | the service's **effective** state directory: `--state-dir` from `ExecStart` if it has one, otherwise derived from `<CFG>` (below); confirmed in A0 |
| `<SHA>` | the full approved merge commit |
| `<EVID>` | a new evidence directory, e.g. `~/i104-deploy-evidence-<date>` |

**Deriving `<STATE>` (read-only).** Without `--state-dir`, the service resolves its state directory from the project configuration, exactly as every CLI command does (`resolve_state_dir(app_dir=config.state_app_dir)` in `statedir.py`): `$XDG_STATE_HOME/<app_dir>` if the service's `XDG_STATE_HOME` is an absolute path, else `~/.local/state/<app_dir>`, where `<app_dir>` is `state.app_dir` in `<CFG>`. The application default, `mx-admin-agents`, applies only when `<CFG>` sets no `state.app_dir` or no `--project-config` is given; it is not the production state directory when `<CFG>` names another one.
```sh
systemctl --user show -p ExecStart mx-admin-worker      # argv[] with --state-dir: that is <STATE>; without: go on
grep -n -A3 '^state:' <CFG>                             # its app_dir: line (none: the default mx-admin-agents)
systemctl --user show -p Environment mx-admin-worker | grep -o 'XDG_STATE_HOME=[^ ]*'   # usually nothing
systemctl --user show-environment | grep '^XDG_STATE_HOME='                             # usually nothing
(cd <CODE> && env PYTHONDONTWRITEBYTECODE=1 <PY> -B -m feature_coordinator --repo <REPO> --project-config <CFG> doctor)
                                                        # "state directory: <STATE> (exists)"; no --apply: nothing written
```
The `grep`s print only `XDG_STATE_HOME`, never another variable's value. Variables from an `EnvironmentFile=` do not appear in `show -p Environment`: if the unit has one, check that file the same way (`grep '^XDG_STATE_HOME=' <file>`). `doctor` resolves with this shell's `XDG_STATE_HOME` and `HOME`; where they differ from the service's (the two `systemctl` lines), the service's value decides.

Example, not a default: on the Desktop production host, at the time of writing, `<CFG>` sets `state.app_dir: mx-admin-desktop` and neither the unit nor the user manager sets `XDG_STATE_HOME`, so `<STATE>` is `~/.local/state/mx-admin-desktop`. Another host or a later configuration can differ; A0 decides.

> **Warning: the stale `mx-admin-agents` directory.** A host can also hold `~/.local/state/mx-admin-agents`, the application default; on the Desktop, at the time of writing, a stale directory of that name exists. Any command run without `--project-config <CFG>` and without `--state-dir <STATE>` resolves to it. There, `worker status` shows an old or absent record instead of the running service, `worker pause` does not pause the service, and a backup is not a backup of the Worker's state. Never use it as `<STATE>` unless A0 confirms it.

Run every CLI command from `<CODE>` with the service's global options; run pre-start checks with `python -B` and `PYTHONDONTWRITEBYTECODE=1`, so the service's own `.pyc` writes remain the evidence that it loaded the new code. `FC` passes `--state-dir <STATE>` explicitly even when the unit has none: it is a valid global option, and it pins every command to the directory A0 confirmed:

```sh
FC=(env PYTHONDONTWRITEBYTECODE=1 <PY> -B -m feature_coordinator --repo <REPO> --state-dir <STATE> --project-config <CFG>)
```

## A. Deploy the reviewed code with shared availability disabled

**A0. Confirm `<STATE>` (read-only, while the Worker still runs).** The running service records its own process in `<STATE>/service/worker.json`, which must name the PID that systemd reports:
```sh
systemctl --user show -p MainPID --value mx-admin-worker.service   # the service's PID (0: not running)
jq -r .identity.pid <STATE>/service/worker.json                    # the same PID
```
Stop if the two differ, if `MainPID` is `0`, or if the file is missing: `<STATE>` is then not this service's state directory (for example, the stale `mx-admin-agents`). After every later start (A8, B4, and the starts in D and R), the same check, a few seconds after the start, names the new PID.

**A1. Verify the approved merge commit.**
```sh
git -C <REPO> fetch origin
git -C <REPO> rev-parse origin/dev               # must equal <SHA>
git -C <REPO> merge-base --is-ancestor <SHA> origin/dev && echo ancestor-ok
git -C <REPO> show --stat <SHA> | head -50        # the reviewed Issue #104 merge
```
Stop on any mismatch.

**A2. Pause the Worker.** The pause is a persistent flag (`flags/worker-control.json`): it survives the stop and the start, so the Worker starts PAUSED in A8.
```sh
"${FC[@]}" worker pause --reason "Issue #104 deployment"
"${FC[@]}" worker status                          # PAUSED; an active agent may still finish
```

**A3. Confirm nothing covered is still active.** Wait until all of these hold:
```sh
"${FC[@]}" worker status                          # no current agent, no claim
"${FC[@]}" github review status                   # no reviewer process "running"
"${FC[@]}" github planning status                 # no planner run in progress
"${FC[@]}" integration schedule                   # no integration stage running
ls <STATE>/claims                                 # empty
systemctl --user status mx-admin-worker           # the cgroup shows the service process only (no agent, planner, reviewer)
```
Do not stop processes by name (no `pkill`). If something still runs, wait for it.

**A4. Stop the Worker.**
```sh
systemctl --user stop mx-admin-worker
systemctl --user is-active mx-admin-worker        # inactive
```

**A5. Back up configuration and state (read-only copies).**
```sh
mkdir -p <EVID> && chmod 700 <EVID>
cp -p <CFG> <EVID>/project-config.before.yaml && sha256sum <CFG> > <EVID>/config.sha256
(cd <STATE> && find . -type f ! -path './locks/*' -exec sha256sum {} +) > <EVID>/state-manifest.before.txt
tar -C <STATE> -cpf <EVID>/state-before.tar --exclude=./locks .
git -C <CODE> rev-parse HEAD > <EVID>/code-before.txt
journalctl --user -u mx-admin-worker -n 0 --show-cursor > <EVID>/journal-cursor.txt
```

**A6. Deploy the reviewed code.**
```sh
git -C <CODE> checkout --detach <SHA>
git -C <CODE> rev-parse HEAD                      # <SHA>
```

**A7. Validate the configuration with shared availability disabled.** The configuration must not contain `worker.retry.subscription.shared` yet (or contain `false`).
```sh
"${FC[@]}" config --config <CFG>                  # valid
grep -n 'shared:' <CFG> || echo "shared key absent (default false)"
"${FC[@]}" worker subscription status             # INACTIVE — worker.retry.subscription.shared is false
"${FC[@]}" doctor                                 # state directory checks (no --apply)
```
Confirm unchanged: `max_launches_per_task: 1`, providers, hardening, repair limits (diff against `<EVID>/project-config.before.yaml`: no difference).

**A8. Start the Worker (it is still PAUSED) and verify its health.**
```sh
systemctl --user start mx-admin-worker
systemctl --user show -p MainPID --value mx-admin-worker.service   # A0 check: the new PID ...
jq -r .identity.pid <STATE>/service/worker.json                    # ... and the same PID here
"${FC[@]}" worker status                          # PAUSED
"${FC[@]}" worker health --json                   # healthy; "subscription": {"active": false, ...}
"${FC[@]}" worker attention                       # nothing
ls -l --time-style=full-iso <CODE>/feature_coordinator/__pycache__/subscription_report*.pyc   # written at the start
```
Expected state difference against A5: only `events.jsonl` (appended), `flags/agent-exclusive.json`, `service/worker.json`, `worker-startup.json`. No `subscription/` directory.

At this point the deployment can be accepted with shared availability **disabled**; phase B may follow later.

## B. Activate shared availability (separate operator approval)

**B1. Pause, confirm idle and stop** exactly as A2–A4. Back up the configuration again (`<EVID>/project-config.before-activation.yaml`).

**B2. Enable it.** Add exactly one key; change nothing else:
```yaml
worker:
  retry:
    subscription:
      shared: true
```
```sh
"${FC[@]}" config --config <CFG>                  # valid
diff <EVID>/project-config.before-activation.yaml <CFG>    # only the one added line
```

**B3. Validate activation and the subscription identity without a model request.**
```sh
"${FC[@]}" worker subscription status             # "active"; no scope recorded yet (the key appears at the first covered launch)
"${FC[@]}" subscription-smoke                     # DRY RUN only, never --apply:
                                                   #  roles: cli_ok and authentication_ok true (claude auth status: the subscription)
                                                   #  shared_availability: active true, verdict "allow"
```
The smoke dry run runs `claude auth status` only. Never add `--apply` here: that would make real model requests.

**B4. Start (still PAUSED) and verify.**
```sh
systemctl --user start mx-admin-worker
systemctl --user show -p MainPID --value mx-admin-worker.service   # A0 check: the new PID ...
jq -r .identity.pid <STATE>/service/worker.json                    # ... and the same PID here
"${FC[@]}" worker health --json                   # healthy; subscription.active true, readable true, attention []
"${FC[@]}" worker status
"${FC[@]}" worker waiting
"${FC[@]}" worker attention                       # nothing
```

**B5. Resume normal operation.**
```sh
"${FC[@]}" worker resume
"${FC[@]}" worker status                          # AVAILABLE / BUSY as work arrives
```
After the first covered Claude Code launch, `worker subscription status` shows one scope (`claude-code #xxxxxxxx: AVAILABLE`), and `<STATE>/subscription/scope.key` exists (mode 0600).

**B6. Back up the scope key** (once, as soon as it exists; §K). Without it, a lost key can only be replaced, and every account then probes again.

## M. Monitoring

| Check | Expected | If not |
|---|---|---|
| `worker health --json` → `subscription` | `active: true`, `readable: true`, `healthy: true` | see attention |
| `worker subscription status` | `AVAILABLE`, or a `COOLING` / `PROBE-DUE` / `PROBING` wait that ends by itself | a wait needs no action; never `reset-retries` for it |
| `worker attention` | empty | `unreadable` (also a record missing although it was initialized) → §Q, then `worker subscription rebuild --reason …` (dry run, then `--apply --quiescent`); `key` → §K; `probe-ownership-unknown` → verify none of the probe runs, then `worker subscription clear '<shown>' --reason …` (dry run, then `--apply`) |
| `worker waiting` | deferred items name their scope, state and local deadline | a component past its own deadline ends in its existing attention outcome |
| events.jsonl | `subscription-*` events only at real limits, probes, clears | — |

An early end of a real cooldown (a plan upgrade, a verified reset) is only ever `worker subscription clear SCOPE --reason … --apply`, after a dry run.

## K. Scope key backup and recovery

The key (`<STATE>/subscription/scope.key`, 32 bytes, mode 0600) turns account identities into scope ids. It is not a credential and reveals no identity, but treat it as secret: never paste its bytes, never commit it, never put it in shared evidence. The record names the key it was written under by a fingerprint (`key_check` in `availability.json`); the commands below compare fingerprints, never key bytes.

```sh
KB=<a directory outside <STATE>, mode 700>              # e.g. ~/.config/mx-admin-cloud/subscription-key-backup
KC=(env PYTHONDONTWRITEBYTECODE=1 <PY> -B -c 'import sys; from feature_coordinator.subscription_scope import key_check; print(key_check(open(sys.argv[1], "rb").read()))')
```

**K1. Back up (after B5).**
```sh
install -d -m 700 "$KB" && install -m 600 <STATE>/subscription/scope.key "$KB/scope.key"
(cd <CODE> && "${KC[@]}" "$KB/scope.key")              # equals:
jq -r .key_check <STATE>/subscription/availability.json
```

**K2. Recover a lost key** (`worker attention` shows `key`: the key is missing while the record or events depend on it, unreadable, or another key). Covered Claude Code launches stay deferred meanwhile; other providers are unaffected. Nothing below is automatic.
1. `"${FC[@]}" worker pause`. Read `worker attention` (it names the condition).
2. Find the matching backup: `(cd <CODE> && "${KC[@]}" "$KB/scope.key")` must equal `jq -r .key_check <STATE>/subscription/availability.json`. If the record is unreadable too, compare with the last `subscription-initialized` event instead: `jq -r 'select(.kind=="subscription-initialized") | .key_check' <STATE>/events.jsonl | tail -1`.
3. If a wrong or damaged key file is present, move it aside first (`mv <STATE>/subscription/scope.key <EVID>/scope.key.wrong`, then `chmod 600` it). Never overwrite a key in place.
4. Restore: `install -m 600 "$KB/scope.key" <STATE>/subscription/scope.key`.
5. `"${FC[@]}" worker subscription status` and `worker health --json`: `key` attention gone, the scopes and their cooldowns exactly as before. If the record was also unreadable, now run `worker subscription rebuild --reason …` (§Q first; dry run, then `--apply --quiescent`).
6. `"${FC[@]}" worker resume`.

**K3. No matching backup exists.** Only then, as a recorded operator decision, on a quiescent coordinator (§Q):
```sh
"${FC[@]}" worker subscription rebuild --new-key --reason "<why>"          # dry run: writes nothing
"${FC[@]}" worker subscription rebuild --new-key --reason "<why>" --apply --quiescent
```
The old record and key are kept aside (`*.aside-<time>`). The new record holds no scope and keeps every account out of AVAILABLE until its single probe succeeds. Cooldowns recorded under the old key are not carried over; the probe re-verifies each account instead. Then back up the new key (K1). If the command is interrupted, run it again; until then covered launches stay deferred.

**Q. Quiescence before any `rebuild --apply`** (with or without `--new-key`). A rebuild replaces the record every covered launch's ownership lives in, so nothing may be active or starting:
1. `"${FC[@]}" worker pause --reason "subscription rebuild"`, then `systemctl --user stop mx-admin-worker` and `systemctl --user is-active mx-admin-worker` → `inactive`.
2. Confirm no foreground Coordinator, planner, reviewer, `subscription-smoke` or task launch remains: `pgrep -af feature_coordinator` and `pgrep -af claude` show none of this state directory's processes.
3. Run the dry run. It must show no `not rebuilt:` line naming the Worker, a run or a probe (it names each holder it still finds live, starting or unjudgeable). If it does, wait for those to end — never kill a process you have not identified.
4. Only then add `--apply --quiescent`. Afterwards `systemctl --user start mx-admin-worker` and `"${FC[@]}" worker resume`.

## D. Disable shared availability (feature off, same code)

1. Pause, confirm idle and stop (A2–A4).
2. Set `worker.retry.subscription.shared: false` (or remove the key). `config --config <CFG>`: valid.
3. Start, check `worker subscription status` (INACTIVE) and `worker health`, then `worker resume`.

The record, key and events stay on disk, inert. Local recovery works exactly as before Issue #104.

## R. Roll back to the pre-Issue #104 code

1. Pause, confirm idle and stop (A2–A4).
2. **Remove `worker.retry.subscription.shared` from `<CFG>`** (also when it is `false`): the older loader refuses the unknown key and would exit 78 without starting. `diff` against the A5 backup: identical.
3. `git -C <CODE> checkout --detach <PREVIOUS SHA>` (from `<EVID>/code-before.txt`).
4. Validate with the older code: `"${FC[@]}" config --config <CFG>` (valid), `"${FC[@]}" worker status` (no error).
5. Start; verify `worker status`, `worker health`, `worker attention`; then `worker resume`.

Nothing in the state directory needs removal: older code never reads `subscription/`, reads flags by name only, and treats the new events, the `deferred` history entries and `shared_deferral` reviewer details as free-form. Restoring `<EVID>/state-before.tar` is **not** part of a rollback (it would discard work recorded since); it exists for forensic comparison only.

Rolling forward again: repeat phase A (and B if wanted); the record is found unchanged.
