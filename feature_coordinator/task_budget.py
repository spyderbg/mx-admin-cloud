"""Issue #102: a task's ordinary launch budget and its independent, persistent subscription recovery budget. This is
the policy (pure; autonomy.py applies it); the Worker service's side (write-ahead, refusal, progress, completion of an
interrupted settlement) is task_launch.py.

The scheduling record (`scheduling/<task>.json`, autonomy.Scheduling) separates launch identity from launch budget:

  launches      every agent launch, counted BEFORE it can start (the write-ahead, task_launch.begin_launch). Its number
                is the launch's identity: process tag `<instance>.<launch>`, the `worker-agent-started` marker, the
                launch log, checkpoint and event binding. Never decremented, reused or reset, not even by `worker
                reset-retries` (before Issue #102 that command set it back to 0, so launch numbers were reused).
  charge_base   `launches` at the last operator reset: ordinary charges count only the launches after it.
  exempt        the launches after `charge_base` that were exempted from the ordinary budget (ascending, unique).
  ordinary      = launches − charge_base − len(exempt), checked against `worker.max_launches_per_task` before every
                launch (task_launch.launch_refusal; a due repair agent keeps its attempt's own budget, unchanged). A
                launch is charged by its write-ahead, so a crash never refunds it: only its settlement may exempt it.
  subscription  the recovery window (`subscription_window`) from the first subscription notice after the last operator
                reset: its deadline, the recheck budget then in force, the notices so far, the next eligible retry and
                whether such a retry is still pending.

Exemption (`exemption_problem`) is decided once, in the SAME scheduling record write that settles the launch and clears
`in_flight` (service._apply settles only the launch in flight). It needs all of: the launch in flight; an outcome that
is the subscription limit Claude Code's own envelope reported for THIS launch (Issue #100, `evidence
["subscription_limit"]`; never the legacy text heuristics of Codex and the in-process runners); not a repair agent's
launch (github.repair keeps its own cap, never refunded); its workspace verified unchanged outside the task's
authorized paths (WORKSPACE: other roles' and unowned uncommitted files exactly as at the write-ahead, by content); and
no progress (PROGRESS: the feature branch as at the write-ahead, and no checkpoint of the task recorded or settled).
Both are compared with the baseline in `in_flight` by task_launch.with_progress. A launch that committed or completed a
step keeps its ordinary charge (so with a small `max_launches_per_task` such a launch can still exhaust the ordinary
budget); so does one without a baseline (written by older code) or whose checkout could not be inspected. Uncommitted
edits within the task's authorized paths are not progress (operator decision, Issue #102): they stay in place, and the
next launch resumes from them (W3: the leftovers of an interrupted attempt).
Authentication, security, ownership, integrity, cancellation, timeout, watchdog and gate outcomes outrank a limit
(autonomy.classify, service._judge and _settle_in_flight): such a launch is never a subscription outcome at all; nor is
one that changed uncommitted files outside its paths unexplained (task_launch.with_progress: CRITICAL).

Recovery window, with the shared timing of subscription_limit.retry_at (as the AI review and the planner): the next
retry is a reliable reset plus RESET_MARGIN_SECONDS, else `worker.retry.subscription.recheck_interval_seconds` (at
least MIN_RECHECK_SECONDS). Its bounds are fixed at the first notice, and a configuration change can only shorten them:
still exhausted at the last of `max_rechecks` rechecks (the first notice, then that many more), a next retry later than
`max_wait_seconds` after the first notice, or a pending retry that could not start before that deadline (the service
paused, stopped or down meanwhile: `deadline_problem`) → operator attention (SUBSCRIPTION). Every subscription outcome
counts, structured or legacy. The window survives restarts, pause, stop, cancellation, an unavailable runner and
repeated limits; only `worker reset-retries` (`operator_reset`) starts a new one. A retry stays pending, so its
deadline applies before every later launch, until a launch completes its work (PROVES_AVAILABLE). A record written
before Issue #102 is migrated conservatively: no exemption is inferred, and its earlier subscription count seeds the
window (`_legacy_window`).

Crash consistency: the settlement (charges, exemption, window, wait, attention, history) is ONE scheduling record
write, made before the task's FAILED → READY transition; task_launch.finish_retry completes a crash between the two.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from .subscription_limit import (
    LIMIT_DETAIL, MIN_RECHECK_SECONDS, RESET_MARGIN_SECONDS, SubscriptionLimit, iso, retry_at, scrub,
)

SUBSCRIPTION = "subscription"           # autonomy's outcome categories (autonomy imports this module)
PROGRESS = "launch_progress"            # Outcome.evidence: why the launch made progress ([]: none)
WORKSPACE = "launch_workspace"          # Outcome.evidence: why its workspace is unverified ([]: verified)
EXPIRED = "recovery_expired"            # Outcome.evidence of a retry refused after its window's deadline
# only a launch settled with one of these proved the subscription available again (the agent completed its work):
# it ends a pending retry; any other outcome (cancelled, interrupted, transient, ...) leaves it pending
PROVES_AVAILABLE = ("success", "validation", "dependency")
_WINDOW_NUMBERS = ("since_epoch", "deadline_epoch")
_WINDOW_COUNTS = ("notices", "max_rechecks")


# -- the record --------------------------------------------------------------------------------------------------

def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def record_problem(data: Mapping[str, Any]) -> str:
    """Why the Issue #102 fields of a raw scheduling record are malformed ('' : they are sound, or absent)."""
    launches, base, exempt = data.get("launches", 0), data.get("charge_base", 0), data.get("exempt", [])
    window = data.get("subscription")
    if not _count(launches) or not _count(base) or base > launches:
        return f"launches {launches!r} / charge_base {base!r} are inconsistent"
    if not isinstance(exempt, list) or not all(_count(n) for n in exempt) \
            or exempt != sorted(set(exempt)) or any(not base < n <= launches for n in exempt):
        return f"exempt {exempt!r} must be unique launches after charge_base {base} up to {launches}, ascending"
    if window is None:
        return ""
    if not isinstance(window, dict) or not all(_number(window.get(k)) for k in _WINDOW_NUMBERS) \
            or not all(_count(window.get(k)) for k in _WINDOW_COUNTS) \
            or window["deadline_epoch"] < window["since_epoch"] or not isinstance(window.get("pending"), bool):
        return "subscription (the recovery window) is malformed"
    return ""


