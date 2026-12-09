"""Issue #102: the Worker service's side of a task's launch identity and budgets (task_budget.py is the policy).

  begin_launch    the write-ahead, BEFORE the agent can start: a due repair agent counted in its attempt (W4.8.1), the
                  next launch number (the launch identity: never decremented, reused or reset), charged to the ordinary
                  budget, and `in_flight` with the launch's baseline — what it may change only by making progress
  recovery_record a task's scheduling record with its recovery window brought up to date (task_budget.update_window)
                  before the service decides anything from it — every cycle and right before a launch: a legacy
                  pending retry migrated, bounds the configuration shortens persisted (never extended again)
  launch_refusal  right before a launch: the ordinary budget (a due repair agent: its attempt's own), then a pending
                  subscription retry the recovery policy in force no longer allows (task_budget.pending_problem)
  with_progress   at settlement of a subscription limit: whether the launch kept its workspace outside the task's
                  authorized paths unchanged, and whether it made progress (the feature branch, the task's checkpoints)
                  since its baseline — a launch that changed the one or made the other keeps its ordinary charge. An
                  unexplained change outside its paths (no concurrent role's: W2 attribution) is an integrity failure
                  instead: CRITICAL, operator attention, never recovered automatically. Uncommitted edits within its
                  authorized paths are neither: they stay for the next launch (W3)
  finish_retry    crash consistency: the settlement is written to the scheduling record BEFORE the task's FAILED →
                  READY transition; a crash between the two is completed here, once, on the next cycle
  preflight       before a launch (moved here from service.py, Issue #104): its CLI and subscription login (never an
                  API key) — no model request — returning the fresh verified identity of that login for the shared
                  admission, and a multi-step task's checkpoint consistency (`checkpoint_problem`)

Issue #104: begin_launch consults the shared subscription availability (task_availability.admit_launch) in the SAME
transaction, BEFORE anything is counted: a deferral writes nothing; a probe reservation precedes the write-ahead.
with_progress also judges a launch deferred after its write-ahead (task_budget.DEFERRED).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping

from .autonomy import CRITICAL, TRANSIENT, Outcome, Scheduling, load_scheduling
from .checkpoints import classify_uncommitted, inspect
from .errors import CoordinatorError, GitConfigExecutionError, StateDirError
from .model import FeatureState, TaskState, transition_task, utc_now
from .repair import launch_refusal as budget_refusal
from .repair_record import count_launch
from .subscription_availability import DEFER, PROBE
from .subscription_ledger import release_holder
from .subscription_limit import iso, scrub
from .task_availability import admit_launch, service_holder
from .task_budget import (
    DEFERRED, PROGRESS, REFUSED, SUBSCRIPTION, WORKSPACE, ordinary_used, pending_problem, trusted_limit, update_window,
    window_outdated,
)

__all__ = ["begin_launch", "checkpoint_problem", "finish_retry", "launch_refusal", "ordinary_used", "preflight",
           "recovery_record", "with_progress"]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _checkpoints(store: Any, task_id: str) -> str:
    raw = store.load_record("checkpoints", task_id) or {}
    return _digest([[c.get("id"), c.get("status")] for c in raw.get("checkpoints") or [] if isinstance(c, dict)])


def _content(target: Path) -> str | None:
    """A file's identity by content (None: absent) — never following a link nor opening a non-regular file."""
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return "link: " + os.readlink(target)
    return hashlib.sha256(target.read_bytes()).hexdigest() if stat.S_ISREG(mode) else f"type {stat.S_IFMT(mode):o}"


def _outside(coord: Any, task: Any) -> tuple[dict[str, str], dict[str, str]]:
    """The uncommitted files outside the task's authorized paths by content, per owning role ('': unowned): {owner:
    digest of its files}, and {path: owner} of those that could not be read. The task's own (authorized) uncommitted
    files are not part of it."""
    found, groups, unreadable = classify_uncommitted(coord, task), {}, {}
    for path in sorted({*found["other_roles"], *found["unowned"]}):
        owner = coord.policy.owner_of(path) or ""
        try:
            entry = _content(coord.root / path)
        except OSError as exc:
            entry, unreadable[path] = f"unreadable: {type(exc).__name__}", owner
        groups.setdefault(owner, []).append([path, entry])
    return {owner: _digest(files) for owner, files in groups.items()}, unreadable


