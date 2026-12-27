"""Issue #104 (B3): Task Execution under the shared subscription availability (subscription_ledger.py) — only while
it is active (subscription_scope.activation_problem: an explicit opt-in) and only for a COVERED runner: the native
Claude Code runner on the subscription (native_backend.NativeCliRunner.shared_subscription). Codex, the
OpenAI-compatible runner (Qwen), the `bwrap` runner (brokered API key) and the in-process runners are never covered:
their tasks stay schedulable whatever a Claude Code subscription's state, and their limits stay local.

  candidates      the Worker service's selection, every cycle: an eligible task whose launch the shared availability
                  defers is left out — no task selected, no GitHub re-read, no preflight, nothing written — unless a
                  local, network-free refusal applies (its ordinary budget, a pending retry the policy no longer allows:
                  task_budget.pending_problem, its repair attempt's cap): that one is selected so the refusal is
                  recorded as before. A PRELIMINARY identity (subscription_scope.IdentityCache, operator decision D14)
                  decides; nothing is spent on it. The service waits until the shared cooldown ends or the earliest
                  local recovery deadline of a deferred task, whichever comes first (a shared deferral never extends a
                  local deadline). Pending operator clears are completed and abandoned probes released first.
  admit_launch    inside the transaction of service.begin_launch, BEFORE the write-ahead: the fresh identity of
                  the service's preflight. `defer` writes nothing (no launch identity, ordinary charge, repair launch,
                  attempt or notice); `probe` reserves the single probe for `task:<task>:L<launch>` with the launch's
                  process tag (FC_WORKER_LAUNCH) in the same transaction as the write-ahead (ledger first).
  late_admission  the AUTHORITATIVE boundary: inside the S1 launch gate (workspace_hold.launch_gate, coordinator lock
                  held) right before the CLI starts, with THIS run's own verified authentication (the runner's check,
                  made afresh for every run). A reservation of this launch for another scope is released (the run's
                  account is another one); a probe is started with the CLI's run tag (FC_RUN_TAG); a deferral writes
                  the `subscription-deferred` event and raises SubscriptionDeferredError — nothing was registered or
                  started. Foreground `launch` / `work` pass only this gate (holder `task:<task>:fg:<execution>`;
                  `work` gives the attempt of a launch deferred before any model request back: foreground_deferral).
                  An unreadable record defers (fail closed); an unverified identity keeps local recovery only. An
                  admitted run is bound durably (subscription_runs.admitted: its scope, run directory and run tag).
  record_run      right after the run, in the process that ran the CLI — the earliest safe coordinator boundary —
                  ledger first: a trusted limit of THIS run (the runner's own `details["subscription_limit"]`, Issue
                  #100; never legacy text) → its observation, ending this launch's probe; a successful runner
                  completion → the probe's success (a recovery of exactly the generation it was authorized against);
                  anything else → the probe is released inconclusive. The task's evidence event then carries the scope
                  and the observation id, so the service's settlement observes it again idempotently.
  settle          the service's settlement of launch L (service._apply, before its scheduling write): the evidence of
                  L observed again (a duplicate when record_run did it), then every reservation `task:<task>:L<L>` still
                  holds released inconclusive. A run of L the launch process could not record (it ended between the
                  CLI's exit and record_run) is reconciled from its own bound CLI output first (subscription_runs:
                  same observation id, the CLI's report time) — never for a critical (integrity, security),
                  cancelled or watchdog outcome, and the task's own outcome stays as classified. `launch_settled`
                  lets subscription_ledger.recover_probes release a reservation of a launch the scheduling record
                  shows settled — never while a process of it lives; while L is in flight it stays held.
  launch_deferral the late deferral bound to launch L (exactly one `subscription-deferred` event after L's
                  `worker-agent-started` marker, of its task, runner and holder): autonomy's non-failure outcome
                  `deferred` (task_budget: no failure, no notice; the ordinary charge exempt only when nothing changed).

Time: CLOCK (time.time; the tests align it with the service's simulated clock).
"""

from __future__ import annotations

