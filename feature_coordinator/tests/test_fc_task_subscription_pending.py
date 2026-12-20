"""Issue #102 (PR #103 review): a pending task subscription retry under the recovery policy in force; legacy records.

Finding 1: right before an agent would start, a pending subscription retry is checked against the whole policy in
force (task_budget.pending_problem): recovery disabled (`worker.retry.enabled`, `worker.retry.subscription.enabled`),
the recheck it would be beyond `max_rechecks` (the last permitted one still starts), the window's deadline. Bounds the
configuration shortens are written into the window every cycle (task_launch.recovery_record), so a restart with a
larger configuration never extends them. Finding 2: a pre-#102 record with a pending subscription retry gets its window
from durable evidence (its history, the event log, its wait) before that retry can start; a first notice that cannot
be established never gets a fresh window. A refused retry uses no launch identity, ordinary charge, subscription
notice or failure count; status, health and attention say why. Tasks without a pending subscription retry are
unaffected.

No model, no subscription use, deterministic clocks (the autonomy rig, as test_fc_task_subscription_budget.py).
"""

# pylint: disable=missing-function-docstring,redefined-outer-name

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from feature_coordinator.autonomy import (
    OPERATOR_ACTIONS, SUBSCRIPTION, TRANSIENT, Outcome, Scheduling, apply_outcome, write_control,
)
from feature_coordinator.service_commands import health_report
from feature_coordinator.cli import main as cli_main
from feature_coordinator.model import TaskState
from feature_coordinator.store import atomic_write_json
from feature_coordinator.subscription_limit import iso
from feature_coordinator.task_budget import (
    REFUSED, budget_line, legacy_window, ordinary_used, pending_problem, update_window, window_outdated,
)
from feature_coordinator.workflow import TaskSpec

from test_fc_autonomy import T0, Rig, long_waits, state_is, task_with
from test_fc_task_subscription import RETRY, TASK, cli_rig, limited
from test_fc_task_subscription_budget import (
    DAY, HOUR, LEGACY_FIELDS, RECHECK, legacy_record, started_launches, structured, window, without_progress, worker,
)

API = TaskSpec("api", "backend", "API")
TRANSIENT_WAIT = {"category": TRANSIENT, "reason": "t", "since": iso(T0 - 300), "until": iso(T0 + 600)}


def waiting_rig(repo: Path, state_dir: Path, limits: int = 1, **config: Any) -> Rig:
    """A task that hit *limits* subscription limits without a reliable reset (each exempt) and now waits for its
    retry: recheck *limits*, due RECHECK after the last notice (notices at T0, T0 + 900, ...)."""
    rig = cli_rig(repo, state_dir, config=long_waits(**config), plan={TASK: [limited(None)] * limits})
    rig.activate(API)
    rig.service(until=lambda svc: len(rig.log) >= limits and state_is("WAITING")(svc), max_cycles=10 * limits).run()
    rec = rig.sched(TASK)
    assert (rec.launches, rec.subscription["notices"], rec.subscription["pending"]) == (limits, limits, True)
    return rig


def consumed(rig: Rig) -> dict[str, Any]:
    """Everything a refused retry must leave unchanged."""
    rec = rig.sched(TASK)
    return {"launches": rec.launches, "started": started_launches(rig), "runs": len(rig.log), "exempt": rec.exempt,
            "ordinary": ordinary_used(rec), "notices": (rec.subscription or {}).get("notices"),
            "attempts": dict(rec.attempts)}


def assert_refused(rig: Rig, before: dict[str, Any], *why: str) -> None:
    """No agent started and nothing was consumed; the task needs an operator (SUBSCRIPTION) and says why."""
    rec = rig.sched(TASK)
    assert consumed(rig) == before
    assert rec.attention["category"] == SUBSCRIPTION and all(w in rec.attention["reason"] for w in why), rec.attention
    assert rec.next_attempt_at is None and rec.subscription["pending"] is False and rec.in_flight is None
    assert rec.history[-1]["launch"] is None and "charge" not in rec.history[-1]
    assert rig.events("worker-attention-required")[-1]["launch"] is None


