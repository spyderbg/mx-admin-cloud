"""Issue #104 (B2): the durable shared availability — ONE authoritative record, written only by coordinator processes
under the coordinator lock (subscription_availability.py: the record and its pure policy; subscription_scope.py: the
verified scope, when shared availability is active, and the trust model).

Writes. Every change is ONE atomic replacement of `<state>/subscription/availability.json` (store.atomic_write_json:
a temporary file, fsync, rename, fsync of the directory) under `coordinator.lock`, its revision checked: a crash
leaves the old or the new record, never a mixture. The record's own `history` is the audit of record; the matching
events.jsonl line follows the write and carries everything `rebuild` needs (the whole observation, the whole
reservation and start, each settlement's generation and time). A lock does not make two files atomic together, so
the ORDER decides what a crash between them leaves; the shared record is written first, the caller's own record after
it ("ledger first"):

  before observe   the component's durable evidence (the CLI output, the task's evidence event, the reviewer's result
                   file) still exists: its settlement re-observes it, or `reconcile` adds it — never at or below
                   `floor_epoch`, so a resolved or cleared observation is never resurrected
  after observe    the observation is durable before the component settles: the cooldown is in force (the safe side);
                   the component's own recovery observes the same id again later (`duplicate`: nothing changes)
  probe start      `admit` records the reservation — holder, the generation it is authorized against, the reserving
                   process and the process tags its launch will carry — BEFORE anything starts; `start_probe` records
                   the process that starts the CLI and its tags, BEFORE it starts. After a crash `recover_probes`
                   keeps the reservation while its probe process or any process carrying one of its tags lives
                   (whatever the component's own record says), while the component's record shows its outcome still
                   to be judged (a reviewer's result not collected, a task launch in flight), or — not started yet —
                   while its reserving process lives and the component has not settled the launch; it releases it,
                   never as a success, once all are gone; an identity it cannot read keeps it reserved (fail closed)
  after success    `release(success)` is durable before the component completes locally; repeating it is recognized
  clear            the operator's intent (request id, the generation it covers, its time) is appended to events.jsonl
                   first, then the record is written. A recorded intent IS the decision: a crash in between leaves the
                   cooldown in force until `complete_clears` (the Worker, the next `worker subscription clear`) or a
                   `rebuild` applies exactly that intent — the same way in both: it settles only the generations it
                   covered and drops only a reservation granted before it, so a newer observation or probe survives

Probe ownership. Only the current holder settles a reservation: a limit through `observe(..., holder=)`, a success or
an inconclusive end through `release`. Only `release(success)` by the current holder is a recovery, and it settles only
the generation the probe was authorized against — a newer observation stays. Cancellation, timeouts, malformed output,
unrelated failures and abandoned probes are never a recovery; an unknown holder changes nothing.

Initialization (PR #105 review). The record is written BEFORE its scope key: `_save` writes the first record with the
new key's check (`key_check`), then `subscription-initialized`, then the key (O_EXCL). So a key never exists without
its record: an ABSENT record is a first initialization only while no key, no set-aside record and no earlier shared
event exists (`missing_problem`); anything else fails closed. A key is created only while nothing durable depends on
an earlier one (`key_dependency`: a scope in the record, or an event naming a scope since the last initialization) —
an interrupted initialization is completed, a lost key never regenerated (subscription_scope.SubscriptionKeyError).

Corruption. An unreadable, invalid or missing record raises StateDirError and callers fail closed. `rebuild` (an
operator decision, under the coordinator lock and decided again there) keeps the original aside, then replaces it in
ONE atomic write — the record is never absent — by a replay of events.jsonl in order (observations with their original
generations, clears and recoveries, reservations) plus the run-bound component evidence under the acceptance rules
(subscription_runs.run_evidence). It is refused while a covered run admitted before the record broke still runs
(nothing new is admitted while it is unreadable). Rebuilt evidence may still be incomplete, so the rebuilt record's
`rebuilt_epoch` keeps every scope out of AVAILABLE until a probe granted after the rebuild succeeds or an operator
clears. A lost key is restored from a backup, or replaced by `rebuild(new_key=True)`: no scope, every account probes.
"""

from __future__ import annotations

import json
import os
import secrets
from typing import Any, Callable, Iterable, Mapping, Sequence

from .errors import StateDirError
from .issue_sync import SimulatedCrash
from .locks import ProcessIdentity
from .model import utc_now
from .store import atomic_write_json
from .subscription_availability import (
    COMPONENTS, HOLDER, PROBE, PROBING, RECORD_ID, AvailabilityRecord, Admission, acceptance, admission, counted,
    describe, identity_problem, known_generation, new_scope, observation_problem, probe_problem, prune, tags_problem,
    view,
)
from .subscription_limit import iso, scrub
from .subscription_scope import (
    KEY_BYTES, SubscriptionKeyError, checked_key, directory, ensure_directory, key_check, key_path, redacted,
    valid_scope, write_key,
)
from .subscription_scope import scope_id as derive_scope
from .supervisor import tagged_processes

RELEASE_OUTCOMES = ("success", "inconclusive")
OBSERVED_EVENT = "subscription-observed"
RESERVED_EVENT = "subscription-probe-reserved"
STARTED_EVENT = "subscription-probe-started"
RELEASED_EVENT = "subscription-probe-released"
ABANDONED_EVENT = "subscription-probe-abandoned"
CLEAR_INTENT_EVENT = "subscription-clear-requested"
CLEARED_EVENT = "subscription-cleared"
RECOVERED_EVENT = "subscription-recovered"
INITIALIZED_EVENT = "subscription-initialized"
REBUILT_EVENT = "subscription-rebuilt"
ASIDE = ".aside-"                       # `availability.json.aside-<time>`: a record (or key) an operator recovery kept


# -- the record --------------------------------------------------------------------------------------------------------