import dataclasses
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .errors import CoordinatorError, StateDirError
from .repair_record import agent_attempt, attempt_enabled, load_repair
from .subscription_availability import AVAILABLE, DEFER, PROBE, Admission, admission, observation, observation_id, view
from .subscription_deferrals import deferral, note_deferrals
from .subscription_ledger import (
    admit, complete_clears, load, observe, recover_probes, release, release_holder, scope_for, start_probe,
)
from .subscription_limit import LIMIT_DETAIL, TASK_EVIDENCE_EVENT, SubscriptionLimit, iso, scrub
from .subscription_runs import ADMITTED_EVENT, admitted, recover, relative_run, unsettled
from .subscription_runs import settled as mark_settled
from .subscription_scope import IdentityCache, activation_problem, redacted
from .supervisor import RUN_TAG_ENV
from .task_budget import effective_bounds, ordinary_used, pending_problem

LAUNCH_TAG_ENV = "FC_WORKER_LAUNCH"   # = service.LAUNCH_TAG_ENV: the service's launch tag `<instance>.<launch>`
SHARED_STATE_ENV = "FC_SHARED_STATE_DIR"  # B5: the state directory whose shared record a launch admits against
DEFERRED_EVENT = "subscription-deferred"
CLOCK: Callable[[], float] = time.time  # pylint: disable=invalid-name  # the tests set it
_PRELIMINARY = IdentityCache()        # D14: preliminary identities (the candidate selection), per state and runner


class SubscriptionDeferredError(CoordinatorError):
    """No agent was started: the shared subscription availability defers this launch (nothing was registered)."""


def active(config: Any) -> bool:
    """Shared availability is active under *config*."""
    return not activation_problem(config)


def covered(runner: Any) -> bool:
    """*runner* is the native Claude Code runner on the subscription (native_backend.NativeCliRunner)."""
    return getattr(runner, "shared_subscription", False) is True


def service_holder(task_id: str, launch: int) -> str:
    """The probe holder of the Worker service's launch *launch* of *task_id*."""
    return f"task:{task_id}:L{launch}"


def launch_holder(task_id: str, execution_id: str, env: Mapping[str, str] | None = None) -> str:
    """The holder of the launch running here: the service's (its process carries FC_WORKER_LAUNCH), else foreground."""
    number = (os.environ if env is None else env).get(LAUNCH_TAG_ENV, "").rpartition(".")[2]
    return service_holder(task_id, int(number)) if number.isdigit() else f"task:{task_id}:fg:{execution_id}"


def shared_store(store: Any, env: Mapping[str, str] | None = None) -> Any:
    """B5: the store holding the shared record a launch admits against and records into — its own, or (the
    `subscription-smoke --apply` launches, whose disposable state directory has none) the operator's coordinator state
    named by FC_SHARED_STATE_DIR. Not a coordinator state directory there: StateDirError (fail closed)."""
    named = (os.environ if env is None else env).get(SHARED_STATE_ENV, "")
    if not named:
        return store
    path = Path(named)
    if not path.is_absolute() or not (path / "tasks").is_dir():
        raise StateDirError(f"{SHARED_STATE_ENV}={named!r} names no coordinator state directory")
    info = path.lstat()  # B6: statedir.ensure_state_dir's checks, read-only (the operator's command ran them first)
    if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise StateDirError(f"{SHARED_STATE_ENV}={named!r}: a symlink, not owned by the current user, or "
                            "group/other writable")
    from .store import StateStore  # pylint: disable=import-outside-toplevel
    return StateStore(path)


def verified_identity(runner: Any) -> str:
    """The identity of THIS run's own authentication check (the runner verifies it afresh for every run, with exactly
    the run's environment); '' when it is not the subscription or not established."""
    check = runner.subscription() if callable(getattr(runner, "subscription", None)) else None
    return str(getattr(check, "identity", "") or "") if getattr(check, "ok", False) is True else ""


def _preliminary(store: Any, runner: Any, refresh: str | None = None) -> str:
    key = f"{store.root}\0{getattr(runner, 'name', '?')}"
    if refresh is not None:
        _PRELIMINARY.put(key, refresh)
        return refresh
    fresh = getattr(runner, "fresh_identity", None)
    return _PRELIMINARY.get(key, lambda: str(fresh() or "") if callable(fresh) else "") or ""