def _paths(owner: str) -> str:
    return f"{owner}'s paths" if owner else "unowned paths"


def launch_baseline(coord: Any, task: Any, head: str, repair: bool) -> dict[str, Any]:
    """What a launch may change only by making progress — the feature branch head and the task's checkpoints — and
    what it must leave unchanged — the uncommitted files outside its authorized paths — taken right before its
    write-ahead (no agent of the checkout runs then), with what W2 attribution needs (workflow._concurrent_roles):
    the event mark and the other roles already holding a claim."""
    store = coord.store
    holding = sorted({r for r in (c.get("role") for c in store.list_claims().values()) if r and r != task.role})
    return {"head": head, "checkpoints": _checkpoints(store, task.id), "outside": _outside(coord, task)[0],
            "mark": len(store.events()), "coincident": holding, "repair": repair}


def launch_changes(coord: Any, task: Any, baseline: Mapping[str, Any]) -> tuple[dict[str, list[str]], list[str]]:
    """What the launch changed since *baseline*: ({WORKSPACE: why its workspace outside the task's authorized paths is
    not verified unchanged, PROGRESS: why it made progress — a commit, a checkpoint recorded or settled} ([]: none),
    the owners of the paths outside it whose uncommitted files changed unexplained — no role that ran concurrently
    (W2 attribution, the workflow's own rule) explains them: an integrity failure). Uncommitted edits within its
    authorized paths are none of these. Fail-closed, never an integrity failure: an uninspectable checkout (WORKSPACE
    only; progress unknown), a file outside that cannot be read, an incomplete baseline, a concurrent role's change."""
    try:
        branch = coord.store.load_feature(task.feature_id).branch
        head = coord.git.rev_parse(f"refs/heads/{branch}")
        checkpoints = _checkpoints(coord.store, task.id)
        outside, unreadable = _outside(coord, task)
        before, mark, holding = baseline.get("outside"), baseline.get("mark"), baseline.get("coincident")
        complete = isinstance(before, dict) and isinstance(mark, int) and isinstance(holding, list)
        concurrent = coord._concurrent_roles(mark, task.role, set(holding)) if complete else set()  # pylint: disable=protected-access
    except (CoordinatorError, OSError, subprocess.SubprocessError) as exc:
        return {WORKSPACE: [scrub(f"the checkout could not be inspected: {exc}", 300)]}, []
    progress = [f"the feature branch moved ({str(baseline.get('head'))[:12]} → {head[:12]})"
                if head != baseline.get("head") else "",
                "a checkpoint was recorded or settled (a step completed)" if checkpoints != baseline.get("checkpoints")
                else ""]
    changed = {o for o in {*before, *outside} if before.get(o) != outside.get(o)} if complete else set()
    changed -= set(unreadable.values())  # unverifiable, not proven changed: the exemption is refused (below)
    theirs, ours = sorted(changed & concurrent), sorted(changed - concurrent)
    workspace = ["its workspace baseline is incomplete" if not complete else "",
                 f"files outside its authorized paths could not be read: {sorted(unreadable)[:10]}" if unreadable
                 else "",
                 f"files of a concurrently running role changed: {', '.join(map(_paths, theirs))}" if theirs else "",
                 f"uncommitted files outside its authorized paths changed: {', '.join(map(_paths, ours))}" if ours
                 else ""]
    return {WORKSPACE: [w for w in workspace if w], PROGRESS: [p for p in progress if p]}, [_paths(o) for o in ours]