def load(store: Any) -> AvailabilityRecord:
    """The shared availability (an empty one before its first initialization). StateDirError (fail closed) when it is
    unreadable or invalid, or missing although earlier state shows it was initialized (`missing_problem`);
    SubscriptionKeyError when the scope key it depends on is missing, unreadable or another key."""
    raw = store.load_record("subscription", RECORD_ID)
    if raw is None:
        problem = missing_problem(store)
        if problem:
            raise (StateDirError if os.path.lexists(key_path(store.root)) else SubscriptionKeyError)(problem)
        return AvailabilityRecord()
    record = AvailabilityRecord.from_dict(raw)
    checked_key(store.root, record.key_check, lambda: key_dependency(store, record.scopes))
    return record


def _events(store: Any) -> list[dict[str, Any]]:
    try:
        return store.events()
    except (OSError, ValueError) as exc:
        raise StateDirError(f"events.jsonl cannot be read: {scrub(exc, 200)}") from exc


def key_dependency(store: Any, scopes: Mapping[str, Any], events: Sequence[Mapping[str, Any]] | None = None) -> str:
    """What durable state depends on the CURRENT scope key ('' : nothing — it may be created): a scope in the record,
    or an events.jsonl line naming a scope since the key was last (re)initialized (a run bound to it, an observation,
    a deferral). Read only when the key is absent."""
    if scopes:
        return f"the shared record holds {len(scopes)} scope(s) derived under it"
    named = False
    for event in _events(store) if events is None else events:
        kind = str(event.get("kind"))
        if kind == INITIALIZED_EVENT:
            named = False
        elif kind.startswith("subscription-") and valid_scope(event.get("scope")):
            named = True
    return "events.jsonl records subscription state under it" if named else ""


def missing_problem(store: Any, events: Sequence[Mapping[str, Any]] | None = None) -> str:
    """Why an ABSENT record is not a first initialization ('' : it is one): its key exists (the record is always
    written before its key), an earlier record was set aside, or events.jsonl shows earlier shared state."""
    folder = directory(store.root)
    if os.path.lexists(key_path(store.root)):
        return ("the shared availability record is missing although its scope key exists (previously initialized "
                "state): `worker subscription rebuild`")
    if folder.is_dir() and any(folder.glob(f"{RECORD_ID}.json{ASIDE}*")):
        return ("the shared availability record is missing; an earlier one was set aside: `worker subscription "
                "rebuild`")
    for event in _events(store) if events is None else events:
        kind = str(event.get("kind"))
        if kind in (INITIALIZED_EVENT, REBUILT_EVENT) or (kind.startswith("subscription-")
                                                            and valid_scope(event.get("scope"))):
            return ("the shared availability record and its scope key are missing, but events.jsonl records earlier "
                    "shared state: restore both from a backup, or `worker subscription rebuild --new-key`")
    return ""


def _save(store: Any, record: AvailabilityRecord, faults: set[str] | None = None) -> None:
    """Write *record* (revision-checked). Every writer `load`s first in the same transaction, so an absent key here
    means nothing durable depends on one: this write initializes it — the record with the new key's check FIRST, then
    `subscription-initialized`, then the key (O_EXCL). A crash in between leaves a record with no scope and no key:
    the next initialization replaces its check (nothing was derived under the lost key)."""
    ensure_directory(store.root)
    fresh = None
    if not os.path.lexists(key_path(store.root)):
        fresh = secrets.token_bytes(KEY_BYTES)
        record.key_check = key_check(fresh)
    elif not record.key_check:
        record.key_check = key_check(checked_key(store.root, "", lambda: "") or b"")
    record.updated_at = utc_now()
    store.save_record("subscription", record)
    if fresh is not None:
        store.append_event(INITIALIZED_EVENT, key_check=record.key_check)
        _fault(faults, "crash-after-subscription-initialized")
        write_key(store.root, fresh)


def initialize(store: Any, *, faults: set[str] | None = None) -> bytes:
    """Create the scope key (subscription_scope.load_key): only while nothing durable depends on an earlier one —
    `load` refuses otherwise (SubscriptionKeyError: never regenerated automatically). Keeps every other field of an
    existing record (a rebuild's epoch)."""
    with store.transaction():
        record = load(store)
        key = checked_key(store.root, record.key_check, lambda: key_dependency(store, record.scopes))
        if key is not None:
            return key
        _save(store, record, faults)  # no key: `_save` gives the record the new key's check (a stale one included)
        return checked_key(store.root, record.key_check, lambda: "") or b""


def load_key(store: Any, *, create: bool) -> bytes | None:
    """The protected local scope key, checked against the shared record (None: there is none yet and *create* is false
    — read-only callers never create it). Created only while nothing durable depends on an earlier key (a first
    initialization, or one a crash interrupted), under the coordinator lock, by `initialize`: the record with the new
    key's check is written BEFORE the key, so a key never exists without the record that names it. Anything else:
    SubscriptionKeyError (fail closed; subscription_scope)."""
    if not create:
        if not os.path.lexists(directory(store.root)):
            return None
        record = load(store)  # checks the key against the record (and what depends on it when it is absent)
        return checked_key(store.root, record.key_check, lambda: "")
    with store.transaction():
        ensure_directory(store.root)
        return initialize(store)


def scope_for(store: Any, identity: str | None, *, create: bool = True) -> str | None:
    """The scope of *identity* (None: no identity, or no key yet and *create* is false)."""
    if not identity:
        return None
    key = load_key(store, create=create)
    return derive_scope(key, identity) if key is not None else None


def _fault(faults: set[str] | None, name: str) -> None:
    if faults is not None and name in faults:
        faults.discard(name)
        raise SimulatedCrash(name)


def _history(scope: dict[str, Any], kind: str, now: float, **fields: Any) -> None:
    scope["history"].append({"at": iso(now), "kind": kind, **fields})


def _scope_arg(scope_id: str) -> str:
    if not valid_scope(scope_id):
        raise ValueError("not a subscription scope id")
    return scope_id


def _holder_arg(holder: str, component: str = "") -> str:
    wrong = bool(component) and not str(holder).startswith(f"{component}:")
    if not isinstance(holder, str) or not HOLDER.match(holder) or wrong:
        raise ValueError(f"not a probe holder of {component or 'a known component'}: {holder!r}")
    return holder