def forget_identities() -> None:
    """Drop every preliminary identity (tests; a re-login is otherwise seen within the TTL)."""
    _PRELIMINARY.forget()


# -- the Worker service: candidate selection -------------------------------------------------------------------------

def local_refusal(coord: Any, task: Any, rec: Any, now: float) -> bool:
    """A local, network-free refusal the service records itself (service.launch_refusal): its ordinary budget, a
    pending retry the recovery policy no longer allows, its repair attempt's cap."""
    if rec is None:
        return False
    if pending_problem(rec, coord.config.worker, now):
        return True
    attempt = agent_attempt(coord.store, load_repair(coord.store, task.feature_id))
    if attempt is not None and attempt.get("task") == task.id:
        return not attempt_enabled(coord.config, attempt) \
            or int(attempt.get("launches") or 0) >= coord.config.github.repair.max_launches_per_attempt
    return ordinary_used(rec) >= coord.config.worker.max_launches_per_task


def _deadline(rec: Any, config: Any, now: float) -> float | None:
    """When a deferred task's local recovery deadline has passed (pending_problem: strictly after it) — the service
    wakes then to record the refusal, never later because of a shared cooldown (None: no pending window ahead)."""
    window = getattr(rec, "subscription", None)
    if not window or not window.get("pending"):
        return None
    passed = effective_bounds(window, config.worker)[0] + 1.0
    return passed if passed > now else None


def candidates(coord: Any, tasks: Sequence[Any], schedules: Mapping[str, Any],  # pylint: disable=too-many-locals
               now: float) -> tuple[list[Any], tuple[str, str, float | None] | None]:
    """The eligible *tasks* the service may launch now, and — when every one of them is deferred by the shared
    availability — the service's state (state, reason, wake time); else None. See the module docstring."""
    config, store = coord.config, coord.store
    if not active(config):  # disabled: nothing changes (B5: deferrals recorded while it was active are dropped)
        _note(coord, [], schedules, now)
        return list(tasks), None
    shared = [t for t in tasks
              if covered(coord.runners.get(t.role)) and not local_refusal(coord, t, schedules.get(t.id), now)]
    if not shared:
        _note(coord, [], schedules, now)
        return list(tasks), None
    try:
        complete_clears(store, now=now)
        recover_probes(store, now=now, settled=settled_hook(store, config))  # every component's (B4: a reviewer's)
        record = load(store)
    except StateDirError as exc:
        rest = [t for t in tasks if t not in shared]
        unreadable = Admission(DEFER, "UNREADABLE", f"the shared subscription availability record is unreadable (fail "
                                                    f"closed): {scrub(exc, 200)}")
        _note(coord, [(t, "", unreadable) for t in shared], schedules, now)
        return rest, None if rest else (
            "NEEDS_ATTENTION", f"the shared subscription availability record is unreadable: {scrub(exc, 300)} — no "
                               "Claude Code task starts (fail closed; `worker subscription status`)", None)
    deferred = []
    for task in shared if record.rebuilt_epoch or any(view(s, now).state != AVAILABLE for s in record.scopes.values()) \
            else []:
        scope = scope_for(store, _preliminary(store, coord.runners[task.role]), create=False)
        decision = admission(record.scopes.get(scope), "", now, record.rebuilt_epoch) if scope else None
        if decision is not None and decision.verdict == DEFER:
            deferred.append((task, scope, decision))
    _note(coord, deferred, schedules, now)
    ids = {task.id for task, _scope, _decision in deferred}
    left = [t for t in tasks if t.id not in ids]
    if left or not deferred:
        return left, None
    wakes = [d.until for _t, _s, d in deferred if d.until] + [w for w in (
        _deadline(schedules.get(t.id), config, now) for t, _s, _d in deferred) if w]
    _task, scope, decision = deferred[0]
    return [], ("WAITING", f"{redacted(scope)}: {decision.reason}; deferred (no launch, charge or notice used): "
                           f"{', '.join(sorted(ids))}", min(wakes) if wakes else None)


