"""Issue #104 (B5): the shared subscription availability as the Worker reports it — READ-ONLY and redacted.

  shared_view     every recorded scope, shown only redacted (`claude-code #1a2b3c4d`), and what it means for the Worker:
                    available               nothing held back;
                    cooling                 a healthy wait — until when, how long still, the observation it ends with
                                            (component, subject, when observed, the reset Claude Code reported when
                                            reliable), then the first covered launch probes;
                    probe-due               the cooldown is over: the next covered launch is the single probe;
                    probing                 the probe's processes run (an active probe is not an error);
                    probe-unsettled         its processes ended and its component has not judged its result yet;
                    probe-abandoned         nothing of it lives: released at the Worker's next cycle (never a success);
                    probe-ownership-unknown its processes cannot be identified: NEEDS AN OPERATOR (attention);
                  and, for the whole record, `readable: false` when it is unreadable or invalid: NEEDS AN OPERATOR —
                  covered launches stay deferred (fail closed) and no scope is shown as available. Further: the next
                  eligible covered launch, the probe and its holder, the launches deferred NOW (`deferred`, below),
                  operator clears recorded but not applied yet, and each condition's operator action. A shared cooldown
                  is a healthy wait; it never suggests resetting a component's local retry budget, and an operator
                  clear is offered only where nothing else can end the condition. Nothing is created, written, asked
                  of a model or of GitHub, and no request's lifecycle changes.
  deferred        (subscription_deferrals.py) the smallest durable addition B5 needs: a request a PRELIMINARY check
                  defers is in no record (nothing is counted or written for it), so the components that defer one — the
                  planning pass, the AI review step and run, the Worker's task selection — keep the coordinator flag
                  `subscription-deferrals`: what each of them defers NOW (key → component, subject, redacted scope,
                  state, until, reason, since, its own local recovery wait and deadline). It is written only when that
                  set changes (a waiting Worker writes nothing per cycle), it is reporting metadata only (no decision
                  reads it), and older code never reads it. The view keeps an entry only while its scope still holds
                  launches back (and a task entry while the task is ready, a review entry while its feature is in
                  review).
"""

from __future__ import annotations

from typing import Any, Mapping

from .errors import CoordinatorError
from .model import FeatureState, TaskState
from .subscription_availability import AVAILABLE, COOLING, PROBE_DUE, PROBING, view
from .subscription_deferrals import deferrals
from .subscription_ledger import load, pending_clears, probe_status
from .subscription_limit import iso, scrub
from .subscription_scope import SubscriptionKeyError, activation_problem, directory, redacted
from .task_availability import settled_hook

KINDS = {AVAILABLE: "available", COOLING: "cooling", PROBE_DUE: "probe-due", PROBING: "probing"}
ACTIONS = {
    "available": "none",
    "cooling": "none — covered Claude Code launches resume by themselves after the cooldown (the first one probes); "
               "components' local retry budgets need no reset",
    "probe-due": "none — the next covered Claude Code launch is the single probe",
    "probing": "none — the probe settles when its run ends; no second probe starts meanwhile",
    "probe-unsettled": "none — its component settles the probe when it collects the result (the Worker's next step)",
    "probe-abandoned": "none — the Worker releases it at its next cycle (never as a recovery)",
    "probe-ownership-unknown": "make sure no process of the probe {holder} still runs, then end it with "
                               "`python -m feature_coordinator worker subscription clear '{shown}' --reason …` "
                               "(a dry run; add --apply)",
    "unreadable": "covered Claude Code launches stay deferred (fail closed) until the record is repaired: "
                  "`python -m feature_coordinator worker subscription rebuild --reason …` (a dry run; on a quiescent "
                  "coordinator — the Worker paused and stopped, no foreground launch — add --apply --quiescent)",
    "key": "covered Claude Code launches stay deferred (fail closed): restore the scope key from the backup that "
           "matches this state (docs_agents/coordination/subscription-availability-runbook.md, key recovery); only "
           "when none exists: `python -m feature_coordinator worker subscription rebuild --new-key --reason …` "
           "(a dry run; on a quiescent coordinator add --apply --quiescent; every account then probes again)",
}


# -- the view ------------------------------------------------------------------------------------------------------