def _tags(tags: Iterable[Sequence[str]]) -> list[list[str]]:
    found = [[str(name), str(value)] for name, value in tags]
    problem = tags_problem(found)
    if problem:
        raise ValueError(problem)
    return found


def _current() -> dict[str, Any]:
    return ProcessIdentity.current().to_dict()


# -- observations ------------------------------------------------------------------------------------------------------

def observe(store: Any, scope_id: str, obs: Mapping[str, Any], *, now: float, holder: str = "",  # pylint: disable=too-many-arguments
            faults: set[str] | None = None) -> str:
    """Record one trusted observation (subscription_availability.observation) for *scope_id*: `recorded`, or why
    not — `duplicate` (already recorded: nothing changes), `superseded` (observed at or before a successful probe's
    reservation or an operator clear) or `folded` (an expired observation older than those pruning dropped). When
    *holder* is the scope's probe holder, the probe ends with this limit (`limit`) in the same write."""
    _scope_arg(scope_id)
    problem = observation_problem(dict(obs))
    if problem:
        raise ValueError(problem)
    with store.transaction():
        record = load(store)
        scope = record.scopes.get(scope_id) or new_scope()
        verdict = acceptance(scope, obs, now)
        probe = scope["probe"]
        ends_probe = bool(holder) and verdict in ("", "duplicate") and bool(probe) and probe["holder"] == holder
        if verdict and not ends_probe:
            return verdict
        entry = {**obs, "generation": scope["generation"] + 1}
        if not verdict:
            scope["generation"] += 1
            scope["observations"].append(entry)
            _history(scope, "observed", now, id=obs["id"], generation=entry["generation"], component=obs["component"],
                     until=obs["until"])
        if ends_probe:
            scope["probe"] = None
            _history(scope, "probe-released", now, holder=holder, outcome="limit", generation=probe["generation"])
        prune(scope, now)
        record.scopes[scope_id] = scope
        _save(store, record)
        _fault(faults, "crash-after-subscription-observed")
        if not verdict:
            store.append_event(OBSERVED_EVENT, scope=scope_id, observation=entry)
        if ends_probe:
            store.append_event(RELEASED_EVENT, scope=scope_id, holder=holder, outcome="limit",
                               generation=probe["generation"])
    return verdict or "recorded"


def reconcile(store: Any, items: Iterable[tuple[str, Mapping[str, Any]]], *, now: float) -> dict[str, int]:
    """Add the observations component records hold that the shared record lacks (their settlement was interrupted
    before `observe`): every acceptance rule applies, so nothing at or below a settlement floor comes back and nothing
    is ever removed. Returns how many were recorded, duplicate, superseded or folded."""
    counts = {"recorded": 0, "duplicate": 0, "superseded": 0, "folded": 0}
    with store.transaction():
        for scope_id, obs in items:
            counts[observe(store, scope_id, obs, now=now)] += 1
    return counts


# -- admission and the single probe ------------------------------------------------------------------------------------

def held(store: Any, scope_id: str, holder: str = "", *, now: float) -> Admission:
    """The admission decision for *holder* without writing anything (preliminary checks and reports). Unreadable:
    StateDirError (fail closed)."""
    record = load(store)
    return admission(record.scopes.get(_scope_arg(scope_id)), holder, now, record.rebuilt_epoch)


def admit(store: Any, scope_id: str, holder: str, *, component: str, subject: str, now: float,  # pylint: disable=too-many-arguments
          tags: Iterable[Sequence[str]] = (), process: Mapping[str, Any] | None = None,
          faults: set[str] | None = None) -> Admission:
    """The authoritative admission of the launch *holder* — call it inside the transaction that writes the launch's
    own write-ahead, so the decision and the spending are ordered by the same lock. `allow` and `defer` write nothing;
    `probe` reserves the single probe (unless *holder* already holds it): the generation it is authorized against,
    the reserving *process* (default: this one) and the process *tags* the launch will carry."""
    _scope_arg(scope_id)
    _holder_arg(holder, component)
    reserved_tags = _tags(tags)
    reserver = dict(process) if process is not None else _current()
    if identity_problem(reserver):
        raise ValueError("the reserving process identity is malformed")
    with store.transaction():
        record = load(store)
        scope = record.scopes.get(scope_id)
        decision = admission(scope, holder, now, record.rebuilt_epoch)
        if decision.verdict != PROBE or (scope is not None and scope["probe"] is not None):
            return decision
        scope = scope or new_scope()
        probe = {"holder": holder, "component": component, "subject": scrub(subject, 200),
                 "generation": scope["generation"], "granted_at": iso(now), "granted_epoch": float(now),
                 "reserver": reserver, "tags": reserved_tags, "started": None}
        scope["probe"] = probe
        _history(scope, "probe-reserved", now, holder=holder, generation=scope["generation"])
        record.scopes[scope_id] = scope
        _save(store, record)
        _fault(faults, "crash-after-probe-reserved")
        store.append_event(RESERVED_EVENT, scope=scope_id, holder=holder, probe=probe)
    return decision


def start_probe(store: Any, scope_id: str, holder: str, *, now: float, process: Mapping[str, Any] | None = None,  # pylint: disable=too-many-arguments
                tags: Iterable[Sequence[str]] = (), faults: set[str] | None = None) -> bool:
    """Record, BEFORE it starts the CLI, the process that runs the probe *holder* and the tags its processes carry.
    False — it must not start — when *holder* does not hold the reservation (unknown, released, cleared), the scope
    is cooling again, or another process already started it."""
    _scope_arg(scope_id)
    _holder_arg(holder)
    runner = dict(process) if process is not None else _current()
    started_tags = _tags(tags)
    if identity_problem(runner):
        raise ValueError("the probe process identity is malformed")
    with store.transaction():
        record = load(store)
        scope = record.scopes.get(scope_id)
        probe = scope["probe"] if scope else None
        if not probe or probe["holder"] != holder or view(scope, now, record.rebuilt_epoch).state != PROBING:
            return False
        started = probe["started"]
        if started is not None:
            return started["process"] == runner and all(t in started["tags"] for t in started_tags)
        probe["started"] = {"at": iso(now), "process": runner, "tags": started_tags}
        _history(scope, "probe-started", now, holder=holder, pid=runner["pid"])
        _save(store, record)
        _fault(faults, "crash-after-probe-started")
        store.append_event(STARTED_EVENT, scope=scope_id, holder=holder, started=probe["started"])
    return True


