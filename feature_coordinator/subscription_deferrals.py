"""Issue #104 (B5): the launches the shared subscription availability defers NOW, as the components keep them for the
reports (subscription_report.py) — the coordinator flag `subscription-deferrals`.

A request a PRELIMINARY check defers is in no record: nothing is counted or written for it, by design. So the components
that defer one — the planning pass, the AI review step and run, the Worker's task selection — keep what each of them
defers now (key → component, subject, redacted scope, state, until, reason, since, its own local recovery wait and
deadline). The flag is written only when that set changes (a waiting Worker writes nothing per cycle) — entries are made
only while shared availability is active, and a component that is no longer covered drops its own — it is reporting
metadata only (no decision reads it), and older code never reads it.
"""

from __future__ import annotations

from typing import Any, Mapping

from .errors import CoordinatorError
from .model import utc_now
from .subscription_availability import Admission
from .subscription_limit import iso, scrub
from .subscription_scope import redacted

DEFERRALS_FLAG = "subscription-deferrals"


def deferral(component: str, subject: str, decision: Admission, now: float, **extra: Any) -> dict[str, Any]:
    """One deferred launch as `note_deferrals` keeps it (redacted scope; never identity material)."""
    return {"component": component, "subject": scrub(subject, 200), "scope": redacted(decision.scope)
            if decision.scope else "", "state": decision.state, "until": iso(decision.until),
            "reason": scrub(decision.reason, 300), "since": iso(now), **extra}


def note_deferrals(store: Any, component: str, entries: Mapping[str, dict[str, Any]], *,
                   keys: Any = None) -> None:
    """Record what *component* defers now: *entries* replace its entries (only those in *keys*, when given); an
    entry seen before keeps its `since`. Written only when something changed; never raises (reporting only)."""
    try:
        mine = [k for k, v in deferrals(store).items()
                if v.get("component") == component and (keys is None or k in keys)]
        if not entries and not mine:  # nothing recorded, nothing to record: no lock, no write
            return
        with store.transaction():
            flag = store.get_flag(DEFERRALS_FLAG) or {}
            old = dict(flag.get("entries") or {})
            replaced = set(keys) if keys is not None else {k for k, v in old.items() if v.get("component") == component}
            new = {k: v for k, v in old.items() if k not in replaced}
            for key, entry in entries.items():
                new[key] = {**entry, "since": (old.get(key) or {}).get("since") or entry.get("since")}
            if new != old:
                store.set_flag(DEFERRALS_FLAG, {"entries": new, "updated_at": utc_now()})
    except (CoordinatorError, OSError, ValueError, AttributeError):
        return


def deferrals(store: Any) -> dict[str, dict[str, Any]]:
    """The recorded deferrals (read-only; {} when none or unreadable)."""
    try:
        entries = (store.get_flag(DEFERRALS_FLAG) or {}).get("entries") or {}
    except (CoordinatorError, OSError, ValueError, AttributeError):
        return {}
    return {str(k): dict(v) for k, v in entries.items() if isinstance(v, dict)}


def current(store: Any, component: str, now: float) -> dict[str, dict[str, Any]]:
    """B6: *component*'s recorded deferrals that the shared record still backs at *now* — an entry whose scope the
    ledger shows AVAILABLE (a probe succeeded, an operator cleared it) or no longer holds is stale and dropped: the
    flag never outlives the ledger in a report. An unreadable record keeps them (covered launches stay deferred)."""
    from .subscription_availability import AVAILABLE, view  # pylint: disable=import-outside-toplevel
    from .subscription_ledger import load  # pylint: disable=import-outside-toplevel
    entries = {k: v for k, v in deferrals(store).items() if v.get("component") == component}
    if not entries:
        return {}
    try:
        record = load(store)
    except (CoordinatorError, OSError, ValueError):
        return entries
    holding = {redacted(scope) for scope, data in record.scopes.items()
               if view(data, now, record.rebuilt_epoch).state != AVAILABLE}
    return {k: v for k, v in entries.items() if v.get("scope") in holding}