def _probe(probe: Mapping[str, Any], store: Any, config: Any) -> tuple[str, str]:
    """(kind, why) of a reservation, read-only (/proc and the components' records)."""
    plain, why = probe_status(probe)  # processes (or a reserving process still starting it) alone
    if plain == "unknown":
        return "probe-ownership-unknown", why
    if plain == "active":
        return "probing", why
    judged, why = probe_status(probe, settled=settled_hook(store, config))
    return ("probe-unsettled", why) if judged == "active" else ("probe-abandoned", why)


def _scope_row(scope_id: str, scope: Mapping[str, Any], rebuilt: float, now: float, store: Any,  # pylint: disable=too-many-arguments
               config: Any) -> dict[str, Any]:
    seen = view(scope, now, rebuilt)
    shown, source, probe = redacted(scope_id), seen.source or {}, seen.probe or {}
    kind = KINDS.get(seen.state, seen.state.lower())
    probe_row = None
    if probe:
        probe_kind, why = _probe(probe, store, config)
        probe_row = {"holder": probe.get("holder"), "component": probe.get("component"),
                     "subject": probe.get("subject"), "granted_at": probe.get("granted_at"),
                     "started": bool(probe.get("started")), "status": probe_kind, "why": scrub(why, 200)}
        if seen.state == PROBING or probe_kind == "probe-ownership-unknown":
            kind = probe_kind
    remaining = max(round(seen.until - now), 0) if seen.until else None
    next_launch = {"available": "now", "cooling": f"{iso(seen.until)} (in {remaining}s), then the first covered "
                   "launch probes", "probe-due": "now — the next covered launch is the single probe",
                   "probe-abandoned": "now — after the Worker releases the abandoned probe",
                   "probe-ownership-unknown": "after an operator clear"}.get(
                       kind, f"after the probe {probe.get('holder')} settles")
    return {"shown": shown, "state": seen.state, "kind": kind, "until": iso(seen.until), "until_epoch": seen.until,
            "remaining_seconds": remaining, "next_launch": next_launch, "generation": seen.generation,
            "unsettled": seen.unsettled, "rebuilt": bool(rebuilt and kind != "available"),
            "source": {"component": source.get("component"), "subject": source.get("subject"),
                       "observed_at": source.get("observed_at"), "reliable": source.get("reliable"),
                       "reset_at": source.get("reset_at") if source.get("reliable") else None,
                       "limit_type": source.get("limit_type"), "message": source.get("message")} if source else None,
            "probe": probe_row, "resolved": {k: (scope.get("resolved") or {}).get(k) for k in ("at", "holder")}
            if scope.get("resolved") else None,
            "cleared": {k: (scope.get("cleared") or {}).get(k) for k in ("at", "actor", "reason")}
            if scope.get("cleared") else None,
            "action": ACTIONS[kind].format(holder=probe.get("holder"), shown=shown) if kind in ACTIONS else "none"}


def _current(entry: Mapping[str, Any], store: Any, kinds: Mapping[str, str], readable: bool) -> bool:
    """Whether a recorded deferral still describes something held back now."""
    if readable and kinds.get(str(entry.get("scope")), "available") == "available":
        return False
    try:
        if entry.get("component") == "task":
            return store.load_task(str(entry.get("task"))).state is TaskState.READY
        if entry.get("component") == "review":
            return store.load_feature(str(entry.get("feature"))).state is FeatureState.REVIEW
    except (CoordinatorError, KeyError, ValueError):
        return False
    return True