def _settle_probe(scope: dict[str, Any], probe: Mapping[str, Any], outcome: str, now: float, reason: str) -> None:
    """End *probe* in *scope*: `success` settles the generation it was authorized against (and nothing observed
    before its reservation comes back); anything else only releases it."""
    scope["probe"] = None
    if outcome == "success":
        scope["resolved"] = {"generation": probe["generation"], "before_epoch": probe["granted_epoch"],
                             "at": iso(now), "holder": probe["holder"]}
        scope["floor_epoch"] = max(scope["floor_epoch"], probe["granted_epoch"])
        _history(scope, "resolved", now, holder=probe["holder"], generation=probe["generation"])
    else:
        _history(scope, "probe-released", now, holder=probe["holder"], outcome=outcome, reason=scrub(reason, 200),
                 generation=probe["generation"])
    prune(scope, now)


def _settled_event(store: Any, scope_id: str, probe: Mapping[str, Any], outcome: str, reason: str) -> None:
    if outcome == "success":
        store.append_event(RECOVERED_EVENT, scope=scope_id, holder=probe["holder"], generation=probe["generation"],
                           before_epoch=probe["granted_epoch"])
    else:
        store.append_event(RELEASED_EVENT, scope=scope_id, holder=probe["holder"], outcome=outcome,
                           reason=scrub(reason, 200), generation=probe["generation"])


def release(store: Any, scope_id: str, holder: str, outcome: str, *, now: float, reason: str = "",  # pylint: disable=too-many-arguments
            faults: set[str] | None = None) -> str:
    """The probe *holder* ended without a limit: `success` (it proved the subscription available — a recovery, which
    settles only the generation it was authorized against) or `inconclusive` (cancelled, timed out, malformed output,
    an unrelated failure, refused before it started: the next launch may probe). Returns `resolved`, `released`, or
    `unknown` — not the current holder: nothing changes, and it is never a recovery."""
    _scope_arg(scope_id)
    _holder_arg(holder)
    if outcome not in RELEASE_OUTCOMES:
        raise ValueError(f"a probe ends `success` or `inconclusive` (a limit is observed), not {outcome!r}")
    with store.transaction():
        record = load(store)
        scope = record.scopes.get(scope_id)
        probe = scope["probe"] if scope else None
        if not probe or probe["holder"] != holder:
            repeated = outcome == "success" and scope is not None and (scope["resolved"] or {}).get("holder") == holder
            return "resolved" if repeated else "unknown"
        _settle_probe(scope, probe, outcome, now, reason)
        _save(store, record)
        _fault(faults, "crash-after-probe-released")
        _settled_event(store, scope_id, probe, outcome, reason)
    return "resolved" if outcome == "success" else "released"


def release_holder(store: Any, holder: str, *, now: float, reason: str, except_scope: str = "") -> list[str]:
    """Release, inconclusive, every reservation *holder* still holds (outside *except_scope*): its launch was settled,
    or runs on another subscription. Returns the scopes released. Never a recovery."""
    _holder_arg(holder)
    released = []
    with store.transaction():
        record = load(store)
        for scope_id, scope in record.scopes.items():
            probe = scope["probe"]
            if probe and probe["holder"] == holder and scope_id != except_scope:
                _settle_probe(scope, probe, "inconclusive", now, reason)
                released.append((scope_id, probe))
        if released:
            _save(store, record)
            for scope_id, probe in released:
                _settled_event(store, scope_id, probe, "inconclusive", reason)
    return [scope_id for scope_id, _probe in released]


def _alive(identity: Any) -> bool | None:
    try:
        return ProcessIdentity.from_dict(identity).is_alive()
    except (KeyError, TypeError, ValueError):
        return None


def probe_status(probe: Mapping[str, Any], *, alive: Callable[[Any], bool | None] = _alive,  # pylint: disable=too-many-return-statements
                 tagged: Callable[[str, str], list[int]] = tagged_processes,
                 settled: Callable[[Mapping[str, Any]], bool | None] | None = None) -> tuple[str, str]:
    """(`active` | `abandoned` | `unknown`, why) of a reservation, in this order: an identity that cannot be read —
    `unknown` (fail closed); any live process carrying one of its tags, or its live probe process (the one that
    started the CLI) — `active`, whatever the component's record says; the component's durable record says the
    holder's launch is settled (*settled*: True) — `abandoned`; it says the component has not settled it yet (False:
    e.g. a reviewer's result the Worker has not judged, a task launch still in flight) — `active`; not started and its
    reserving process lives — `active`; else `abandoned`."""
    started = probe.get("started") or None
    for identity in (probe.get("reserver"), started["process"] if started else None):
        if identity is not None and (identity_problem(identity) or alive(identity) is None):
            return "unknown", "its ownership cannot be established (an unreadable process identity)"
    for name, value in [*(probe.get("tags") or []), *((started or {}).get("tags") or [])]:
        pids = tagged(name, value)
        if pids:
            return "active", f"processes {sorted(pids)[:5]} carry its tag {name}"
    if started and alive(started["process"]):
        return "active", f"its probe process {started['process']['pid']} is alive"
    verdict = settled(probe) if settled is not None else None
    if verdict is True:
        return "abandoned", "its launch was settled without a release and none of its processes lives"
    if verdict is False:
        return "active", "its component has not settled it yet (its outcome is still to be judged)"
    if not started and alive(probe.get("reserver")):
        return "active", f"its reserving process {probe['reserver']['pid']} is alive (the launch is starting)"
    return "abandoned", "every process of it is gone and it was never settled"