def _note(coord: Any, deferred: Sequence[tuple[Any, str, Admission]], schedules: Mapping[str, Any],
          now: float) -> None:
    """B5: the tasks the shared availability defers now, for the reports (subscription_deferrals.py)."""
    entries = {}
    for task, scope, decision in deferred:
        rec = schedules.get(task.id)
        window = getattr(rec, "subscription", None) or {}
        local = {"until": iso(rec.next_attempt_at), "deadline": iso(effective_bounds(window, coord.config.worker)[0])} \
            if window.get("pending") else {}
        decided = dataclasses.replace(decision, scope=scope)
        entries[f"task:{task.id}"] = deferral("task", f"{task.id} ({task.role})", decided, now, task=task.id,
                                              local=local)
    note_deferrals(coord.store, "task", entries)


# -- before the write-ahead (service.begin_launch) ---------------------------------------------------------------

def admit_launch(coord: Any, task: Any, launch: int, tag: str, identity: str, now: float) -> Admission | None:
    """The admission of the service's launch *launch* (inside begin_launch's transaction, before anything is spent):
    None when shared availability does not apply (inactive, not covered, no verified identity)."""
    runner = coord.runners.get(task.role)
    if not identity or not covered(runner) or not active(coord.config):
        return None
    _preliminary(coord.store, runner, refresh=identity)  # the next candidate selection sees this fresh identity
    scope = scope_for(coord.store, identity)
    assert scope is not None
    return admit(coord.store, scope, service_holder(task.id, launch), component="task",
                 subject=f"{task.id} launch {launch}", now=now, tags=[[LAUNCH_TAG_ENV, tag]])


# -- the authoritative boundary (inside workspace_hold.launch_gate) --------------------------------------------------

def late_admission(store: Any, config: Any, task: Any, runner: Any, execution: dict[str, Any],  # pylint: disable=too-many-arguments
                   run_tag: str = "", step: str = "") -> None:
    """Right before the CLI starts, under the coordinator lock: return (it may start) or raise SubscriptionDeferredError
    (it must not); see the module docstring. Records `execution["subscription"]` for record_run."""
    if not covered(runner) or not active(config):
        return
    holder, now, scope = launch_holder(task.id, str(execution.get("id"))), CLOCK(), None
    tags = [[RUN_TAG_ENV, run_tag]] if run_tag else []
    try:
        ledger = shared_store(store)  # B5: a subscription smoke launch admits against the operator's state
        scope = scope_for(ledger, verified_identity(runner))
        if scope is None:  # no verified subscription identity: local recovery only
            release_holder(ledger, holder, now=now, reason="the run's login has no verified subscription identity")
            return
        release_holder(ledger, holder, now=now, reason="the run's verified account is another subscription",
                       except_scope=scope)
        decision = admit(ledger, scope, holder, component="task", subject=f"{task.id} ({runner.name})", now=now,
                         tags=tags)
        if decision.verdict == PROBE and not start_probe(ledger, scope, holder, now=now, tags=tags):
            decision = Admission(DEFER, decision.state, "the probe reservation is not this launch's any more")
    except StateDirError as exc:
        decision = Admission(DEFER, "UNREADABLE", f"the shared subscription availability record is unreadable (fail "
                                                  f"closed): {scrub(exc, 200)}")
    if decision.verdict == DEFER:
        store.append_event(DEFERRED_EVENT, task=task.id, role=task.role, runner=runner.name, holder=holder, step=step,
                           scope=scope, until=iso(decision.until), reason=scrub(decision.reason, 300))
        raise SubscriptionDeferredError(f"task {task.id!r} was not started: {decision.reason} (shared subscription "
                                        "availability; no model request was made)")
    run = relative_run(store, execution.get("run_dir"))
    obs_id = observation_id("task", task.id, Path(str(execution.get("run_dir") or "")).name)
    admitted(store, component="task", holder=holder, scope=str(scope), run=run, tag=tags[0] if tags else [],
             model=None, obs_id=obs_id, subject=f"{task.id} ({holder.rpartition(':')[2]})")  # the run's binding
    execution["subscription"] = {"scope": scope, "holder": holder, "run": run, "observation": obs_id}


