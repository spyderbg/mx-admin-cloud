"""Issue #104 (B4): the Feature Planner and the AI Review under the shared subscription availability
(subscription_ledger.py) — only while it is active (subscription_scope.activation_problem: an explicit opt-in) and only
for a COVERED provider: the component's provider is Claude Code (the planner and the reviewer always run it on the
subscription login, never an API key). W4.7 M4's integration review is never covered (it passes no gate).

  precheck   before anything is counted — no planner attempt, no reviewer attempt, no process, no GitHub request: a
             PRELIMINARY identity (subscription_scope.IdentityCache, D14; the component's own `fresh_identity`) and
             the record decide `defer` (cooling, or another launch holds the probe) or nothing. No write of its own
             beyond the upkeep every component does: pending operator clears completed, abandoned probes released
             (never one whose processes live or whose outcome its component has not judged yet: `settled_hook`).
             An unreadable record defers (fail closed); no verified identity keeps local recovery only.
  Gate       ONE covered run (a planner run, a reviewer attempt). `admit` is the AUTHORITATIVE boundary: inside
             ClaudeCodePlanner.plan / ClaudeCodeReviewer.review, after THEIR fresh login check (`claude auth status`
             for exactly this run) and right before the CLI starts: `allow`, or `probe` — reserved and started in one
             write for this process and the run's process tags (the planner's CLI carries FC_RUN_TAG, a Worker
             reviewer's FC_REVIEW_RUN) — then the run's durable binding (subscription_runs.admitted); `defer` writes
             a `subscription-deferred` event and the run returns `deferred` (planner) / `cancelled` with
             `details["shared_deferral"]` (reviewer: readable by older code as a given-back attempt). Nothing started,
             so the caller gives the attempt back; it never counts as a failure, a limit notice or a recheck.
             `record` — right after the CLI ended, before the component's own record (ledger first): the run's
             trusted limit (its own `details["subscription_limit"]`, Issues #96 / W4.8.2) becomes the observation,
             ending the run's probe; the Worker's reviewer PROCESS records it itself, at once, before `result.json`.
             `settle` — `success` only once the component validated the output (a plan or an operator question the
             validation accepted; a review answer review_result.validate_output accepted — REQUEST_CHANGES included),
             else `inconclusive`: cancellation, timeout, malformed or refused output, unrelated failures. A success
             resolves only the generation its probe was authorized against (subscription_ledger.release).
  reconcile  at the start of a planning pass / review step or run (under its own lock): an admitted run of the
             component that never settled and whose processes are gone (its process died) is recovered from its own
             CLI output (subscription_runs.recover) and its reservation released — never as a success.
  deadline   a component's own subscription wait ends at its first notice plus its `subscription_max_wait_seconds`
             (subscription_limit.next_wait); a shared deferral never extends it: once it has passed while the shared
             availability still defers, the request ends in its existing operator-attention outcome without a model
             request (intake_plan: plan attention; review.py: ERROR).

Time: each Gate uses its component's clock (CLOCK: the reviewer process and the defaults).
"""

from __future__ import annotations

import dataclasses
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import CoordinatorError
from .subscription_availability import DEFER, PROBE, Admission, admission, observation, observation_id
from .subscription_ledger import (
    admit, complete_clears, load, observe, recover_probes, release, release_holder, scope_for, start_probe,
)
from .subscription_limit import LIMIT_DETAIL, SubscriptionLimit, iso, scrub
from .subscription_runs import admitted, recover_runs, relative_run, settled
from .subscription_scope import IdentityCache
from .supervisor import RUN_TAG_ENV
from .task_availability import DEFERRED_EVENT, active, settled_hook

CLOCK: Callable[[], float] = time.time  # pylint: disable=invalid-name  # the tests set it
DEFERRAL_DETAIL = "shared_deferral"       # a run's details: why the shared availability deferred it (nothing started)
OBSERVATION_DETAIL = "subscription_observation"  # a reviewer result's details: {scope, observation} it recorded
_PRELIMINARY = IdentityCache()
_PENDING: dict[tuple[str, str], str] = {}  # (state root, holder) → why: releases that could not be written yet


def covered(config: Any, component: str) -> bool:
    """*component* (`planning` | `review`) is covered under *config* (see the module docstring)."""
    from .providers import CliRunnerProfile, ProviderKind  # pylint: disable=import-outside-toplevel
    if not active(config):
        return False
    github = config.github
    provider = github.planning.provider if component == "planning" else github.review.provider
    profile = config.providers.get(provider)
    return isinstance(profile, CliRunnerProfile) and profile.kind is ProviderKind.CLAUDE_CODE