# -- Finding 1: the policy in force, right before the launch ---------------------------------------------------------

@pytest.mark.parametrize("disabled", [{"subscription_enabled": False}, {"retry_enabled": False}],
                         ids=["subscription-recovery-disabled", "retry-policy-disabled"])
def test_disabling_recovery_while_a_task_waits_starts_no_agent_after_a_restart(repo: Path, state_dir: Path,
                                                                                disabled: dict[str, bool]) -> None:
    rig = waiting_rig(repo, state_dir)
    before = consumed(rig)
    rig.config = long_waits(**disabled)  # the operator disables recovery while the task waits, and restarts
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert_refused(rig, before, "subscription recovery was disabled (worker.retry.enabled / "
                                "worker.retry.subscription.enabled) while a retry was pending")
    rig.clock.now += 8 * DAY
    rig.config = long_waits()  # enabling it again later restarts nothing: the operator decides (reset-retries)
    rig.service(max_cycles=5).run()
    assert consumed(rig) == before and rig.sched(TASK).attention


@pytest.mark.parametrize("max_rechecks", [2, 3], ids=["below-the-pending-recheck", "exactly-the-last-recheck"])
def test_a_reduced_recheck_budget_refuses_the_pending_retry_but_not_the_last_permitted_one(repo: Path, state_dir: Path,
                                                                                         max_rechecks: int) -> None:
    rig = waiting_rig(repo, state_dir, limits=3)  # three notices: the pending retry is recheck 3
    before = consumed(rig)
    rig.config = long_waits(subscription_max_rechecks=max_rechecks)
    if max_rechecks == 2:
        rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
        assert_refused(rig, before, "the pending retry would be recheck 3, beyond worker.retry.subscription."
                                    "max_rechecks (2)")
        assert window(rig)["max_rechecks"] == 2
        return
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()  # the last permitted recheck runs, and recovers
    rec = rig.sched(TASK)
    assert started_launches(rig) == [1, 2, 3, 4] and rig.task(TASK).state is TaskState.VERIFIED and not rec.attention
    assert (rec.subscription["notices"], rec.subscription["max_rechecks"], rec.subscription["pending"]) == (3, 3, False)


def test_shortened_bounds_are_persisted_and_a_longer_configuration_never_extends_them(repo: Path,
                                                                                     state_dir: Path) -> None:
    rig = waiting_rig(repo, state_dir)
    assert (window(rig)["deadline_epoch"], window(rig)["max_rechecks"]) == (T0 + 7 * DAY, 36)
    before = consumed(rig)
    write_control(rig.coord.store, pause=True)  # nothing may start meanwhile
    rig.config = long_waits(subscription_max_wait_seconds=2 * HOUR, subscription_max_rechecks=4)
    rig.service(max_cycles=2).run()  # a restart with the shorter bounds writes them into the window
    assert (window(rig)["deadline_epoch"], window(rig)["deadline"], window(rig)["max_rechecks"]) == (
        T0 + 2 * HOUR, iso(T0 + 2 * HOUR), 4)
    assert consumed(rig) == before and window(rig)["pending"] is True
    rig.config = long_waits()  # the original, longer configuration again; restarted after the shortened deadline
    write_control(rig.coord.store, pause=False)
    rig.clock.now = T0 + 2 * HOUR + 1
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert_refused(rig, before, f"the subscription recovery window ended {iso(T0 + 2 * HOUR)}")
    assert (window(rig)["deadline_epoch"], window(rig)["max_rechecks"]) == (T0 + 2 * HOUR, 4)