# -- after the run, in the process that ran the CLI --------------------------------------------------------------------

def task_observation(config: Any, task_id: str, holder: str, run: str, limit: SubscriptionLimit,  # pylint: disable=too-many-arguments
                     observed_at: float, obs_id: str = "", recorded_by: str = "launch") -> dict[str, Any]:
    """The shared observation of a task run's trusted limit."""
    return observation(limit, observed_at, interval_seconds=config.worker.subscription_recheck_interval_seconds,
                       obs_id=obs_id or observation_id("task", task_id, run), component="task",
                       subject=f"{task_id} ({holder.rpartition(':')[2]})", recorded_by=recorded_by)


def record_run(store: Any, config: Any, task: Any, result: Any, execution: Mapping[str, Any]) -> dict[str, Any]:
    """See the module docstring. Returns the fields the task's evidence event carries ({} : nothing applied)."""
    shared = execution.get("subscription") or {}
    scope, holder = shared.get("scope"), shared.get("holder")
    if not scope:
        return {}
    now, fields = CLOCK(), {"scope": scope}
    limit = SubscriptionLimit.from_dict((result.details or {}).get(LIMIT_DETAIL)) if result.status == "failed" else None
    try:
        ledger = shared_store(store)  # B5: where the launch was admitted
        if limit is not None:
            obs = task_observation(config, task.id, holder, Path(str(execution.get("run_dir") or "")).name, limit, now,
                                   str(shared.get("observation") or ""))
            fields.update(observation=obs["id"], observed_epoch=obs["observed_epoch"])
            observe(ledger, scope, obs, now=now, holder=holder)
        elif result.status == "completed":
            release(ledger, scope, holder, "success", now=now)
        else:
            release(ledger, scope, holder, "inconclusive", now=now, reason=f"the run ended {result.status}")
        mark_settled(store, holder, str(shared.get("run") or ""), "limit" if limit else result.status,
                     observation_id=str(fields.get("observation") or ""))
    except CoordinatorError as exc:  # unreadable or busy: the settlement observes it again; gates fail closed meanwhile
        fields["unrecorded"] = scrub(f"{type(exc).__name__}: {exc}", 200)
    return fields


# -- the service's settlement and probe recovery --------------------------------------------------------------------

def _window(events: Sequence[Mapping[str, Any]], task_id: str, launch: int) -> Sequence[Mapping[str, Any]]:
    """The events of launch *launch* of *task_id*: after its `worker-agent-started` marker, before the next one."""
    marked = [i for i, e in enumerate(events) if e.get("kind") == "worker-agent-started"]
    own = [i for i in marked if events[i].get("task") == task_id and events[i].get("launch") == launch]
    if not own:
        return []
    end = next((i for i in marked if i > own[-1]), len(events))
    return events[own[-1]:end]


UNPROVEN = ("critical", "cancelled")  # autonomy's categories whose launch is never reconciled (integrity, a stop)


def settle(coord: Any, task_id: str, outcome: Any, launch: int | None, now: float) -> None:
    """The service settles launch *launch* (service._apply, before its scheduling write); see the module docstring."""
    if launch is None or not active(coord.config):
        return
    store, holder = coord.store, service_holder(task_id, launch)
    try:
        window = _window(store.events(), task_id, launch)
        for event in window:
            limit = SubscriptionLimit.from_dict(event.get(LIMIT_DETAIL))
            if event.get("kind") == TASK_EVIDENCE_EVENT and event.get("observation") and limit is not None \
                    and isinstance(event.get("observed_epoch"), (int, float)) and event.get("scope"):
                obs = task_observation(coord.config, task_id, holder, "", limit, float(event["observed_epoch"]),
                                       str(event["observation"]), "settlement")
                observe(store, str(event["scope"]), obs, now=now, holder=holder)
        if outcome.category not in UNPROVEN and not str(outcome.reason).startswith("watchdog"):
            for run in unsettled(window, lambda e: e.get("holder") == holder):  # its process ended before recording
                recover(store, coord.config, run, now=now)
        release_holder(store, holder, now=now, reason=f"launch {launch} was settled ({outcome.category})")
    except (CoordinatorError, ValueError):  # recover_probes (launch_settled) releases it later; gates fail closed
        return