def recover_probes(store: Any, *, now: float, alive: Callable[[Any], bool | None] = _alive,  # pylint: disable=too-many-arguments
                   tagged: Callable[[str, str], list[int]] = tagged_processes,
                   settled: Callable[[Mapping[str, Any]], bool | None] | None = None,
                   faults: set[str] | None = None) -> list[dict[str, Any]]:
    """Every probe reservation after a restart (or on each service cycle): an abandoned one is released — never as a
    success — so the next launch may probe; an active one stays; one whose ownership is unknown stays reserved (fail
    closed). Returns a row per reservation: scope, holder, status, why."""
    rows: list[dict[str, Any]] = []
    with store.transaction():
        record = load(store)
        changed = []
        for scope_id, scope in record.scopes.items():
            probe = scope["probe"]
            if not probe:
                continue
            status, why = probe_status(probe, alive=alive, tagged=tagged, settled=settled)
            rows.append({"scope": scope_id, "holder": probe["holder"], "status": status, "why": why})
            if status == "abandoned":
                scope["probe"] = None
                _history(scope, "abandoned", now, holder=probe["holder"], reason=why, generation=probe["generation"])
                prune(scope, now)
                changed.append((scope_id, probe, why))
        if changed:
            _save(store, record)
            _fault(faults, "crash-after-probe-abandoned")
            for scope_id, probe, why in changed:
                store.append_event(ABANDONED_EVENT, scope=scope_id, holder=probe["holder"], reason=why,
                                   generation=probe["generation"])
    return rows


# -- the operator's clear ----------------------------------------------------------------------------------------------

def _apply_clear(scope: dict[str, Any], intent: Mapping[str, Any], now: float) -> dict[str, Any] | None:
    """Apply one clear intent to *scope* exactly as authorized: it settles the generations up to the one it recorded,
    raises the floor to its time and drops a reservation granted before it — never more, never lowering an earlier
    settlement. Returns the dropped reservation."""
    before, generation = float(intent["before_epoch"]), int(intent["generation"])
    probe = scope["probe"]
    dropped = probe if probe and probe["granted_epoch"] <= before else None
    old = scope["cleared"] or {"generation": 0, "before_epoch": 0.0}
    scope["cleared"] = {"generation": max(int(old["generation"]), generation),
                        "before_epoch": max(float(old["before_epoch"]), before), "at": iso(before) or "",
                        "actor": scrub(intent.get("actor") or "operator", 80),
                        "reason": scrub(intent.get("reason") or "-", 300), "request": str(intent.get("request") or "?")}
    scope["floor_epoch"] = max(scope["floor_epoch"], before)
    scope["generation"] = max(scope["generation"], generation)  # a clear completed into a rebuilt (lower) counter
    if dropped:
        scope["probe"] = None
    _history(scope, "cleared", now, generation=generation, actor=scope["cleared"]["actor"],
             reason=scrub(scope["cleared"]["reason"], 200), holder=(dropped or {}).get("holder"))
    prune(scope, now)
    return dropped


def _intent_applies(scope: Mapping[str, Any], intent: Mapping[str, Any]) -> bool:
    cleared = scope["cleared"] or {}
    return cleared.get("request") != intent.get("request") \
        and float(intent["before_epoch"]) > float(cleared.get("before_epoch") or 0.0)