def test_a_deadline_shortened_before_the_retry_time_is_reported_at_once_and_refused(repo: Path,
                                                                                   state_dir: Path) -> None:
    rig = cli_rig(repo, state_dir, plan={TASK: [limited()]})  # a reliable reset: the retry at RESET + 60 s
    rig.activate(API)
    rig.service(until=state_is("WAITING"), max_cycles=10).run()
    assert rig.sched(TASK).next_attempt_at == RETRY == T0 + 2 * HOUR + 60
    before = consumed(rig)
    rig.config = long_waits(subscription_max_wait_seconds=HOUR)  # the deadline now lies before the retry's time
    task = health_report(rig.coord.store, rig.config, T0 + 1)["tasks"][0]
    assert task["status"] == "needs-attention" and f"the pending retry ({iso(RETRY)}) lies beyond the subscription " \
                                                   f"recovery deadline {iso(T0 + HOUR)}" in task["reason"]
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()  # at the retry's time: refused
    assert_refused(rig, before, f"the subscription recovery window ended {iso(T0 + HOUR)}")
    assert window(rig)["deadline_epoch"] == T0 + HOUR


def test_a_refused_retry_uses_no_launch_identity_charge_notice_or_failure(repo: Path, state_dir: Path) -> None:
    rig = waiting_rig(repo, state_dir, limits=2)
    before = consumed(rig)
    assert (before["exempt"], before["ordinary"], before["attempts"]) == ([1, 2], 0, {SUBSCRIPTION: 2})
    rig.config = long_waits(subscription_enabled=False)
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    assert_refused(rig, before, "disabled")
    assert [e["launch"] for e in rig.events("worker-agent-started")] == [1, 2]
    base = ["--repo", str(rig.coord.root), "--state-dir", str(rig.coord.store.root)]
    assert cli_main([*base, "worker", "reset-retries", TASK, "--apply"]) == 0
    rig.config = long_waits()
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert started_launches(rig) == [1, 2, 3]  # the refusal took no launch number: the next launch is 3
    assert rig.task(TASK).state is TaskState.VERIFIED


