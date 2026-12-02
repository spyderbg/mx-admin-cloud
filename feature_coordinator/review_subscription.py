"""W4.8.2: the AI review waits for an exhausted Claude Code subscription instead of failing (review.py applies it).

With `github.review.subscription_recovery` (off by default) AND the Worker's subscription retry policy
(`worker.retry.enabled`, `worker.retry.subscription.enabled`), a reviewer run whose Claude Code reported a
subscription limit (reviewer.py: `details["subscription_limit"]`, recognized from the CLI's own event fields only)
is not an attempt:

  * the attempt is GIVEN BACK (`attempts` as before the run) and logged as `subscription-limit`;
  * the SAME entry — same key, generation and binding, same provider and model — records `subscription_wait`:
    since (the first notice of this entry), until (the next allowed request), the notice, the reset time and how
    reliable it is, how many notices so far, `resumed_at` (None while it waits);
  * the coordinator-wide flag `review-subscription` records until when NO reviewer request may be made at all —
    the limit belongs to the subscription, not to one review — so neither the Worker nor a foreground
    `github review run` / `retry` starts a reviewer before then.

Timing — the W4 task policy's own rule and settings (subscription_limit.retry_at, worker.retry.subscription): a
reliable reset (the CLI's epoch, else its "resets 10:50am (Europe/Sofia)" notice) plus a margin of
`RESET_MARGIN_SECONDS`, within the review's maximum wait; otherwise a conservative
`recheck_interval_seconds` (at least `MIN_RECHECK_SECONDS`). Bounded: still exhausted at the last of
`github.review.subscription_max_rechecks` rechecks for one entry (review-specific, default 36: 9 h at the 900 s
interval, longer than a 5-hour window; the task policy keeps `worker.retry.subscription.max_rechecks`), or a next
request later than `subscription_max_wait_seconds` after its first notice, make the review ERROR — an operator
decides (`github review retry` once the subscription is available).

When `until` has passed, the Worker's review step runs R1's ordinary run for that entry: a FRESH binding (the PR
still the publisher's verified, open candidate at the same head, the approval and plan unchanged, publication not
stopped), the existing process-tag, deadline and lock rules, then one new attempt. A changed head or PR invalidates
the entry (a newly verified head is reviewed as a new generation); a withdrawn approval makes it ERROR without a
model request. Pause, stop and a disabled review simply do not run the step. Records stay readable by older code
(the entry's status stays `pending`; a new field and a new flag only).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from .reviewer import ReviewResult
from .subscription_limit import MIN_RECHECK_SECONDS, RESET_MARGIN_SECONDS, SubscriptionLimit, retry_at, scrub

COOLDOWN_FLAG = "review-subscription"
WAITING_SUBSCRIPTION = "waiting-subscription"   # the review's category while it waits (review_worker.review_view)


def iso(seconds: float | None) -> str | None:
    """ISO-8601 UTC for an epoch timestamp (as autonomy.iso)."""
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_time(seconds: float | None) -> str:
    """An epoch timestamp in the operator's local time zone, for people ("2026-11-29 10:50 EET")."""
    if seconds is None:
        return "-"
    return datetime.fromtimestamp(seconds, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def recovery_enabled(config: Any) -> bool:
    """True when a recognized subscription limit makes a review wait (see the module docstring)."""
    worker = config.worker
    return bool(config.github.review.subscription_recovery and worker.retry_enabled and worker.subscription_enabled)


def limit_of(result: ReviewResult) -> SubscriptionLimit | None:
    """The subscription limit a FAILED reviewer run reported (None: none, or not a failed run)."""
    if result.status != "failed" or not isinstance(result.details, Mapping):
        return None
    return SubscriptionLimit.from_dict(result.details.get("subscription_limit"))


def active_wait(entry: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The entry's subscription wait while it waits (pending, no held answer, not resumed yet); else None."""
    wait = (entry or {}).get("subscription_wait")
    if not isinstance(wait, dict) or wait.get("resumed_at") or entry is None or entry.get("status") != "pending" \
            or entry.get("held"):
        return None
    return wait


def _until(record: Mapping[str, Any]) -> float | None:
    until = record.get("until_epoch")
    return None if isinstance(until, bool) or not isinstance(until, (int, float)) else float(until)


def cooldown(store: Any, now: float) -> dict[str, Any] | None:
    """The coordinator-wide reviewer cooldown while it lasts (None: no reviewer request is held back): the latest of
    the flag and every review entry's recorded, unresumed `subscription_wait` — the entry is written first, the flag
    after it, so a crash between the two never shortens the cooldown (`recovered`: only the entry records it)."""
    flag = store.get_flag(COOLDOWN_FLAG) or {}
    best = dict(flag) if (_until(flag) or 0.0) > now else None
    for raw in store.list_records("review"):
        for entry in raw.get("entries") or []:
            wait = entry.get("subscription_wait") if isinstance(entry, dict) else None
            if not isinstance(wait, dict) or wait.get("resumed_at") or (_until(wait) or 0.0) <= now:
                continue
            if best is None or float(wait["until_epoch"]) > float(best["until_epoch"]):
                best = {**cooldown_flag(str(raw.get("id")), str(entry.get("key")), wait), "recovered": True}
    return best


def reconcile_cooldown(store: Any, now: float) -> dict[str, Any] | None:
    """Rewrite the flag when a crash left it behind an entry's recorded wait (before any reviewer may start);
    returns the restored flag (None: nothing to repair)."""
    found = cooldown(store, now)
    if found is None or not found.pop("recovered", False):
        return None
    with store.transaction():
        if (_until(store.get_flag(COOLDOWN_FLAG) or {}) or 0.0) >= found["until_epoch"]:
            return None
        store.set_flag(COOLDOWN_FLAG, found)
        store.append_event("review-subscription-reconciled", feature=found["feature"], review=found["review"],
                           until=found["until"])
    return found


def plan_wait(entry: Mapping[str, Any], limit: SubscriptionLimit, now: float,
              config: Any) -> tuple[dict[str, Any], str]:
    """The entry's next `subscription_wait` after *limit* was reported at *now*, and why the review must stop
    waiting ('' : it waits). Pure."""
    worker, review = config.worker, config.github.review
    before = entry.get("subscription_wait") if isinstance(entry.get("subscription_wait"), dict) else {}
    since = float(before.get("since_epoch") or now)
    notices = int(before.get("notices") or 0) + 1
    until, reliable = retry_at(limit.reset_at, now, horizon_seconds=review.subscription_max_wait_seconds,
                               interval_seconds=max(worker.subscription_recheck_interval_seconds,
                                                    MIN_RECHECK_SECONDS),
                               margin_seconds=RESET_MARGIN_SECONDS)
    wait = {"since": iso(since), "since_epoch": since, "until": iso(until), "until_epoch": until,
            "reliable": reliable, "reset_at": iso(limit.reset_at), "reset_source": limit.reset_source,
            "limit_type": limit.limit_type, "message": scrub(limit.message), "evidence": list(limit.evidence),
            "notices": notices, "last_at": iso(now), "resumed_at": None,
            "provider": review.provider, "model": review.model}
    problem = ""
    if notices > review.subscription_max_rechecks:  # the first notice, then max_rechecks rechecks; the last ends it
        problem = (f"the subscription was still exhausted after {notices - 1} recheck(s) "
                   f"(github.review.subscription_max_rechecks {review.subscription_max_rechecks})")
    elif until - since > review.subscription_max_wait_seconds:
        problem = (f"the next allowed request ({iso(until)}) lies beyond the review's maximum wait of "
                   f"{review.subscription_max_wait_seconds}s from its first limit notice ({iso(since)})")
    return wait, problem


def cooldown_flag(feature_id: str, key: str, wait: Mapping[str, Any]) -> dict[str, Any]:
    """The coordinator-wide flag for *wait* (no reviewer request before its `until`)."""
    return {"until_epoch": wait["until_epoch"], "until": wait.get("until"), "feature": feature_id, "review": key,
            "message": wait.get("message"), "reset_source": wait.get("reset_source"), "reliable": wait.get("reliable"),
            "provider": wait.get("provider"), "model": wait.get("model"), "set_at": wait.get("last_at")}


def wait_text(wait: Mapping[str, Any]) -> str:
    """One line for people: until when, how reliable, how many notices."""
    how = (f"reset reported by Claude Code ({wait.get('reset_source')})" if wait.get("reliable") else
           "no reliable reset time: conservative recheck")
    return (f"waits for the Claude Code subscription until {wait.get('until')} ({local_time(wait.get('until_epoch'))}"
            f"; {how}; limit notice(s) {wait.get('notices')}; reviewer {wait.get('provider')}/{wait.get('model')})")