def compact(data: dict[str, Any]) -> dict[str, Any]:
    """Scheduling.to_dict: the Issue #102 fields only when they say more than an older record would (no reset since,
    no exemption, no window), so a record untouched by them stays readable by older, strict code (rollback)."""
    for key, empty in (("charge_base", 0), ("exempt", []), ("subscription", None)):
        if data.get(key) == empty:
            data.pop(key, None)
    return data


def ordinary_used(rec: Any) -> int:
    """Ordinary (chargeable) launches since the last operator reset, the one in flight included."""
    return rec.launches - rec.charge_base - len(rec.exempt)


def operator_reset(rec: Any) -> None:
    """`worker reset-retries` (an operator decision): every budget and wait starts again — the ordinary charges, the
    category failures, the subscription window — but the launch identity goes on (`launches` is kept)."""
    rec.charge_base, rec.exempt, rec.subscription = rec.launches, [], None
    rec.attempts, rec.next_attempt_at, rec.waiting, rec.attention = {}, None, None, None


# -- the launch: the ordinary budget and a pending retry's deadline ----------------------------------------------

def trusted_limit(outcome: Any) -> SubscriptionLimit | None:
    """The limit Claude Code's own envelope reported for the launch (autonomy.limit_outcome); None for anything else,
    the legacy text heuristics included."""
    evidence = getattr(outcome, "evidence", None) or {}
    return SubscriptionLimit.from_dict(evidence.get(LIMIT_DETAIL)) if outcome.category == SUBSCRIPTION else None


def effective_bounds(window: Mapping[str, Any], config: Any) -> tuple[float, int]:
    """(deadline epoch, max rechecks) of a recorded window under the current configuration (only ever shorter)."""
    since = float(window["since_epoch"])
    return (min(float(window["deadline_epoch"]), since + config.subscription_max_wait_seconds),
            min(int(window["max_rechecks"]), config.subscription_max_rechecks))


def deadline_problem(rec: Any, config: Any, now: float) -> str:
    """Why the task's pending subscription retry may not start any more ('' : it may, or none is pending): its window's
    deadline has passed — also after a long pause, stop or downtime (task_launch.launch_refusal)."""
    window = rec.subscription
    if not window or not window.get("pending"):
        return ""
    deadline, _rechecks = effective_bounds(window, config)
    if now <= deadline:
        return ""
    return (f"the subscription recovery window ended {iso(deadline)} (worker.retry.subscription.max_wait_seconds after "
            f"the first notice {window.get('since')}) before the pending retry could start (the service was paused, "
            "stopped or down meanwhile)")