def test_status_health_and_attention_report_a_refused_retry(repo: Path, state_dir: Path,
                                                            capsys: pytest.CaptureFixture[str],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    rig = waiting_rig(repo, state_dir, limits=3, subscription_max_wait_seconds=HOUR)  # deadline T0 + 1 h
    rig.clock.now = T0 + 2 * RECHECK + 1  # after the third notice; its retry is due at T0 + 2700
    allowed = health_report(rig.coord.store, long_waits(), rig.clock.now)
    assert allowed["tasks"][0]["status"] == "waiting-subscription" and not allowed["attention"]
    assert allowed["tasks"][0]["budget"]["subscription"]["refused"] is None
    for config, why in ((long_waits(subscription_enabled=False), "subscription recovery was disabled"),
                        (long_waits(subscription_max_rechecks=2), "would be recheck 3, beyond")):
        report = health_report(rig.coord.store, config, rig.clock.now)  # before the service refuses it
        task = report["tasks"][0]
        assert task["status"] == "needs-attention" and report["attention"] == [task] and not report["waiting"]
        assert task["reason"].startswith("its pending subscription retry may not start: ") and why in task["reason"]
        assert task["action"] == OPERATOR_ACTIONS[SUBSCRIPTION] and why in task["budget"]["subscription"]["refused"]
        assert "; REFUSED (needs an operator): " in budget_line(task["budget"])
    rig.clock.now = T0 + HOUR + 1  # the window's own deadline passed: the commands, at their default configuration
    monkeypatch.setattr("feature_coordinator.service_commands.time", SimpleNamespace(time=lambda: rig.clock.now))
    base = ["--repo", str(rig.coord.root), "--state-dir", str(rig.coord.store.root)]
    capsys.readouterr()
    assert cli_main([*base, "worker", "attention"]) == 1 and cli_main([*base, "worker", "status"]) == 0
    out = capsys.readouterr().out
    assert f"{TASK}: ready — its pending subscription retry may not start: the subscription recovery window ended " \
           f"{iso(T0 + HOUR)}" in out
    assert f"  action: {OPERATOR_ACTIONS[SUBSCRIPTION]}" in out
    assert out.count(f"REFUSED (needs an operator): the subscription recovery window ended {iso(T0 + HOUR)}") == 2
    assert cli_main([*base, "worker", "health"]) == 1 and "NOT healthy" in capsys.readouterr().out
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()  # the service refuses and records it
    assert cli_main([*base, "worker", "attention"]) == 1
    out = capsys.readouterr().out
    assert f"{TASK}: subscription — the subscription recovery window ended {iso(T0 + HOUR)}" in out
    assert f"  action: {OPERATOR_ACTIONS[SUBSCRIPTION]}" in out and "EXHAUSTED: the subscription recovery window" in out
    assert cli_main([*base, "worker", "waiting"]) == 0 and "nothing is waiting" in capsys.readouterr().out


# -- Finding 2: legacy records -----------------------------------------------------------------------------------------

def subscription_entries(*stamps: float) -> list[dict[str, Any]]:
    return [{"at": iso(t), "launch": i + 1, "category": SUBSCRIPTION, "reason": "l", "state": "failed"}
            for i, t in enumerate(stamps)]


def operator_reset_entry(at: float) -> dict[str, Any]:
    """What the pre-#102 `worker reset-retries` appended to the history (its event: `worker-retries-reset`)."""
    return {"at": iso(at), "launch": None, "category": "operator-reset", "reason": "budgets reset", "state": "failed"}


def notice(at: float) -> tuple[str, dict[str, Any]]:
    """The pre-#102 service's event of a subscription outcome."""
    return "worker-subscription-unavailable", {"at": iso(at), "task": TASK, "category": SUBSCRIPTION, "reason": "l"}


def reset_event(at: float) -> tuple[str, dict[str, Any]]:
    return "worker-retries-reset", {"at": iso(at), "task": TASK, "actor": "operator"}


def legacy_rig(repo: Path, state_dir: Path, record: dict[str, Any], events: Any = (), **config: Any) -> Rig:
    """A pre-#102 record (its retry due at T0 + 600) and event log, as found at the upgrade."""
    rig = cli_rig(repo, state_dir, config=long_waits(max_launches_per_task=40, **config))
    rig.activate(API)
    atomic_write_json(rig.coord.store.root / "scheduling" / f"{TASK}.json", record)
    with rig.coord.store.transaction():
        for kind, fields in events:
            rig.coord.store.append_event(kind, **fields)
    return rig


TWENTY_FIVE = {"launches": 25, "attempts": {SUBSCRIPTION: 25}}  # 25 notices; its history (bounded) shows 3


@pytest.mark.parametrize("record,events,config,why", [
    (legacy_record(history=subscription_entries(T0 - 8 * DAY, T0 - 1200, T0 - 300)), (), {},
     f"the subscription recovery window ended {iso(T0 - DAY)}"),
    (legacy_record(**TWENTY_FIVE), (), {}, "the first of its 25 subscription notices (a record written before Issue "
                                           "#102) cannot be established"),
    (legacy_record(**TWENTY_FIVE), [*(notice(T0 - 10 * DAY + i) for i in range(30)), reset_event(T0 - 9 * DAY),
                                    notice(T0 - 300)], {}, "cannot be established"),
    (legacy_record(), (), {"subscription_max_rechecks": 2}, "the pending retry would be recheck 3, beyond"),
], ids=["beyond-the-deadline", "first-notice-unknown", "only-older-notices-before-a-reset", "beyond-max-rechecks"])
def test_a_legacy_pending_retry_beyond_its_bounds_starts_no_agent(repo: Path, state_dir: Path,  # pylint: disable=too-many-arguments
                                                                  record: dict[str, Any], events: Any,
                                                                  config: dict[str, Any], why: str) -> None:
    rig = legacy_rig(repo, state_dir, record, events, **config)
    rig.service(until=state_is("NEEDS_ATTENTION"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert not rig.log and not started_launches(rig) and rec.launches == record["launches"] and rec.exempt == []
    assert rec.attempts == record["attempts"] and ordinary_used(rec) == record["launches"]
    assert rec.attention["category"] == SUBSCRIPTION and why in rec.attention["reason"], rec.attention
    assert rec.subscription["legacy"] is True and rec.subscription["notices"] == record["attempts"][SUBSCRIPTION]
    assert rec.subscription["pending"] is False and rec.next_attempt_at is None


@pytest.mark.parametrize("record,events,first", [
    (legacy_record(), (), T0 - 2700),
    (legacy_record(**TWENTY_FIVE), [notice(T0 - 300 - 600 * (24 - i)) for i in range(25)], T0 - 300 - 600 * 24),
    (legacy_record(history=[*subscription_entries(T0 - 10 * DAY), operator_reset_entry(T0 - 9 * DAY),
                            *subscription_entries(T0 - 2700, T0 - 1200, T0 - 300)]),
     [notice(T0 - 10 * DAY), reset_event(T0 - 9 * DAY), notice(T0 - 2700), notice(T0 - 1200), notice(T0 - 300)],
     T0 - 2700),
    (legacy_record(attempts={SUBSCRIPTION: 1}, history=[]), (), T0 - 300),
], ids=["its-history", "the-event-log", "after-an-operator-reset", "its-wait"])
def test_a_legacy_pending_retry_within_its_bounds_resumes(repo: Path, state_dir: Path, record: dict[str, Any],
                                                          events: Any, first: float) -> None:
    rig = legacy_rig(repo, state_dir, record, events)
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    rec, launches = rig.sched(TASK), record["launches"]
    assert started_launches(rig) == [launches + 1] and rig.log[0][1] == T0 + 600  # at its time, not earlier
    assert rig.task(TASK).state is TaskState.VERIFIED and not rec.attention
    assert rec.exempt == [] and ordinary_used(rec) == launches + 1  # no exemption is inferred
    window_now = rec.subscription
    assert (window_now["since_epoch"], window_now["deadline_epoch"], window_now["notices"]) == (
        first, first + 7 * DAY, record["attempts"][SUBSCRIPTION])
    assert window_now["legacy"] is True and window_now["migrated"] and window_now["pending"] is False


def test_tasks_without_a_pending_subscription_retry_are_unaffected(repo: Path, state_dir: Path) -> None:
    strict = {"subscription_enabled": False, "subscription_max_rechecks": 1, "subscription_max_wait_seconds": HOUR}
    rig = cli_rig(repo, state_dir, config=long_waits(**strict))  # a fresh task: recovery off, the tightest bounds
    rig.activate(API)
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    assert started_launches(rig) == [1] and rig.task(TASK).state is TaskState.VERIFIED
    assert set(rig.coord.store.load_record("scheduling", TASK)) <= LEGACY_FIELDS


@pytest.mark.parametrize("record", [
    legacy_record(waiting=TRANSIENT_WAIT),  # earlier subscription notices; a transient retry is pending
    {**legacy_record(waiting=None, next_attempt_at=None, launches=2, attempts={SUBSCRIPTION: 1}, history=[]),
     "exempt": [1], "subscription": {"since": iso(T0 - 8 * DAY), "since_epoch": T0 - 8 * DAY,
                                     "deadline_epoch": T0 - DAY, "max_rechecks": 36, "notices": 1, "pending": False}},
], ids=["legacy-transient-retry", "recovered-window-past-its-deadline"])
def test_a_retry_that_is_not_a_subscription_retry_is_unaffected(repo: Path, state_dir: Path,
                                                                record: dict[str, Any]) -> None:
    rig = legacy_rig(repo, state_dir, record, subscription_enabled=False, subscription_max_rechecks=1)
    rig.service(until=state_is("AVAILABLE"), max_cycles=10).run()
    rec = rig.sched(TASK)
    assert started_launches(rig) == [record["launches"] + 1] and rig.task(TASK).state is TaskState.VERIFIED
    assert not rec.attention and rec.attempts == record["attempts"]
    if "subscription" not in record:  # never migrated: an older reader still reads it
        assert set(rig.coord.store.load_record("scheduling", TASK)) <= LEGACY_FIELDS


# -- the policy (pure) -----------------------------------------------------------------------------------------------

def pending(notices: int = 3, max_rechecks: int = 36, until: float | None = T0 + RECHECK, *, due: bool = True,
            **extra: Any) -> Scheduling:
    """A record whose window (first notice T0, deadline T0 + 7 days) has *notices* and a retry at *until*."""
    return Scheduling(id=TASK, feature_id="w4", launches=notices, attempts={SUBSCRIPTION: notices}, subscription={
        "since": iso(T0), "since_epoch": T0, "deadline": iso(T0 + 7 * DAY), "deadline_epoch": T0 + 7 * DAY,
        "max_rechecks": max_rechecks, "notices": notices, "pending": due, "until_epoch": until, **extra})


@pytest.mark.parametrize("rec,config,now,why", [
    (pending(), worker(), T0 + RECHECK, ""),
    (pending(notices=3), worker(subscription_max_rechecks=3), T0, ""),  # the last permitted recheck
    (pending(notices=4), worker(subscription_max_rechecks=3), T0, "the pending retry would be recheck 4"),
    (pending(notices=4, max_rechecks=3), worker(), T0, "would be recheck 4, beyond worker.retry.subscription."
                                                       "max_rechecks (3)"),  # the recorded bound, not the larger one
    (pending(), worker(subscription_enabled=False), T0, "subscription recovery was disabled"),
    (pending(), worker(retry_enabled=False), T0, "subscription recovery was disabled"),
    (pending(until=T0 + 7 * DAY), worker(), T0 + 7 * DAY, ""),  # exactly at the deadline
    (pending(until=T0 + 7 * DAY), worker(), T0 + 7 * DAY + 1, "the subscription recovery window ended"),
    (pending(until=T0 + 7 * DAY + 1), worker(), T0, "lies beyond the subscription recovery deadline"),
    (pending(until=T0 + 2 * HOUR), worker(subscription_max_wait_seconds=HOUR), T0, "lies beyond"),
    (pending(until=None), worker(), T0, ""),
    (pending(unverified="its first notice cannot be established"), worker(), T0, "cannot be established"),
    (pending(due=False), worker(subscription_enabled=False, subscription_max_rechecks=1), T0 + 8 * DAY, ""),
    (Scheduling(id=TASK, feature_id="w4"), worker(subscription_enabled=False), T0, ""),
], ids=["allowed", "last-recheck", "beyond-rechecks", "recorded-rechecks", "subscription-disabled", "retry-disabled",
        "at-the-deadline", "after-the-deadline", "retry-beyond-deadline", "retry-beyond-shortened-deadline",
        "no-retry-time", "unverified", "not-pending", "no-window"])
def test_the_policy_in_force_for_a_pending_retry(rec: Scheduling, config: Any, now: float, why: str) -> None:
    problem = pending_problem(rec, config, now)
    assert (why in problem and bool(problem)) if why else problem == ""


def test_shorter_bounds_are_written_into_the_window_and_never_extended_again() -> None:
    rec, longer = pending(), worker(subscription_max_rechecks=100, subscription_max_wait_seconds=8 * DAY)
    for config in (worker(), longer):
        assert not window_outdated(rec, config) and not update_window(rec, config, T0, ())
    shorter = worker(subscription_max_rechecks=5, subscription_max_wait_seconds=HOUR)
    assert window_outdated(rec, shorter) and update_window(rec, shorter, T0, ())
    assert (rec.subscription["deadline_epoch"], rec.subscription["deadline"], rec.subscription["max_rechecks"]) == (
        T0 + HOUR, iso(T0 + HOUR), 5)
    assert not window_outdated(rec, longer) and not update_window(rec, longer, T0, ())
    assert update_window(rec, worker(subscription_max_rechecks=4), T0, ())  # each bound on its own
    assert (rec.subscription["deadline_epoch"], rec.subscription["max_rechecks"]) == (T0 + HOUR, 4)


def test_a_legacy_pending_retry_is_migrated_once_and_infers_no_exemption() -> None:
    rec = Scheduling.from_dict(legacy_record())
    assert window_outdated(rec, worker()) and update_window(rec, worker(), T0, ())
    migrated = rec.subscription
    assert (migrated["since_epoch"], migrated["since"], migrated["deadline_epoch"], migrated["notices"]) == (
        T0 - 2700, iso(T0 - 2700), T0 - 2700 + 7 * DAY, 3)
    assert (migrated["max_rechecks"], migrated["pending"], migrated["legacy"], migrated["migrated"]) == (
        36, True, True, iso(T0))
    assert (migrated["until_epoch"], migrated["until"]) == (T0 + 600, iso(T0 + 600)) and "unverified" not in migrated
    assert rec.exempt == [] and ordinary_used(rec) == 4
    assert not window_outdated(rec, worker()) and not update_window(rec, worker(), T0 + 60, ())  # once
    for untouched in (legacy_record(waiting=TRANSIENT_WAIT), legacy_record(waiting=None, next_attempt_at=None),
                      legacy_record(charge_base=1)):
        assert not window_outdated(Scheduling.from_dict(untouched), worker())


def test_an_unestablished_first_notice_never_gets_a_fresh_window() -> None:
    rec = Scheduling.from_dict(legacy_record(attempts={SUBSCRIPTION: 4}))  # four notices, its history shows three
    hidden = legacy_window(rec, 4, T0, worker(), rec.history)
    assert "cannot be established" in hidden["unverified"]
    assert hidden["deadline_epoch"] == hidden["since_epoch"] == T0 - 2700  # no time left: never a window from now
    entries = legacy_record()["history"]
    rec = Scheduling.from_dict(legacy_record(history=[{**entries[0], "at": "not a time"}, *entries[1:]]))
    assert legacy_window(rec, 3, T0, worker(), rec.history)["unverified"]  # an unreadable time: not all are shown
    rec = Scheduling.from_dict(legacy_record(history=[], waiting=None))
    nothing = legacy_window(rec, 2, T0, worker(), [])
    assert nothing["unverified"] and nothing["deadline_epoch"] == nothing["since_epoch"] == T0


def test_a_legacy_count_its_history_no_longer_shows_needs_an_operator_at_its_next_notice() -> None:
    """No subscription retry pending (a transient one is): the record stays untouched until its next limit, which
    seeds the window from its history (no event log at the settlement) — here unestablished: attention."""
    rec = Scheduling.from_dict(legacy_record(waiting=TRANSIENT_WAIT, **TWENTY_FIVE))
    rec.launches, rec.in_flight = 26, {"launch": 26, "baseline": {"repair": False}}
    apply_outcome(rec, task_with(TaskState.FAILED, "x"), without_progress(structured()), worker(), T0 + 600, 26)
    assert rec.attention["category"] == SUBSCRIPTION and "cannot be established" in rec.attention["reason"]
    assert rec.subscription["unverified"] and rec.next_attempt_at is None and rec.subscription["notices"] == 26


def test_a_refusal_counts_no_failure_and_no_notice() -> None:
    rec = pending(notices=3)
    apply_outcome(rec, task_with(TaskState.READY, "x"), Outcome(SUBSCRIPTION, "refused: why", evidence={REFUSED: True}),
                  worker(), T0 + RECHECK, None)
    assert rec.attempts == {SUBSCRIPTION: 3} and rec.subscription["notices"] == 3 and rec.exempt == []
    assert rec.attention["reason"] == "refused: why" and rec.subscription["exhausted"] == "refused: why"
    assert rec.history[-1]["launch"] is None and "charge" not in rec.history[-1] and rec.launches == 3