def launch_settled(store: Any) -> Callable[[Mapping[str, Any]], bool | None]:
    """For recover_probes: True when the service's launch a reservation names is no longer in flight (settled); None
    for any other holder (process liveness alone decides)."""
    def settled(probe: Mapping[str, Any]) -> bool | None:
        holder = str(probe.get("holder") or "")
        task_id, sep, launch = holder.removeprefix("task:").rpartition(":L")
        if not holder.startswith("task:") or not sep or not launch.isdigit():
            return None
        try:
            raw = store.load_record("scheduling", task_id) or {}
        except (CoordinatorError, ValueError):
            return None
        return (raw.get("in_flight") or {}).get("launch") != int(launch)
    return settled


def foreground_deferral(events: Sequence[Mapping[str, Any]], task_id: str) -> dict[str, Any] | None:
    """The shared deferral of a foreground launch of *task_id* (*events*: those since it was spawned) when it made no
    model request at all: a `subscription-deferred` event of its foreground holder and no admitted run (worker.py gives
    the `work` attempt back). None: not deferred, or a step of it ran first."""
    own = [e for e in events if e.get("task") == task_id or str(e.get("holder") or "").startswith(f"task:{task_id}:")]
    found = [e for e in own
             if e.get("kind") == DEFERRED_EVENT and str(e.get("holder")).startswith(f"task:{task_id}:fg:")]
    if not found or any(e.get("kind") == ADMITTED_EVENT for e in own):
        return None
    return {"until": found[-1].get("until"), "reason": scrub(found[-1].get("reason") or "", 300)}


def _review_settled(store: Any, holder: str) -> bool | None:
    """B4: a Worker reviewer attempt's reservation: False while its result is not collected, True once it is (a
    foreground review: None — its own process decides)."""
    tag = holder.removeprefix("review:")
    if not tag.startswith("review-"):
        return None
    try:
        raws = store.list_records("review")
    except (CoordinatorError, OSError, ValueError):
        return None
    return not any(isinstance(entry, dict) and (entry.get("running") or {}).get("tag") == tag
                   for raw in raws for entry in raw.get("entries") or [])


def settled_hook(store: Any, config: Any = None) -> Callable[[Mapping[str, Any]], bool | None]:
    """For subscription_ledger.recover_probes, every component's: has the holder's component settled the reservation's
    launch? (a task launch: `launch_settled`; a Worker reviewer attempt: its result collected; else None). *config*:
    while `github.review` is disabled nobody collects a reviewer's result, so its processes alone decide — waiting for
    the collection would hold every component back for ever."""
    tasks = launch_settled(store)
    collects = config is None or config.github.review.enabled

    def hook(probe: Mapping[str, Any]) -> bool | None:
        holder = str(probe.get("holder") or "")
        if holder.startswith("task:"):
            return tasks(probe)
        return _review_settled(store, holder) if holder.startswith("review:") and collects else None
    return hook


def launch_deferral(events: Sequence[Mapping[str, Any]], launch: Any = None) -> dict[str, Any] | None:
    """The late deferral of launch *launch* (None: the last marker): exactly one `subscription-deferred` event after
    its `worker-agent-started` marker, before the next one, of its task, its runner and its holder."""
    marked = [i for i, e in enumerate(events) if e.get("kind") == "worker-agent-started"]
    own = [i for i in marked if launch is None or events[i].get("launch") == launch]
    if not own:
        return None
    marker, end = events[own[-1]], next((i for i in marked if i > own[-1]), len(events))
    found = [e for e in events[own[-1] + 1:end] if e.get("kind") == DEFERRED_EVENT]
    if len(found) != 1 or (found[0].get("task"), found[0].get("runner"), found[0].get("holder")) != (
            marker.get("task"), marker.get("agent"), service_holder(str(marker.get("task")), marker.get("launch"))):
        return None
    return {"launch": marker.get("launch"), "until": found[0].get("until"), "scope": found[0].get("scope"),
            "reason": scrub(found[0].get("reason") or "", 300)}