def begin_launch(coord: Any, task: Any, head: str, *, instance: str, worker_id: str,  # pylint: disable=too-many-arguments
                 per_attempt: int, identity: str = "", now: float | None = None) -> tuple[int, str] | None:
    """The write-ahead, BEFORE the agent can start: a due repair agent counted in its attempt (W4.8.1), the next launch
    identity (never reused), charged to the ordinary budget, and `in_flight` with its baseline. None: the repair attempt
    ended or used up its launches meanwhile, or (Issue #104) the shared subscription availability defers the launch —
    decided first, in the same transaction, from the preflight's fresh *identity*: nothing is counted, charged or
    reserved then. Returns (launch, process tag)."""
    store = coord.store
    repair = store.load_feature(task.feature_id).state is FeatureState.REVIEW  # W4.8.1: only a repair agent runs then
    baseline = launch_baseline(coord, task, head, repair)
    with store.transaction():
        upcoming = load_scheduling(store, task).launches + 1
        moment = time.time() if now is None else now
        try:
            shared = admit_launch(coord, task, upcoming, f"{instance}.{upcoming}", identity, moment)
        except StateDirError as exc:  # unreadable shared state: fail closed, nothing is spent
            store.append_event("worker-subscription-deferred", task=task.id, reason=scrub(exc, 300))
            return None
        if shared is not None and shared.verdict == DEFER:
            store.append_event("worker-subscription-deferred", task=task.id, reason=shared.reason,
                               until=iso(shared.until))
            return None
        if not count_launch(store, task, per_attempt):
            if shared is not None and shared.verdict == PROBE:  # its reservation ends with the launch that never was
                release_holder(store, service_holder(task.id, upcoming), now=moment,
                               reason="its repair attempt ended before the launch")
            return None
        rec = load_scheduling(store, task)
        rec.launches += 1
        launch, tag = rec.launches, f"{instance}.{rec.launches}"
        rec.in_flight = {"launch": launch, "instance": instance, "started_at": utc_now(), "tag": tag,
                         "worker_id": worker_id, "baseline": baseline}
        store.save_record("scheduling", rec)
    return launch, tag


def with_progress(coord: Any, task_id: str, outcome: Any, launch: int | None) -> Any:
    """For a subscription limit of the launch in flight that has a baseline (launch_changes): an integrity failure
    (CRITICAL: operator attention, no automatic recovery, the ordinary charge kept) when uncommitted files outside the
    task's authorized paths changed unexplained — structured or legacy evidence alike; else, for a trusted limit,
    *outcome* with `evidence[WORKSPACE]` and `evidence[PROGRESS]`. Unchanged otherwise (then it is never exempted)."""
    if launch is None or outcome.category not in (SUBSCRIPTION, DEFERRED):
        return outcome
    flight = (coord.store.load_record("scheduling", task_id) or {}).get("in_flight") or {}
    baseline = flight.get("baseline") if flight.get("launch") == launch else None
    if not isinstance(baseline, dict):
        return outcome
    task = coord.store.load_task(task_id)
    changes, unexplained = launch_changes(coord, task, baseline)
    if unexplained:
        return Outcome(CRITICAL, f"unexplained changes outside {task.role}'s paths: uncommitted files of "
                                 f"{', '.join(unexplained)} changed during the launch (they were uncommitted before "
                                 f"it); its {outcome.category} outcome is not recovered automatically",
                       evidence=changes)
    if outcome.category == SUBSCRIPTION and trusted_limit(outcome) is None:
        return outcome
    return dataclasses.replace(outcome, evidence={**outcome.evidence, **changes})


def recovery_record(store: Any, task: Any, config: Any, now: float) -> Scheduling:
    """*task*'s scheduling record with its recovery window up to date (task_budget.update_window: a legacy pending retry
    migrated with the event log's evidence, bounds the configuration shortens written into the window), persisted in
    one write when anything changed — before the service decides anything from it (service._schedules: every cycle,
    before a launch, and at startup). A record with nothing to bring up to date is not written."""
    rec = load_scheduling(store, task)
    if not window_outdated(rec, config):
        return rec
    with store.transaction():
        rec = load_scheduling(store, task)
        if update_window(rec, config, now, store.events()):
            store.save_record("scheduling", rec)
    return rec