def forget_identities() -> None:
    """Drop every preliminary identity (a deferral the authoritative check found; the tests)."""
    _PRELIMINARY.forget()


def _retry_pending(store: Any, now: float) -> None:
    for (root, holder), why in list(_PENDING.items()):
        if root == str(store.root):
            release_holder(store, holder, now=now, reason=why)
            _PENDING.pop((root, holder), None)


def precheck(store: Any, config: Any, component: str, source: Callable[[], Any], now: float) -> Admission | None:
    """The preliminary check of a covered launch (see the module docstring): a `defer` Admission, or None. *source*
    makes the component's planner or reviewer (only when covered); its `fresh_identity` is the preliminary identity."""
    if not covered(config, component):
        return None
    fresh = getattr(source(), "fresh_identity", None)
    identity = _PRELIMINARY.get(f"{store.root}\0{component}", lambda: str(fresh() or "")) if callable(fresh) else ""
    if not identity:
        return None
    try:
        _retry_pending(store, now)
        complete_clears(store, now=now)
        recover_probes(store, now=now, settled=settled_hook(store, config))
        scope = scope_for(store, identity, create=False)
        record = load(store)
    except CoordinatorError as exc:
        return Admission(DEFER, "UNREADABLE", f"the shared subscription availability record is unreadable (fail "
                                              f"closed): {scrub(exc, 200)}")
    decision = admission(record.scopes.get(scope), "", now, record.rebuilt_epoch) if scope else None
    return dataclasses.replace(decision, scope=scope) if decision is not None and decision.verdict == DEFER else None


def passed(wait: Mapping[str, Any] | None, max_wait_seconds: float, now: float) -> bool:
    """The component's own subscription wait *wait* reached its maximum (first notice + *max_wait_seconds*)."""
    since = (wait or {}).get("since_epoch")
    return isinstance(since, (int, float)) and not isinstance(since, bool) and now > float(since) + max_wait_seconds


def reconcile(store: Any, config: Any, component: str, *, now: float) -> dict[str, str]:
    """See the module docstring: {holder: outcome} of the runs reconciled."""
    if not covered(config, component):
        return {}
    hook = settled_hook(store)
    try:
        done = recover_runs(store, config, now=now, accept=lambda e: e.get("component") == component
                            and hook({"holder": e.get("holder")}) is not False)
        for holder in done:
            release_holder(store, holder, now=now, reason="its run ended without settling (its process ended)")
    except (CoordinatorError, OSError, ValueError):
        return {}
    return done