# -- the settlement: exemption and window (autonomy.apply_outcome, inside the service's settlement write) ----------

def exemption_problem(rec: Any, outcome: Any, launch: int | None) -> str:
    """Why *launch* keeps its ordinary charge ('' : it is exempted). See the module docstring."""
    flight = rec.in_flight or {}
    baseline = flight.get("baseline") if isinstance(flight.get("baseline"), dict) else None
    progress, workspace = outcome.evidence.get(PROGRESS), outcome.evidence.get(WORKSPACE)
    checks = ((launch is None, "no launch"),
              (trusted_limit(outcome) is None, "not a subscription limit reported by Claude Code's own envelope"),
              (flight.get("launch") != launch, "not the launch in flight"),
              (launch in rec.exempt or (launch or 0) <= rec.charge_base, "already exempted or before the last reset"),
              (baseline is None, "no baseline was recorded with its write-ahead"),
              ((baseline or {}).get("repair") is not False, "a repair agent's launch (github.repair budget)"),
              (not isinstance(workspace, list), "its workspace could not be verified"),
              (bool(workspace), f"its workspace is not verified: {'; '.join(map(str, workspace or []))}"),
              (not isinstance(progress, list), "its progress could not be determined"),
              (bool(progress), f"it made progress: {'; '.join(map(str, progress or []))}"))
    return next((why for failed, why in checks if failed), "")


def settle_launch(rec: Any, outcome: Any, launch: int | None) -> str:
    """At the settlement of *launch*: exempt it, or say why not ('exempt' / 'ordinary: <why>' for a subscription
    outcome of a launch; '' otherwise); a launch that proved the subscription available ends a pending retry
    (PROVES_AVAILABLE)."""
    window = rec.subscription
    if window and launch is not None and outcome.category in PROVES_AVAILABLE:
        window["pending"] = False
    if outcome.category != SUBSCRIPTION or launch is None:
        return ""
    why = exemption_problem(rec, outcome, launch)
    if why:
        return f"ordinary: {why}"
    rec.exempt = sorted({*rec.exempt, launch})
    return "exempt"


def _epoch(stamp: Any) -> float | None:
    """autonomy.epoch (an ISO-8601 UTC stamp; None when missing or unreadable)."""
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp() if stamp else None
    except ValueError:
        return None


def _legacy_window(rec: Any, prior: int, now: float, config: Any) -> dict[str, Any] | None:
    """A record from before Issue #102 that already counted subscription outcomes: its window starts at the earliest
    time it still shows (an earlier first notice is never later than that), with those notices."""
    if prior <= 0 or rec.charge_base:
        return None
    stamps = [_epoch(h.get("at")) for h in rec.history[:-1] if h.get("category") == SUBSCRIPTION] \
        or [_epoch(h.get("at")) for h in rec.history[:-1]]
    if (rec.waiting or {}).get("category") == SUBSCRIPTION:
        stamps.append(_epoch(rec.waiting.get("since")))
    since = min([s for s in stamps if s is not None] or [now])
    return {"since_epoch": since, "deadline_epoch": since + config.subscription_max_wait_seconds,
            "max_rechecks": config.subscription_max_rechecks, "notices": prior, "pending": True, "legacy": True}