def launch_refusal(coord: Any, task: Any, rec: Any, config: Any, now: float) -> Outcome | None:
    """Right before the service launches *task* (*rec*: up to date, recovery_record): None, or the autonomy.Outcome that
    refuses it — the ordinary budget (repair.launch_refusal: a due repair agent's own budget instead), then a pending
    subscription retry the recovery policy in force no longer allows (task_budget.pending_problem: SUBSCRIPTION
    attention, never started; REFUSED: it uses no launch identity, charge, notice or failure count)."""
    refused = budget_refusal(coord, task, ordinary_used(rec), config.max_launches_per_task)
    problem = pending_problem(rec, config, now) if refused is None else ""
    return Outcome(SUBSCRIPTION, problem, evidence={REFUSED: True}) if problem else refused


def finish_retry(store: Any, task: Any, rec: Any) -> bool:
    """Complete a settlement a crash interrupted after its scheduling record was written: a FAILED task whose record
    schedules a retry (a transient or subscription wait, no attention, nothing in flight) is made READY. True if so."""
    def due(task_now: Any, rec_now: Any) -> bool:
        return task_now.state is TaskState.FAILED and not rec_now.in_flight and not rec_now.attention \
            and rec_now.next_attempt_at is not None and (rec_now.waiting or {}).get("category") in ("transient",
                                                                                                    SUBSCRIPTION)
    if not due(task, rec):
        return False
    with store.transaction():
        current = store.load_task(task.id)
        fresh = load_scheduling(store, current)
        if not due(current, fresh):
            return False
        category = fresh.waiting["category"]
        transition_task(current, TaskState.READY, f"worker service: retry scheduled after a {category} failure "
                                                  "(an interrupted settlement completed)")
        store.save_task(current)
        store.append_event("worker-settlement-completed", task=task.id, category=category,
                           next_attempt_at=iso(fresh.next_attempt_at))
    return True


def checkpoint_problem(coord: Any, task: Any) -> Outcome | None:
    """W3 consistency of a multi-step task's checkpoints (an unreadable record is CRITICAL for this task only)."""
    try:
        conflicts = inspect(coord, task.id).conflicts
    except GitConfigExecutionError:  # the checkout's problem (workspace_problems: NEEDS_ATTENTION), not the task's
        return None
    except CoordinatorError as exc:
        return Outcome(CRITICAL, f"checkpoint state unreadable: {exc}")
    return Outcome(CRITICAL, "recovery conflict: " + "; ".join(conflicts)) if conflicts else None


def preflight(coord: Any, config: Any, task: Any) -> tuple[Outcome | None, str]:
    """Before an agent may start: its CLI and subscription login (never an API key), and the task's checkpoint
    consistency — no model request. Returns (the refusal or None, the verified identity of that login — Issue #104:
    '' unless the native backend's check established it)."""
    runner, identity = coord.runners.get(task.role), ""
    if hasattr(runner, "probe"):  # the real Claude Code / Codex runners (mocks and remote runners: no CLI)
        from .launchers import probe_runner  # pylint: disable=import-outside-toplevel
        from .native_backend import check_subscription, native_environment  # pylint: disable=import-outside-toplevel
        profile = config.provider_for(task.role)
        probe = probe_runner(profile)
        if not probe.ok:
            if not probe.resolved:
                return Outcome(TRANSIENT, probe.error or f"{profile.executable} is not installed"), ""
            return Outcome(CRITICAL, probe.error or f"{probe.resolved} lacks required flags "
                                                    f"{list(probe.missing_flags)}"), ""
        if config.runtime.execution_backend == "native-cli":
            auth = check_subscription(profile.kind, probe.resolved, native_environment())
            if not auth.ok:
                return Outcome(CRITICAL, f"subscription authentication: {auth.method} — {auth.detail}"), ""
            identity = auth.identity
    return (checkpoint_problem(coord, task) if task.steps else None), identity
