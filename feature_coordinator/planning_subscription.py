"""Issue #96: a plan request waits for an exhausted Claude Code subscription instead of needing an operator
(intake_plan.py applies it).

With `github.planning.subscription_recovery` (off by default) AND the Worker's subscription retry policy
(`worker.retry.enabled`, `worker.retry.subscription.enabled`), a planner run whose Claude Code reported a
subscription limit (planner.py: `details["subscription_limit"]`, recognized from the CLI's own event fields only) is
not an attempt:

  * the attempt is GIVEN BACK (`attempts` as before the run);
  * the SAME request — the plan record's `request`, i.e. the original `worker:plan` label event (ID, actor, time) —
    records `subscription_wait` INSIDE that request: since (the first notice), until (the next allowed request), the
    notice, the reset time and how reliable it is, how many notices so far, the Issue's spec digest, the provider
    and model, `resumed_at` (None while it waits). The request stays unanswered (not in `handled_requests`) and the
    `worker:plan` label stays: nothing is published and no feature is created;
  * no planner request is made for ANY Issue before `until` (`cooldown`: derived from every plan record's waiting
    request — the limit belongs to the subscription; there is no separate flag file, so one record write is the
    whole transition).

Timing and bounds: subscription_limit.next_wait (the AI review's rule: a reliable reset plus its margin, else
`worker.retry.subscription.recheck_interval_seconds`), with planning's own budget: still exhausted at the last of
`github.planning.subscription_max_rechecks` rechecks, or a next request later than `subscription_max_wait_seconds`
after the first notice → operator attention, recorded in the SAME write as the wait (the request answered, so no
further planner request), then one notice and the label cleanup (both recoverable and idempotent).

Before the request resumes — and before every later planner run of that same unfinished request, e.g. after a
resumed run was cancelled or the planner was unavailable (`request_binding`) — the ordinary request checks run again
(open and eligible Issue, the label still present and its newest event the same request, the actor still authorized,
no approved intake yet), and `resume_problem` compares the recorded binding: the Issue's identity, its spec digest,
the planning provider and model. A changed binding needs an operator; a replaced label event is a new request,
handled by the ordinary rules once the cooldown is over. Records stay readable by older code: the wait is a key
inside the existing `request` mapping.

The cooldown and a PENDING request are two different things. The cooldown belongs to the subscription: every recorded
wait whose `until` lies ahead holds it — also one whose request was withdrawn (label removed, Issue closed or no
longer eligible, a newer label event), refused (authorization withdrawn) or stopped in operator attention — and it is
only ever replaced by a later request after it expired. A pending request (`pending_wait`, the WAITING_SUBSCRIPTION
reports) is one that still resumes by itself: in `planning`, unanswered, its wait neither resumed nor `ended` (the
planning pass marks a withdrawn request's wait `ended`, and clears the mark when the same label event is seen
again, e.g. after the Issue was reopened).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Mapping

from .subscription_limit import SubscriptionLimit, next_wait

WAITING_SUBSCRIPTION = "waiting-subscription"     # a plan request's category while it waits
WAITING_SHARED = "waiting-shared"                  # Issue #104 (B5): a request the shared availability defers
SUBSCRIPTION_ATTENTION = "subscription-attention"  # its category once it stopped waiting (an operator decides)
ATTENTION_KIND = "subscription"                    # PlanRecord.attention["kind"] of such a request


def local_time(seconds: float | None) -> str:
    """An epoch timestamp in the operator's local time zone, for people ("2026-11-28 13:50 EET")."""
    if seconds is None:
        return "-"
    return datetime.fromtimestamp(seconds, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def recovery_enabled(config: Any) -> bool:
    """True when a recognized subscription limit makes a plan request wait (see the module docstring)."""
    worker = config.worker
    return bool(config.github.planning.subscription_recovery and worker.retry_enabled and worker.subscription_enabled)


def limit_of(result: Any) -> SubscriptionLimit | None:
    """The subscription limit a FAILED planner run reported (None: none, or not a failed run)."""
    details = getattr(result, "details", None)
    if getattr(result, "status", None) != "failed" or not isinstance(details, Mapping):
        return None
    return SubscriptionLimit.from_dict(details.get("subscription_limit"))


def _until(wait: Any) -> float | None:
    until = wait.get("until_epoch") if isinstance(wait, Mapping) else None
    return None if isinstance(until, bool) or not isinstance(until, (int, float)) else float(until)


def request_wait(request: Mapping[str, Any] | None, event_id: Any = None) -> dict[str, Any] | None:
    """The unresumed wait of a plan record's *request* (of label event *event_id*, when given); else None."""
    if not isinstance(request, Mapping) or (event_id is not None and request.get("id") != event_id):
        return None
    wait = request.get("subscription_wait")
    if not isinstance(wait, dict) or wait.get("resumed_at") or _until(wait) is None:
        return None
    return wait


def request_binding(request: Mapping[str, Any] | None, event_id: Any) -> dict[str, Any] | None:
    """The recorded subscription binding of the request of label event *event_id* — its `subscription_wait`, resumed
    OR NOT (None: the request never waited). It lasts as long as the request itself: a resumed planner run that was
    cancelled, unavailable or interrupted leaves the same unfinished request, which `resume_problem` still checks;
    only a new label event replaces it. Whether the request still WAITS is `request_wait`."""
    if not isinstance(request, Mapping) or request.get("id") != event_id:
        return None
    wait = request.get("subscription_wait")
    return wait if isinstance(wait, dict) and _until(wait) is not None else None


def pending_wait(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """The wait of a plan record (raw dict) whose request is PENDING — it resumes by itself once the cooldown is
    over (see the module docstring); None: no pending request (withdrawn, refused, answered or never waited)."""
    request = raw.get("request") if isinstance(raw.get("request"), Mapping) else {}
    wait = request_wait(request)
    if raw.get("status") != "planning" or wait is None or wait.get("ended") \
            or request.get("id") in (raw.get("handled_requests") or []):
        return None
    return wait


def cooldown(store: Any, now: float) -> dict[str, Any] | None:
    """Until when NO planner request may be made (None: none is held back): the latest unresumed wait of any plan
    record's request, PENDING OR NOT (withdrawn, refused, in attention) — the record is the only file written, so
    nothing can lag behind it, and a wait is replaced only by a request made after it expired."""
    best: dict[str, Any] = {}
    for raw in store.list_records("plan"):
        wait = request_wait(raw.get("request"))
        until = _until(wait)
        if wait is None or until is None or until <= now:
            continue
        if not best or until > float(best["until_epoch"]):
            best = {"until_epoch": until, "until": wait.get("until"), "feature": raw.get("id"),
                    "issue": raw.get("issue_number"), "request": (raw.get("request") or {}).get("id"),
                    "message": wait.get("message"), "reliable": wait.get("reliable")}
    return best or None


def plan_wait(request: Mapping[str, Any] | None, limit: SubscriptionLimit, now: float, config: Any,
              spec_sha: str) -> tuple[dict[str, Any], str]:
    """The request's next `subscription_wait` after *limit* was reported at *now*, and why the request must stop
    waiting ('' : it waits). Pure (subscription_limit.next_wait, planning's own budget)."""
    worker, planning = config.worker, config.github.planning
    wait, problem = next_wait((request or {}).get("subscription_wait"), limit, now,
                              interval_seconds=worker.subscription_recheck_interval_seconds,
                              max_wait_seconds=planning.subscription_max_wait_seconds,
                              max_rechecks=planning.subscription_max_rechecks, where="github.planning",
                              subject="plan request")
    return {**wait, "spec_sha256": spec_sha, "provider": planning.provider, "model": planning.model}, problem


def resume_problem(record: Any, issue: Any, config: Any, wait: Mapping[str, Any], spec_sha: str) -> str:
    """Why the waiting request may NOT resume ('' : its recorded binding still holds)."""
    planning = config.github.planning
    if (record.issue_id, record.node_id) != (issue.id, issue.node_id):
        return "the Issue's identity changed while the plan request waited for the subscription"
    if wait.get("spec_sha256") != spec_sha:
        return ("the Issue's title or body changed while the plan request waited for the subscription; remove and "
                "re-add the label to plan the current text")
    if (wait.get("provider"), wait.get("model")) != (planning.provider, planning.model):
        return (f"the planning provider or model changed while the plan request waited ({wait.get('provider')}/"
                f"{wait.get('model')} → {planning.provider}/{planning.model}); no other model is ever substituted")
    return ""


def wait_text(wait: Mapping[str, Any]) -> str:
    """One line for people: until when, how reliable, how many notices."""
    how = (f"reset reported by Claude Code ({wait.get('reset_source')})" if wait.get("reliable") else
           "no reliable reset time: conservative recheck")
    return (f"waits for the Claude Code subscription until {wait.get('until')} ({local_time(_until(wait))}; {how}; "
            f"limit notice(s) {wait.get('notices')}; planner {wait.get('provider')}/{wait.get('model')})")


def planning_view(store: Any) -> list[dict[str, Any]]:
    """The PENDING plan requests that wait for the subscription, and those that stopped waiting (operator attention);
    read-only, local, never Issue text. The cooldown itself is `cooldown` (it may outlast every pending request).
    Issue #104 (B5): an authorized request the shared availability defers is `waiting-shared` — a fresh one (no local
    wait) from what the planning pass recorded (subscription_deferrals.py), one whose own wait is pending carries it as
    `shared`."""
    from .subscription_deferrals import current  # pylint: disable=import-outside-toplevel
    shared = {e.get("issue"): e for e in current(store, "planning", time.time()).values()}  # B6: ledger-backed only
    rows = []
    for raw in store.list_records("plan"):
        request = raw.get("request") if isinstance(raw.get("request"), Mapping) else {}
        attention = raw.get("attention") if isinstance(raw.get("attention"), Mapping) else {}
        wait = request.get("subscription_wait") if isinstance(request.get("subscription_wait"), Mapping) else None
        if pending_wait(raw) is not None:
            category = WAITING_SUBSCRIPTION
        elif raw.get("status") == "attention" and attention.get("kind") == ATTENTION_KIND:
            category = SUBSCRIPTION_ATTENTION
        else:
            continue
        rows.append({"issue": raw.get("issue_number"), "feature": raw.get("id"), "category": category,
                     "request": request.get("id"), "actor": request.get("actor"), "attempts": raw.get("attempts"),
                     "wait": dict(wait or {}), "reason": attention.get("reason", ""),
                     "shared": shared.pop(raw.get("issue_number"), None) if category == WAITING_SUBSCRIPTION else None})
    rows += [{"issue": issue, "feature": entry.get("feature"), "category": WAITING_SHARED,
              "request": entry.get("label_event"), "actor": entry.get("actor"), "attempts": 0, "wait": {},
              "reason": "", "shared": entry} for issue, entry in shared.items()]
    return sorted(rows, key=lambda r: (r["issue"] or 0))


def planning_state(rows: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The Worker's state from the plan requests (review_worker.idle_state): NEEDS_ATTENTION once a request stopped
    waiting, WAITING while one waits (healthy), else None."""
    stopped = [f"the plan request of #{r['issue']} stopped waiting for the Claude Code subscription: {r['reason']} "
               f"(`github planning show {r['issue']}`)" for r in rows if r["category"] == SUBSCRIPTION_ATTENTION]
    if stopped:
        return "NEEDS_ATTENTION", "; ".join(stopped)
    waits = [f"the plan request of #{r['issue']} {wait_text(r['wait'])}" for r in rows
             if r["category"] == WAITING_SUBSCRIPTION]
    waits += [f"the plan request of #{r['issue']} {shared_text(r['shared'])}" for r in rows
              if r["category"] == WAITING_SHARED]
    return ("WAITING", "; ".join(waits)) if waits else None


def shared_text(entry: Mapping[str, Any]) -> str:
    """Issue #104 (B5): one phrase for a request the shared availability defers (no attempt used)."""
    return (f"is deferred by the shared Claude Code subscription availability ({entry.get('scope') or 'scope unknown'} "
            f"{str(entry.get('state') or '').lower()}" + (f" until {entry['until']}" if entry.get("until") else "")
            + "; no planner attempt used, it resumes by itself)")


def cooldown_line(cool: Mapping[str, Any]) -> str:
    """The subscription-wide cooldown, for people — not a request (it may outlast every pending request)."""
    return (f"Planner subscription cooldown (all Issues; not a plan request): no planner request before "
            f"{cool['until']} ({local_time(cool['until_epoch'])}); limit reported by the request of #{cool['issue']}: "
            f"{cool['message']}")


def status_lines(row: Mapping[str, Any], indent: str = "  ") -> list[str]:
    """`worker status` / `worker waiting` / `worker attention` lines for one plan request (never Issue text)."""
    wait, shared = row.get("wait") or {}, row.get("shared") or {}
    held = [f"{indent}Shared availability: {shared_text(shared)} (since {shared.get('since')})"] if shared else []
    if row["category"] == WAITING_SHARED:
        local = shared.get("local") or {}
        return [f"{row['feature']}:", f"{indent}Planning: WAITING_SHARED (authorized request: label event "
                f"{row['request']} by {row['actor']}; no planner attempt used; it resumes by itself)", *held,
                f"{indent}Local recovery: " + (f"its own wait until {local.get('until')}, at most until "
                                                f"{local.get('deadline')}" if local else "none (no local wait)"),
                f"{indent}action: none — the request stays authorized and unanswered; nothing is reset or cleared"]
    if row["category"] == WAITING_SUBSCRIPTION:
        return [f"{row['feature']}:", f"{indent}Planning: WAITING_SUBSCRIPTION (pending authorized request: label "
                f"event {row['request']} by {row['actor']}; it resumes by itself)",
                f"{indent}Resume after: {wait.get('until')} ({local_time(_until(wait))})", *held,
                f"{indent}Planner attempts consumed: {row['attempts']}",
                f"{indent}Limit notices: {wait.get('notices')} (since {wait.get('since')}; "
                f"{'reset reported by Claude Code' if wait.get('reliable') else 'conservative recheck'})",
                f"{indent}Provider: {wait.get('provider')} (Claude Code)", f"{indent}Model: {wait.get('model')}"]
    return [f"{row['feature']}:", f"{indent}Planning: SUBSCRIPTION_EXHAUSTED — operator attention: {row['reason']}",
            f"{indent}action: once the subscription is available, remove and re-add `worker:plan` on #{row['issue']} "
            "(a new request)"]