def shared_view(store: Any, config: Any, now: float) -> dict[str, Any]:
    """The shared availability for the Worker's reports (see the module docstring). Read-only."""
    inactive = activation_problem(config)
    out: dict[str, Any] = {"active": not inactive, "inactive_because": inactive or None, "readable": True,
                           "problem": "", "scopes": [], "deferred": [], "pending_clears": [], "attention": [],
                           "healthy": True}
    entries = deferrals(store) if not inactive else {}  # inactive: nothing is held back
    if inactive and not entries and not directory(store.root).exists():
        return out
    try:
        record = load(store)  # active: also a missing record of earlier state, or a missing key (fail closed)
    except CoordinatorError as exc:
        out.update(readable=False, problem=scrub(exc, 300))
        if inactive:  # an unreadable record holds nothing back while shared availability is inactive
            return out
        kind = "key" if isinstance(exc, SubscriptionKeyError) else "unreadable"
        out["healthy"] = False
        out["attention"].append({"kind": kind, "scope": None, "action": ACTIONS[kind],
                                 "reason": ("the subscription scope key the shared record depends on: "
                                            if kind == "key" else "the shared subscription availability record is "
                                            "unreadable, invalid or missing: ") + scrub(exc, 200)})
        out["deferred"] = sorted((e for e in entries.values() if _current(e, store, {}, False)),
                                 key=lambda e: (str(e.get("component")), str(e.get("subject"))))
        return out
    rows = [_scope_row(s, v, record.rebuilt_epoch, now, store, config) for s, v in sorted(record.scopes.items())]
    out["scopes"] = rows
    for row in rows if not inactive else []:
        if row["kind"] == "probe-ownership-unknown":
            out["attention"].append({"kind": row["kind"], "scope": row["shown"], "action": row["action"],
                                     "reason": f"{row['shown']}: the probe {row['probe']['holder']} cannot be "
                                               f"attributed to a process ({row['probe']['why']})"})
    kinds = {row["shown"]: row["kind"] for row in rows}
    out["deferred"] = sorted((e for e in entries.values() if _current(e, store, kinds, True)),
                             key=lambda e: (str(e.get("component")), str(e.get("subject"))))
    out["pending_clears"] = [str(i.get("request")) for i in pending_clears(store, record)]
    out["healthy"] = not out["attention"]
    return out


# -- lines for people -------------------------------------------------------------------------------------------------

def scope_line(row: Mapping[str, Any]) -> str:
    """One scope: state, why, when the next covered launch may start, the probe."""
    text = f"{row['shown']}: {row['kind'].upper()}"
    source = row.get("source") or {}
    if row["kind"] == "cooling":
        how = (f"reset reported by Claude Code: {source.get('reset_at')}" if source.get("reliable") else
               "no reliable reset time: conservative recheck")
        text += (f" until {row['until']} ({row['remaining_seconds']}s left; {how}) — limit reported by "
                 f"{source.get('component')} {source.get('subject')} at {source.get('observed_at')}")
    elif source and row["kind"] != "available":
        text += f" — {row['unsettled']} unsettled limit(s), the newest by {source.get('component')} " \
                f"{source.get('subject')} at {source.get('observed_at')}"
    if row.get("rebuilt"):
        text += " (rebuilt record: a probe must verify it first)"
    text += f"; next covered launch: {row['next_launch']}"
    probe = row.get("probe")
    if probe:
        text += (f"; probe {probe['holder']} ({probe['component']}: {probe['subject']}) reserved "
                 f"{probe['granted_at']}, "
                 f"{'started' if probe['started'] else 'not started'}, {probe['status']}")
    return text


def deferral_line(entry: Mapping[str, Any]) -> str:
    """One launch the shared availability holds back now (no model request, nothing counted)."""
    local = entry.get("local") or {}
    own = (f"; its own subscription wait: until {local.get('until')}, at most until {local.get('deadline')}"
           if local else "; no local recovery wait")
    return (f"{entry.get('component')} {entry.get('subject')}: deferred by the shared availability "
            f"({entry.get('scope') or 'scope unknown'} {str(entry.get('state') or '').lower()}"
            + (f" until {entry['until']}" if entry.get("until") else "") + f") since {entry.get('since')} — no model "
            f"request, nothing counted{own}")


def view_lines(shared: Mapping[str, Any], *, deferred: bool = True) -> list[str]:
    """The shared availability as `worker status` / `worker waiting` show it ([] when there is nothing to say)."""
    lines = [f"shared subscription availability unreadable — {a['reason']}; action: {a['action']}"
             for a in shared["attention"] if a["kind"] == "unreadable"]
    lines += [f"shared subscription {scope_line(row)}" for row in shared["scopes"] if row["kind"] != "available"]
    if deferred:
        lines += [f"  {deferral_line(entry)}" for entry in shared["deferred"]]
    if shared["pending_clears"]:
        lines.append(f"shared subscription: operator clear(s) recorded, not applied yet: "
                     f"{', '.join(shared['pending_clears'])} (the Worker completes them as recorded)")
    return lines


def summary(shared: Mapping[str, Any]) -> str:
    """One phrase for `worker health` ('' : nothing held back)."""
    if not shared["readable"]:
        return "shared subscription availability UNREADABLE (covered launches deferred)"
    held = [f"{row['shown']} {row['kind']}" + (f" until {row['until']}" if row["kind"] == "cooling" else "")
            for row in shared["scopes"] if row["kind"] != "available"]
    return f"shared subscription: {', '.join(held)}; deferred {len(shared['deferred'])}" if held else ""