@dataclass
class Gate:  # pylint: disable=too-many-instance-attributes
    """One covered planner run or reviewer attempt (see the module docstring)."""

    store: Any
    config: Any
    component: str
    holder: str
    subject: str
    binding: str                        # the observation id's binding: the plan record or the review entry
    tags: list[list[str]]               # THIS run's process tags (its CLI carries them)
    env: dict[str, str] = field(default_factory=dict)  # added to the CLI's environment (its run tag)
    clock: Callable[[], float] = field(default=lambda: CLOCK())  # pylint: disable=unnecessary-lambda  # read when called
    scope: str = ""
    run: str = ""
    obs_id: str = ""
    marked: bool = False                # its settled marker is written (one per run)

    def admit(self, check: Any, run_dir: Path, model: str) -> str:
        """'' : the run may start (or no shared check applies); else why it must not (nothing was started)."""
        now, scope = self.clock(), None
        identity = str(getattr(check, "identity", "") or "") if getattr(check, "ok", False) is True else ""
        try:
            with self.store.transaction():
                scope = scope_for(self.store, identity)
                if scope is None:  # no verified subscription identity: local recovery only
                    return ""
                decision = admit(self.store, scope, self.holder, component=self.component, subject=self.subject,
                                 now=now, tags=self.tags)
                if decision.verdict == PROBE and not start_probe(self.store, scope, self.holder, now=now,
                                                                 tags=self.tags):
                    decision = Admission(DEFER, decision.state, "the probe reservation is not this run's any more")
                if decision.verdict != DEFER:
                    self.scope, self.run = scope, relative_run(self.store, run_dir)
                    self.obs_id = observation_id(self.component, self.binding, Path(run_dir).name)
                    admitted(self.store, component=self.component, holder=self.holder, scope=scope, run=self.run,
                             tag=self.tags[0] if self.tags else [], model=model, obs_id=self.obs_id,
                             subject=self.subject)
                    return ""
        except CoordinatorError as exc:
            decision = Admission(DEFER, "UNREADABLE", f"the shared subscription availability record could not be "
                                                      f"read (fail closed): {scrub(exc, 200)}")
            self.scope = ""
            self.settle("inconclusive", "its admission could not be completed", mark=False)  # a reservation it made
        try:
            with self.store.transaction():
                self.store.append_event(DEFERRED_EVENT, component=self.component, holder=self.holder, scope=scope,
                                        until=iso(decision.until), reason=scrub(decision.reason, 300))
        except (CoordinatorError, OSError):  # not even the event could be written: the run still does not start
            pass
        return f"{decision.reason} (shared subscription availability; no model request was made)"

    def record(self, details: Mapping[str, Any]) -> dict[str, Any] | None:
        """The run's trusted limit → the shared observation, ending its probe (ledger first), then its marker.
        Returns {scope, observation} (with `unrecorded` when it could not be written: the settlement retries)."""
        limit = SubscriptionLimit.from_dict((details or {}).get(LIMIT_DETAIL)) if self.scope else None
        if limit is None:
            return None
        now = self.clock()
        obs = observation(limit, now, interval_seconds=self.config.worker.subscription_recheck_interval_seconds,
                          obs_id=self.obs_id, component=self.component, subject=self.subject, recorded_by="run")
        shared: dict[str, Any] = {"scope": self.scope, "observation": obs}
        try:
            observe(self.store, self.scope, obs, now=now, holder=self.holder)
            settled(self.store, self.holder, self.run, "limit", observation_id=self.obs_id)
            self.marked = True
        except CoordinatorError as exc:
            shared["unrecorded"] = scrub(f"{type(exc).__name__}: {exc}", 200)
        return shared

    def observe_again(self, shared: Any) -> None:
        """The settlement's idempotent re-observation of what the run recorded (or could not)."""
        if not isinstance(shared, Mapping) or not shared.get("scope") \
                or not isinstance(shared.get("observation"), dict):
            return
        try:
            observe(self.store, str(shared["scope"]), shared["observation"], now=self.clock(), holder=self.holder)
            if shared.get("unrecorded") and self.run:  # the run itself could not mark it
                settled(self.store, self.holder, self.run, "limit", observation_id=str(shared["observation"].get("id")),
                        by="settlement")
            self.marked = True
        except (CoordinatorError, ValueError):
            return

    def settle(self, outcome: str, reason: str = "", *, mark: bool = True) -> None:
        """`success` (validated output) or `inconclusive`: the run's probe ends, whatever its scope, then its marker
        (*mark* False: the run's result was never seen — its output stays for `reconcile`). A release that cannot be
        written now is retried (inconclusive) by the next precheck."""
        now = self.clock()
        try:
            with self.store.transaction():
                record = load(self.store)
                for scope_id, scope in record.scopes.items():
                    if (scope["probe"] or {}).get("holder") == self.holder:
                        release(self.store, scope_id, self.holder, outcome, now=now, reason=reason)
                if self.run and mark and not self.marked:
                    settled(self.store, self.holder, self.run, outcome)
                self.marked = self.marked or mark
        except CoordinatorError:
            _PENDING[(str(self.store.root), self.holder)] = f"its run ended ({outcome}) but could not be released then"


def gate_for(store: Any, config: Any, component: str, binding: str, subject: str, *,  # pylint: disable=too-many-arguments
             tag: tuple[str, str] | None = None, clock: Callable[[], float] | None = None) -> Gate | None:
    """The Gate of one covered run (None: not covered). *tag*: a Worker reviewer attempt's (FC_REVIEW_RUN, value) — its
    process and CLI carry it already; otherwise the run gets its own FC_RUN_TAG."""
    if not covered(config, component):
        return None
    own = f"{component[:4]}-{secrets.token_hex(8)}"
    name, value = tag or (RUN_TAG_ENV, own)
    holder = f"review:{value}" if tag else f"{component}:{binding}:{own}"
    return Gate(store, config, component, holder, subject, binding, [[name, value]],
                env={} if tag else {RUN_TAG_ENV: own}, **({"clock": clock} if clock is not None else {}))


def closing(store: Any, config: Any, running: Mapping[str, Any], tag_env: str, clock: Callable[[], float]) -> Gate:
    """The Worker's view of its reviewer attempt's Gate (*tag_env*: FC_REVIEW_RUN) when it collects the result."""
    tag = str(running.get("tag") or "")
    return Gate(store, config, "review", f"review:{tag}", "", "", [[tag_env, tag]],
                run=relative_run(store, running.get("run_dir")), clock=clock)