def _intents(events: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    found = []
    for event in events:
        before, generation = event.get("before_epoch"), event.get("generation")
        sound = (event.get("kind") in (CLEAR_INTENT_EVENT, CLEARED_EVENT), valid_scope(event.get("scope")),
                 isinstance(before, (int, float)) and not isinstance(before, bool),
                 isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0)
        if all(sound):
            found.append(event)
    return found


def clear(store: Any, scope_id: str, *, actor: str, reason: str, now: float, apply: bool = False,  # pylint: disable=too-many-arguments
          request: str | None = None, faults: set[str] | None = None) -> dict[str, Any]:
    """An explicit operator clear of *scope_id* (dry run unless *apply*): every observation recorded so far is settled
    as `cleared` (nothing observed before *now* is ever re-added) and a probe reservation granted so far is dropped
    (its holder's later release is unknown). Never implicit; distinct from an automatic recovery (`resolved`)."""
    _scope_arg(scope_id)
    if not str(reason).strip() or not str(actor).strip():
        raise ValueError("an operator clear needs an actor and a reason")
    record = load(store)
    scope = record.scopes.get(scope_id)
    seen = view(scope, now, record.rebuilt_epoch)
    preview = {"shown": redacted(scope_id), "state": seen.state, "until": iso(seen.until),  # redacted output only
               "unsettled": seen.unsettled, "generation": seen.generation, "source": describe(seen.source),
               "probe": (seen.probe or {}).get("holder"), "applied": False}
    if scope is None:
        return {**preview, "problem": "no such scope in the shared availability"}
    if not apply:
        return preview
    request = request or secrets.token_hex(8)
    with store.transaction():
        record = load(store)
        scope = record.scopes.get(scope_id)
        if scope is None:  # gone meanwhile (an operator's --new-key rebuild): decided again under the lock
            return {**preview, "problem": "no such scope in the shared availability"}
        if (scope["cleared"] or {}).get("request") == request:
            return {**preview, "applied": True, "request": request, "repeated": True}
        intent = {"scope": scope_id, "request": request, "before_epoch": float(now), "generation": scope["generation"],
                  "actor": scrub(actor, 80), "reason": scrub(reason, 300)}
        store.append_event(CLEAR_INTENT_EVENT, **intent)
        _fault(faults, "crash-after-clear-intent")
        dropped = _apply_clear(scope, intent, now)
        _save(store, record)
        _fault(faults, "crash-after-subscription-cleared")
        store.append_event(CLEARED_EVENT, **intent, dropped_probe=(dropped or {}).get("holder"))
    return {**preview, "applied": True, "request": request}


def pending_clears(store: Any, record: AvailabilityRecord) -> list[Mapping[str, Any]]:
    """The recorded clear intents *record* does not show yet (read-only; `complete_clears` applies them)."""
    return [i for i in _intents(store.events())
            if i["scope"] in record.scopes and _intent_applies(record.scopes[i["scope"]], i)]


def complete_clears(store: Any, *, now: float) -> list[str]:
    """Apply every recorded clear intent the record does not show yet (a crash came between the intent and its write)
    — each exactly as authorized (`_apply_clear`). Returns the request ids applied."""
    pending = _intents(store.events())
    applied: list[tuple[str, Mapping[str, Any], Any]] = []
    with store.transaction():
        record = load(store)
        for intent in pending:
            scope = record.scopes.get(intent["scope"])
            if scope is not None and _intent_applies(scope, intent):
                applied.append((intent["scope"], intent, _apply_clear(scope, intent, now)))
        if applied:
            _save(store, record)
            for scope_id, intent, dropped in applied:
                store.append_event(CLEARED_EVENT, **{k: intent.get(k) for k in (
                    "request", "before_epoch", "generation", "actor", "reason")}, scope=scope_id,
                                   dropped_probe=(dropped or {}).get("holder"), completed=True)
    return [str(intent["request"]) for _s, intent, _d in applied]


# -- corruption: rebuild -----------------------------------------------------------------------------------------------

def _replay(record: AvailabilityRecord, event: Mapping[str, Any], now: float) -> None:  # pylint: disable=too-many-branches
    """Apply one events.jsonl line to a record being rebuilt (incomplete or malformed lines are skipped). The
    generation counter is restored from EVERY generation the surviving events establish — observations, clears,
    recoveries, reservations, released or abandoned probes — so a lost observation event never leaves it below a
    settlement floor (a newer limit accepted afterwards would be taken for a settled one)."""
    kind, scope_id = event.get("kind"), event.get("scope")
    if not valid_scope(scope_id) or not str(kind).startswith("subscription-"):
        return
    scope = record.scopes.setdefault(scope_id, new_scope())
    probe = scope["probe"]
    if kind == OBSERVED_EVENT:
        obs = event.get("observation")
        if isinstance(obs, dict) and not observation_problem(obs) and obs["generation"] > 0 \
                and all(o["id"] != obs["id"] for o in scope["observations"]):
            scope["observations"].append(dict(obs))   # its generation: restored below, with every other one
    elif kind in (CLEAR_INTENT_EVENT, CLEARED_EVENT) and _intents([event]) and _intent_applies(scope, event):
        _apply_clear(scope, event, now)
    elif kind == RECOVERED_EVENT and isinstance(event.get("generation"), int) \
            and isinstance(event.get("before_epoch"), (int, float)):
        old = scope["resolved"] or {"generation": 0, "before_epoch": 0.0}
        scope["resolved"] = {"generation": max(int(old["generation"]), event["generation"]),
                             "before_epoch": max(float(old["before_epoch"]), float(event["before_epoch"])),
                             "at": iso(event["before_epoch"]) or "", "holder": str(event.get("holder") or "?")}
        scope["floor_epoch"] = max(scope["floor_epoch"], float(event["before_epoch"]))
        if probe and probe["holder"] == event.get("holder"):
            scope["probe"] = None
    elif kind == RESERVED_EVENT and not probe_problem(event.get("probe")) and event.get("probe"):
        scope["probe"] = dict(event["probe"])
    elif kind == STARTED_EVENT and probe and probe["holder"] == event.get("holder") \
            and not probe_problem({**probe, "started": event.get("started")}):
        probe["started"] = dict(event["started"])
    elif kind in (RELEASED_EVENT, ABANDONED_EVENT) and probe and probe["holder"] == event.get("holder"):
        scope["probe"] = None
    established = event.get("generation")
    if kind in (RELEASED_EVENT, ABANDONED_EVENT, RECOVERED_EVENT) and isinstance(established, int) \
            and not isinstance(established, bool) and established >= 0:
        scope["generation"] = max(scope["generation"], established)
    scope["generation"] = known_generation(scope)


def rebuild_record(events: Iterable[Mapping[str, Any]], items: Iterable[Sequence[Any]], *,
                   now: float) -> AvailabilityRecord:
    """A fresh record replayed from *events* in order (observations with their original generations, clears,
    recoveries, reservations), then the component evidence *items* — (scope, observation[, holder]) — under every
    acceptance rule: nothing at or below a settlement floor, a duplicate id changes nothing, and the probe of *holder*
    ends with its own run's limit (as `observe(..., holder=)`). Its `rebuilt_epoch` keeps every scope — also one nothing
    mentions — out of AVAILABLE until it is verified again."""
    record = AvailabilityRecord(rebuilt_epoch=float(now))
    for event in events:
        _replay(record, event, now)
    for item in items:
        scope_id, obs, holder = item[0], item[1], (item[2] if len(item) > 2 else "")
        if not valid_scope(scope_id) or observation_problem(dict(obs)):
            continue
        scope = record.scopes.setdefault(scope_id, new_scope())
        verdict = acceptance(scope, obs, now)
        if not verdict:
            scope["generation"] += 1
            scope["observations"].append({**obs, "generation": scope["generation"]})
            _history(scope, "observed", now, id=obs["id"], generation=scope["generation"],
                     component=obs["component"], until=obs["until"])
        probe = scope["probe"]
        if holder and verdict in ("", "duplicate") and probe and probe["holder"] == holder:
            scope["probe"] = None
            _history(scope, "probe-released", now, holder=holder, outcome="limit", generation=probe["generation"])
    for scope in record.scopes.values():
        prune(scope, now)
    return record


def _initialized_check(events: Sequence[Mapping[str, Any]]) -> str:
    """The key check the last `subscription-initialized` event recorded ('' : none)."""
    found = [str(e.get("key_check") or "") for e in events if e.get("kind") == INITIALIZED_EVENT]
    return found[-1] if found else ""


def diagnose(store: Any, events: Sequence[Mapping[str, Any]]) -> tuple[str, str, AvailabilityRecord | None]:
    """(the record's problem, the key's problem, the readable record) — '' : sound. Read-only."""
    record, record_problem = None, ""
    try:
        raw = store.load_record("subscription", RECORD_ID)
        if raw is None:
            record_problem = missing_problem(store, events)
        else:
            record = AvailabilityRecord.from_dict(raw)
    except StateDirError as exc:
        record_problem = str(exc)
    key_problem = ""
    try:
        if record is not None:
            checked_key(store.root, record.key_check, lambda: key_dependency(store, record.scopes, events))
        elif record_problem:  # the record cannot say which key: events.jsonl's last initialization can
            checked_key(store.root, _initialized_check(events), lambda: key_dependency(store, {}, events) or (
                "earlier shared state was recorded"))
    except SubscriptionKeyError as exc:
        key_problem = str(exc)
    return record_problem, key_problem, record


def _set_aside(path: Any, stamp: str) -> str:
    """Keep the file at *path* (a record or key an operator recovery replaces) as `<name>.aside-<stamp>`: a durable
    copy, written before anything replaces the original (which stays in place until then)."""
    aside = path.with_name(f"{path.name}{ASIDE}{stamp}")
    tmp = aside.with_name(f".{aside.name}.tmp")
    data = path.read_bytes() if not path.is_symlink() else os.readlink(path).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, aside)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return aside.name