def subscription_window(rec: Any, outcome: Any, config: Any, now: float, launch: int | None,  # pylint: disable=too-many-arguments
                        prior: int) -> tuple[float, str, str]:
    """Record a subscription outcome in the task's recovery window: (next retry, how it was timed, problem — '' : the
    task waits). *prior*: the record's subscription failures before this one (a legacy window's seed)."""
    before = rec.subscription or _legacy_window(rec, prior, now, config)
    window = dict(before or {"since_epoch": now, "deadline_epoch": now + config.subscription_max_wait_seconds,
                             "max_rechecks": config.subscription_max_rechecks, "notices": 0})
    deadline, max_rechecks = effective_bounds(window, config)
    since, limit = float(window["since_epoch"]), trusted_limit(outcome)
    reset = limit.reset_at if limit else outcome.retry_at
    until, reliable = retry_at(reset or None, now, horizon_seconds=config.subscription_max_wait_seconds,
                               interval_seconds=max(config.subscription_recheck_interval_seconds, MIN_RECHECK_SECONDS),
                               margin_seconds=RESET_MARGIN_SECONDS)
    expired = bool(outcome.evidence.get(EXPIRED))
    notices = int(window["notices"]) + (0 if expired else 1)
    if expired:
        problem = outcome.reason
    elif not (config.retry_enabled and config.subscription_enabled):
        problem = "subscription recovery is disabled (worker.retry.enabled / worker.retry.subscription.enabled)"
    elif notices > max_rechecks:
        problem = (f"the subscription stayed unavailable beyond {max_rechecks} rechecks (worker.retry.subscription."
                   f"max_rechecks; {notices} limit notices since {iso(since)})")
    elif until > deadline:
        problem = (f"the next retry ({iso(until)}) would lie beyond the subscription recovery deadline {iso(deadline)} "
                   f"({deadline - since:.0f}s after the first notice {iso(since)}; worker.retry.subscription."
                   "max_wait_seconds)")
    else:
        problem = ""
    window.update(since=iso(since), since_epoch=since, deadline=iso(deadline), deadline_epoch=deadline,
                  max_rechecks=max_rechecks, notices=notices, pending=not problem,
                  exhausted=scrub(problem, 600) or None, until=None if problem else iso(until),
                  until_epoch=None if problem else until)
    if not expired:
        window.update(last_at=iso(now), last_launch=launch, reliable=reliable, reset_at=iso(reset),
                      reset_source=limit.reset_source if limit else ("legacy-text" if reset else ""),
                      limit_type=limit.limit_type if limit else "", structured=limit is not None,
                      message=scrub(limit.message if limit else outcome.reason, 300))
    rec.subscription = window
    how = " (reset time reported by the CLI)" if reliable else " (no reliable reset time: conservative recheck)"
    return until, how, problem


# -- reporting -------------------------------------------------------------------------------------------------------

def budget_view(rec: Any, config: Any, now: float) -> dict[str, Any]:
    """The task's launches and budgets, for status, health, waiting and attention (read-only)."""
    used, limit = ordinary_used(rec), config.max_launches_per_task
    view: dict[str, Any] = {"total_launches": rec.launches, "ordinary_used": used, "ordinary_limit": limit,
                            "ordinary_remaining": max(limit - used, 0), "exempt_launches": len(rec.exempt),
                            "subscription": None}
    window = rec.subscription
    if window:
        deadline, max_rechecks = effective_bounds(window, config)
        rechecks = max(int(window["notices"]) - 1, 0)
        pending = bool(window.get("pending"))
        view["subscription"] = {
            "first_notice": window.get("since"), "deadline": iso(deadline), "notices": window["notices"],
            "rechecks_used": rechecks, "rechecks_limit": max_rechecks,
            "rechecks_remaining": 0 if window.get("exhausted") else max(max_rechecks - rechecks, 0),
            "next_retry": iso(rec.next_attempt_at) if pending and rec.next_attempt_at else None,
            "elapsed_seconds": round(now - float(window["since_epoch"])),
            "remaining_seconds": round(max(deadline - now, 0)), "pending": pending,
            "expired": pending and now > deadline, "exhausted": window.get("exhausted"),
            "legacy": bool(window.get("legacy"))}
    return view


def budget_line(view: Mapping[str, Any]) -> str:
    """One line for people: launches, the ordinary budget, the subscription recovery budget."""
    text = (f"launches {view['total_launches']} (ordinary {view['ordinary_used']}/{view['ordinary_limit']}, "
            f"{view['ordinary_remaining']} left; subscription-exempt {view['exempt_launches']})")
    sub = view.get("subscription")
    if sub:
        state = ("EXHAUSTED: " + str(sub["exhausted"]) if sub["exhausted"] else
                 "deadline passed: needs an operator" if sub["expired"] else
                 f"next retry {sub['next_retry'] or '-'}" if sub["pending"] else "recovered")
        text += (f"; subscription rechecks {sub['rechecks_used']}/{sub['rechecks_limit']} "
                 f"({sub['rechecks_remaining']} left), first notice {sub['first_notice']}, deadline {sub['deadline']}"
                 f" ({sub['remaining_seconds']}s left); {state}")
    return text