def _original_probes(store: Any, readable: AvailabilityRecord | None) -> list[Any]:
    """Every probe reservation the ORIGINAL record still shows — its own ownership evidence, whatever events.jsonl kept:
    the readable record's (a key problem), or what an unreadable one still parses to (best effort: a reservation that
    is not sound is returned as it is, and `live_runs` treats it as live). A record that does not parse shows none."""
    if readable is not None:
        return [scope["probe"] for scope in readable.scopes.values() if scope["probe"]]
    try:
        raw = json.loads((directory(store.root) / f"{RECORD_ID}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    scopes = raw.get("scopes") if isinstance(raw, dict) else None
    return [scope.get("probe") for scope in (scopes.values() if isinstance(scopes, dict) else [])
            if isinstance(scope, dict) and scope.get("probe") is not None]


def _plan(store: Any, items: Sequence[Sequence[Any]], evidence: Callable[[Sequence[Mapping[str, Any]]], list[Any]],
          live: Callable[[Sequence[Mapping[str, Any]], Sequence[Any]], list[str]], now: float,
          new_key: bool) -> dict[str, Any]:
    """Everything a rebuild decides, from one read of the state (read-only)."""
    events = _events(store)
    record_problem, key_problem, readable = diagnose(store, events)
    plan: dict[str, Any] = {"record_problem": record_problem, "key_problem": key_problem, "readable": readable,
                            "events": events, "problem": ""}
    if new_key and not key_problem:
        plan["problem"] = "--new-key replaces only a missing, unreadable or mismatched scope key; this one is sound"
    elif not record_problem and not key_problem:
        plan["problem"] = "the shared availability record and its scope key are sound: nothing to rebuild"
    elif key_problem and not new_key:
        plan["problem"] = (f"{key_problem}. A rebuild never replaces the key: restore the matching scope.key from a "
                           "backup, or — when none exists — pass --new-key (every account then probes again)")
    if plan["problem"]:
        return plan
    replaced = [i for i, e in enumerate(events) if e.get("kind") == INITIALIZED_EVENT and e.get("replaced")]
    current = events[replaced[-1] + 1:] if replaced else events  # scopes of an earlier, replaced key match nothing
    found = [] if new_key else list(items) + evidence(current)
    fresh = AvailabilityRecord(rebuilt_epoch=float(now)) if new_key else rebuild_record(current, found, now=now)
    replayed = rebuild_record(current, [], now=now)
    probes = _original_probes(store, readable) + [s["probe"] for s in replayed.scopes.values() if s["probe"]]
    plan.update(fresh=fresh, evidence=len(found), live=live(events, probes))
    if plan["live"]:
        plan["problem"] = (f"covered runs or probes may still be active or starting ({', '.join(plan['live'][:5])}): "
                           "a rebuild needs a quiescent coordinator — pause and stop the Worker, let every foreground "
                           "launch end (or stop it), then rebuild")
    return plan


def live_runs(events: Sequence[Mapping[str, Any]], probes: Sequence[Any], *,
              tagged: Callable[[str, str], list[int]] = tagged_processes,
              alive: Callable[[Any], bool | None] = _alive) -> list[str]:
    """The holders of covered runs that may be active or starting (fail closed: ambiguous ownership counts as live):

      * a bound run (`subscription-run-admitted`, under the coordinator lock BEFORE its CLI starts) without its
        `subscription-run-settled` marker whose tagged processes live, or whose launching process (the one that bound
        it and starts the CLI) lives — between admission and process start no tagged child exists yet — or whose
        launching process is not recorded or cannot be judged;
      * a probe reservation (*probes*: the original record's and the replayed ones) that `probe_status` finds `active`
        (a live probe process or tagged process, or — not started yet — its live reserving process) or `unknown`; a
        reservation that is not sound is live too."""
    bound: dict[tuple[str, str], Mapping[str, Any]] = {}
    for event in events:
        key = (str(event.get("holder") or ""), str(event.get("run") or ""))
        if event.get("kind") == "subscription-run-admitted":
            bound[key] = event
        elif event.get("kind") == "subscription-run-settled":
            bound.pop(key, None)
    found = set()
    for (holder, _run), event in bound.items():
        tag, launcher = event.get("tag") or [], event.get("process")
        if len(tag) == 2 and tag[1] and tagged(str(tag[0]), str(tag[1])):
            found.add(holder)
        elif not isinstance(launcher, dict) or identity_problem(launcher) or alive(launcher) is not False:
            found.add(holder)
    for probe in probes:
        if probe_problem(probe) or not isinstance(probe, dict):
            found.add(str(probe.get("holder") if isinstance(probe, dict) else "") or "an unreadable reservation")
        elif probe_status(probe, alive=alive, tagged=tagged)[0] != "abandoned":
            found.add(str(probe["holder"]))
    return sorted(found)


def rebuild(store: Any, items: Iterable[Sequence[Any]] = (), *, now: float, apply: bool = False,  # pylint: disable=too-many-arguments,too-many-locals
            actor: str = "operator", reason: str = "", new_key: bool = False, quiescent: bool = False,
            evidence: Callable[[Sequence[Mapping[str, Any]]], list[Any]] | None = None,
            live: Callable[[Sequence[Mapping[str, Any]], Sequence[Any]], list[str]] | None = None,
            faults: set[str] | None = None) -> dict[str, Any]:
    """Operator recovery of an UNREADABLE or MISSING record — or, with *new_key*, of a lost scope key (a sound state is
    never rebuilt). Dry run unless *apply*; recorded with its *actor* and *reason*.

    The record is replayed from events.jsonl plus component evidence (*items*, and *evidence*(events): the durable,
    run-bound limits; subscription_runs.run_evidence). Applied only with the operator's confirmation that the
    coordinator is quiescent (*quiescent*: the Worker paused and stopped, no foreground Coordinator, planner, reviewer,
    smoke or task launch left), and refused — dry runs included — while a covered run or probe may still be active or
    starting (*live*; `live_runs`, over the ORIGINAL record's reservations too): a quiescent coordinator means no probe
    or limit is still in flight beyond the evidence, and no ownership is invalidated. Applied entirely under
    the coordinator lock, decided again there (a concurrent rebuild or recovery finds nothing left to do). Crash
    consistency: the unreadable original is copied aside first and stays in place, then ONE atomic replacement writes
    the rebuilt record — at no point is the record absent or readable-but-incomplete without `rebuilt_epoch`.
    *new_key*: a record with no scope (old scope ids cannot be matched under another key) and `rebuilt_epoch` — every
    account probes again — written BEFORE the old key is set aside and the new one created; rerun after a crash."""
    found = [tuple(i) for i in items]
    evidence = evidence or (lambda _events: [])
    live = live or live_runs
    plan = _plan(store, found, evidence, live, now, new_key)
    summary: dict[str, Any] = {"applied": False, "new_key": new_key, "unreadable": scrub(plan["record_problem"], 300),
                               "key": scrub(plan["key_problem"], 300), "live": plan.get("live", [])}
    if not plan["problem"] and apply and not quiescent:
        plan["problem"] = ("a rebuild is applied only on a quiescent coordinator: pause and stop the Worker, "
                           "confirm no foreground Coordinator, planner, reviewer, smoke or task launch remains active, "
                           "then pass --quiescent with --apply")
    if plan["problem"]:
        return {**summary, "problem": scrub(plan["problem"], 500)}
    fresh = plan["fresh"]
    summary["evidence"] = plan["evidence"]
    summary["scopes"] = {redacted(s): {"floor": iso(v["floor_epoch"]), "unsettled": len(counted(v)),
                                       "state": view(v, now, fresh.rebuilt_epoch).state}
                         for s, v in fresh.scopes.items()}
    if not apply:
        return summary
    with store.transaction():
        plan = _plan(store, found, evidence, live, now, new_key)  # decided again under the lock
        if plan["problem"]:
            return {**summary, "problem": scrub(plan["problem"], 500)}
        fresh, stamp, folder = plan["fresh"], utc_now().replace(":", ""), ensure_directory(store.root)
        path, key = folder / f"{RECORD_ID}.json", key_path(store.root)
        aside = _set_aside(path, stamp) if os.path.lexists(path) else ""
        _fault(faults, "crash-after-rebuild-aside")
        fresh_key = secrets.token_bytes(KEY_BYTES) if new_key else None
        if fresh_key is not None:
            fresh.key_check = key_check(fresh_key)
        else:
            fresh.key_check = key_check(checked_key(store.root, "", lambda: "") or b"") if os.path.lexists(key) else ""
        fresh.revision = (plan["readable"].revision if plan["readable"] is not None else 0) + 1
        fresh.updated_at = utc_now()
        atomic_write_json(path, fresh.to_dict())   # ONE replacement: the unreadable record never goes missing
        _fault(faults, "crash-after-rebuild-record")
        key_aside = ""
        if fresh_key is not None:
            if os.path.lexists(key):
                key_aside = _set_aside(key, stamp)
                os.unlink(key)
                _fault(faults, "crash-after-key-aside")
            store.append_event(INITIALIZED_EVENT, key_check=fresh.key_check, replaced=True)
            _fault(faults, "crash-after-subscription-initialized")
            write_key(store.root, fresh_key)
        store.append_event(REBUILT_EVENT, aside=aside, key_aside=key_aside, new_key=new_key,
                           scopes=sorted(fresh.scopes), evidence=plan["evidence"], rebuilt_epoch=fresh.rebuilt_epoch,
                           actor=scrub(actor, 80), reason=scrub(reason, 300))
    return {**summary, "applied": True, "aside": aside, "key_aside": key_aside}


# -- reports -----------------------------------------------------------------------------------------------------------

def report(record: AvailabilityRecord, now: float) -> list[dict[str, Any]]:
    """Each scope as people see it (redacted; never identity material)."""
    rows = []
    for scope_id, scope in sorted(record.scopes.items()):
        seen = view(scope, now, record.rebuilt_epoch)
        probe = seen.probe or {}
        rows.append({"scope": scope_id, "shown": redacted(scope_id), "state": seen.state, "until": iso(seen.until),
                     "until_epoch": seen.until, "generation": seen.generation, "unsettled": seen.unsettled,
                     "source": describe(seen.source), "reliable": (seen.source or {}).get("reliable"),
                     "reset_at": (seen.source or {}).get("reset_at"),
                     "limit_type": (seen.source or {}).get("limit_type"),
                     "probe": {k: probe.get(k) for k in ("holder", "generation", "granted_at")} if probe else None,
                     "probe_started": bool(probe.get("started")), "resolved": scope["resolved"],
                     "cleared": scope["cleared"], "rebuilt": bool(record.rebuilt_epoch)})
    return rows


__all__ = ["COMPONENTS", "admit", "clear", "complete_clears", "diagnose", "held", "initialize", "key_dependency",
           "live_runs",
           "load", "load_key", "missing_problem", "observe", "pending_clears",
           "probe_status", "rebuild", "rebuild_record", "reconcile", "recover_probes", "release", "release_holder",
           "report", "scope_for", "start_probe"]
