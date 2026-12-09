"""Issue #104 (B1): shared subscription availability — the authoritative record and its pure policy. The durable
operations that write it are subscription_ledger.py; whose subscription a scope is, subscription_scope.py.

The record `<state>/subscription/availability.json` (kind `subscription`, id `availability`; strict: another schema,
an unknown field or a malformed value is refused, and its callers fail closed) holds, per verified scope:

  observations  trusted limit observations (subscription_limit.claude_stream_limit: the CLI's own envelope), each
                with its source binding, the time the CLI reported it and `until` — a reliable reset within
                SHARED_HORIZON_SECONDS plus RESET_MARGIN_SECONDS, else the recheck interval (900 s) from then — and the
                GENERATION it was accepted as (scope `generation` counts them; never decremented or reused)
  resolved      the last automatic recovery: a successful probe settles every observation up to the generation it was
                authorized against (`generation`), and nothing observed before its reservation (`before_epoch`)
  cleared       the last explicit operator clear: every observation up to its generation, nothing observed before it
  floor_epoch   max(resolved / cleared `before_epoch`): nothing observed at or before it is ever (re-)added — a
                reconciliation cannot resurrect a resolved or cleared observation
  fold_epoch    pruning: an already expired observation observed at or before it is not added again (only the newest
                EXPIRED_KEEP expired unsettled observations are kept — far more than a real exhaustion produces —
                active ones always are, and so is the scope's state: its newest unsettled observation and its probe)
  probe         the single probe reservation (subscription_ledger: holder, component, subject, the generation it is
                authorized against, the reserving process, its process tags, its start) — or None
  history       the last HISTORY_KEEP lifecycle entries (observed, probe-reserved/started/released, abandoned,
                resolved, cleared); events.jsonl mirrors them after each write, with everything a rebuild needs
and, for the whole record, `rebuilt_epoch`: when an operator rebuilt it from events.jsonl (0: never). Rebuilt evidence
may be incomplete, so until a probe granted after the rebuild succeeds — or an operator clears — a scope is never
AVAILABLE (at least PROBE_DUE), also one the rebuild did not know.

State (`view`, from the record and the clock alone; nothing expires by itself in the file):
  COOLING    a counted (unsettled) observation's `until` lies ahead — no covered launch of the scope
  PROBING    no longer cooling, a probe reservation exists — only its holder may run; never a second probe while it
             is held (no lease time: the holder settles it, or subscription_ledger.recover_probes finds its processes
             gone)
  PROBE_DUE  no longer cooling, unsettled observations, no reservation — exactly one launch may reserve the probe
  AVAILABLE  no unsettled observation

Overlapping observations: the latest `until` wins; a later observation that ends earlier never shortens the cooldown.
Shared deferral writes nothing, so it never extends a cooldown — nor any component's local deadline: the 8-day horizon
only bounds how far a reported reset is believed (each component's own recovery deadline still ends its wait).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import StateDirError
from .subscription_limit import MIN_RECHECK_SECONDS, RESET_MARGIN_SECONDS, SubscriptionLimit, iso, retry_at, scrub
from .subscription_scope import redacted, valid_scope

AVAILABILITY_SCHEMA = 1
RECORD_ID = "availability"
SHARED_HORIZON_SECONDS = 8 * 86400   # a reported reset further away is not believed (the fallback interval applies)
SETTLED_KEEP = 50                    # settled observations kept for audit (older ones lie under `floor_epoch`)
EXPIRED_KEEP = 500                   # expired unsettled observations kept (older ones fold into `fold_epoch`)
HISTORY_KEEP = 50                    # lifecycle entries per scope (events.jsonl mirrors every one)
COMPONENTS = ("task", "planning", "review", "smoke")
AVAILABLE, COOLING, PROBE_DUE, PROBING = "AVAILABLE", "COOLING", "PROBE_DUE", "PROBING"
ALLOW, DEFER, PROBE = "allow", "defer", "probe"
HISTORY_KINDS = ("observed", "probe-reserved", "probe-started", "probe-released", "abandoned", "resolved", "cleared")
HOLDER = re.compile(r"^(task|planning|review|smoke):[^\s\x00-\x1f\x7f]{1,240}$")
TAG_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,40}$")
TAG_VALUE = re.compile(r"^[A-Za-z0-9._-]{4,120}$")
_RECORD_FIELDS = frozenset({"schema_version", "id", "scopes", "updated_at", "revision", "rebuilt_epoch", "key_check"})
KEY_CHECK = re.compile(r"^kc1-[0-9a-f]{24}$")  # Review fix: which scope key the record's scope ids were derived under
_SCOPE_KEYS = frozenset({"generation", "observations", "floor_epoch", "fold_epoch", "resolved", "cleared", "probe",
                         "history"})
_OBSERVATION_KEYS = frozenset({"id", "generation", "component", "subject", "observed_at", "observed_epoch", "until",
                               "until_epoch", "reliable", "reset_at", "reset_source", "limit_type", "message",
                               "evidence", "recorded_by"})
_RESOLVED_KEYS = frozenset({"generation", "before_epoch", "at", "holder"})
_CLEARED_KEYS = frozenset({"generation", "before_epoch", "at", "actor", "reason", "request"})
_PROBE_KEYS = frozenset({"holder", "component", "subject", "generation", "granted_at", "granted_epoch", "reserver",
                         "tags", "started"})
_STARTED_KEYS = frozenset({"at", "process", "tags"})
_IDENTITY_KEYS = frozenset({"pid", "start_ticks", "boot_id"})


# -- the record ------------------------------------------------------------------------------------------------------

def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _text(value: Any, empty: bool = True) -> bool:
    return isinstance(value, str) and (empty or bool(value))


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def identity_problem(data: Any) -> str:
    """Why a recorded process identity is malformed ('' : it is sound)."""
    if not isinstance(data, dict) or set(data) != _IDENTITY_KEYS or not _count(data["pid"]) \
            or not _count(data["start_ticks"]) or not _text(data["boot_id"]):
        return "a malformed process identity"
    return ""


def tags_problem(tags: Any) -> str:
    """Why recorded process tags are malformed ('' : they are sound): [[ENV_NAME, value], ...]."""
    if not isinstance(tags, list) or not all(isinstance(t, list) and len(t) == 2 and _text(t[0]) and _text(t[1])
                                             and TAG_NAME.match(t[0]) and TAG_VALUE.match(t[1]) for t in tags):
        return "malformed process tags"
    return ""


def observation_problem(obs: Any) -> str:
    """Why a recorded observation is malformed ('' : it is sound)."""
    if not isinstance(obs, dict) or set(obs) != _OBSERVATION_KEYS:
        return "an observation has missing or unknown fields"
    sound = (_text(obs["id"], False), _count(obs["generation"]), obs["component"] in COMPONENTS,
             all(_text(obs[k]) for k in ("subject", "observed_at", "until", "reset_source", "limit_type", "message",
                                          "recorded_by")),
             _num(obs["observed_epoch"]) and _num(obs["until_epoch"]) and obs["until_epoch"] > obs["observed_epoch"],
             isinstance(obs["reliable"], bool), obs["reset_at"] is None or _text(obs["reset_at"]),
             isinstance(obs["evidence"], list) and all(_text(e) for e in obs["evidence"]))
    return "" if all(sound) else f"observation {obs.get('id')!r} is malformed"


def _settlement_problem(data: Any, keys: frozenset[str], name: str) -> str:
    if data is None:
        return ""
    if not isinstance(data, dict) or set(data) != keys or not _count(data["generation"]) \
            or not _num(data["before_epoch"]) or not all(_text(data[k]) for k in keys - {"generation", "before_epoch"}):
        return f"`{name}` is malformed"
    return ""


def probe_problem(probe: Any) -> str:
    """Why a recorded probe reservation is malformed ('' : it is sound, or there is none). A reservation whose
    ownership cannot be read makes the whole record unreadable: fail closed."""
    if probe is None:
        return ""
    if not isinstance(probe, dict) or set(probe) != _PROBE_KEYS:
        return "the probe reservation has missing or unknown fields"
    holder = probe["holder"]
    sound = (_text(holder) and bool(HOLDER.match(holder)), probe["component"] in COMPONENTS,
             _text(holder) and holder.startswith(f"{probe['component']}:"), _text(probe["subject"]),
             _count(probe["generation"]), _text(probe["granted_at"]), _num(probe["granted_epoch"]))
    if not all(sound):
        return "the probe reservation is malformed"
    started = probe["started"]
    if started is not None and (not isinstance(started, dict) or set(started) != _STARTED_KEYS
                                or not _text(started["at"])):
        return "the probe reservation's start is malformed"
    problems = [identity_problem(probe["reserver"]), tags_problem(probe["tags"])]
    if started:
        problems += [identity_problem(started["process"]), tags_problem(started["tags"])]
    return next((f"the probe reservation is malformed ({p})" for p in problems if p), "")


def scope_problem(scope: Any) -> str:
    """Why one scope's entry is malformed ('' : it is sound)."""
    if not isinstance(scope, dict) or set(scope) != _SCOPE_KEYS:
        return "a scope entry has missing or unknown fields"
    if not _count(scope["generation"]) or not _num(scope["floor_epoch"]) or not _num(scope["fold_epoch"]) \
            or not isinstance(scope["observations"], list) or not isinstance(scope["history"], list):
        return "a scope entry is malformed"
    problems = [observation_problem(o) for o in scope["observations"]]
    ids = [o.get("id") for o in scope["observations"] if isinstance(o, dict)]
    generations = [o.get("generation") for o in scope["observations"] if isinstance(o, dict)]
    problems += ["duplicate observation ids" if len(set(ids)) != len(ids) else "",
                 "an observation generation beyond the scope's" if any(
                     _count(g) and g > scope["generation"] for g in generations) else "",
                 _settlement_problem(scope["resolved"], _RESOLVED_KEYS, "resolved"),
                 _settlement_problem(scope["cleared"], _CLEARED_KEYS, "cleared"), probe_problem(scope["probe"])]
    if not any(problems):  # a settlement or reservation of a generation the scope never reached: a new limit could be
        problems.append("a settlement or reservation generation beyond the scope's" if known_generation(scope)  # taken
                        > scope["generation"] else "")                                              # for a settled one
    problems += ["a history entry is malformed" for h in scope["history"]
                 if not isinstance(h, dict) or h.get("kind") not in HISTORY_KINDS or not _text(h.get("at"))
                 or not all(_scalar(v) for v in h.values())]
    return next((p for p in problems if p), "")


@dataclass
class AvailabilityRecord:
    """The shared availability (kind `subscription`, id `availability`)."""

    id: str = RECORD_ID
    scopes: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: str = ""
    revision: int = 0
    rebuilt_epoch: float = 0.0   # when an operator rebuilt the record (0: never); see the module docstring
    key_check: str = ""          # subscription_scope.key_check of the key its scope ids use ('' : none recorded yet)

    def to_dict(self) -> dict[str, Any]:
        """Deterministic JSON form."""
        return {"schema_version": AVAILABILITY_SCHEMA, "id": self.id, "scopes": self.scopes,
                "updated_at": self.updated_at, "revision": self.revision, "rebuilt_epoch": self.rebuilt_epoch,
                "key_check": self.key_check}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AvailabilityRecord":
        """Strict: another schema, unknown fields or a malformed value are refused (StateDirError: fail closed)."""
        if not isinstance(data, Mapping):
            raise StateDirError("subscription availability record is not an object")
        if data.get("schema_version") != AVAILABILITY_SCHEMA:
            raise StateDirError(f"subscription availability: unsupported schema {data.get('schema_version')!r}")
        unknown = sorted(set(data) - _RECORD_FIELDS)
        rebuilt, check = data.get("rebuilt_epoch", 0.0), data.get("key_check", "")
        sound = (not unknown, data.get("id") == RECORD_ID, _count(data.get("revision")), _text(data.get("updated_at")),
                 isinstance(data.get("scopes"), dict), _num(rebuilt) and rebuilt >= 0,
                 check == "" or (isinstance(check, str) and bool(KEY_CHECK.match(check))))
        if not all(sound):
            raise StateDirError(f"subscription availability record is malformed (unknown fields {unknown})")
        for scope, entry in data["scopes"].items():
            problem = "an invalid scope id" if not valid_scope(scope) else scope_problem(entry)
            if problem:
                raise StateDirError(f"subscription availability record: {redacted(scope)}: {problem}")
        return cls(scopes=dict(data["scopes"]), updated_at=data["updated_at"], revision=data["revision"],
                   rebuilt_epoch=float(data.get("rebuilt_epoch", 0.0)), key_check=str(check))


def new_scope() -> dict[str, Any]:
    """An empty scope entry."""
    return {"generation": 0, "observations": [], "floor_epoch": 0.0, "fold_epoch": 0.0, "resolved": None,
            "cleared": None, "probe": None, "history": []}


# -- observations ----------------------------------------------------------------------------------------------------

def observation_id(component: str, *parts: Any) -> str:
    """A deterministic observation id from its source binding (the run's own identity: run directory, process tag or
    attempt-log position), so a re-recording is recognized as the same observation."""
    if component not in COMPONENTS or not parts:
        raise ValueError(f"an observation id needs a known component and a binding ({component!r})")
    return ":".join([component, *(str(p) for p in parts)])


def observation(limit: SubscriptionLimit, observed_at: float, *, interval_seconds: float, obs_id: str,  # pylint: disable=too-many-arguments
                component: str, subject: str, recorded_by: str) -> dict[str, Any]:
    """One trusted observation of *limit*, reported by the CLI at *observed_at* (epoch), with its `until`: a reliable
    reset within SHARED_HORIZON_SECONDS plus RESET_MARGIN_SECONDS, else *interval_seconds* (at least
    MIN_RECHECK_SECONDS) from *observed_at*. Its generation is assigned when it is accepted."""
    until, reliable = retry_at(limit.reset_at, observed_at, interval_seconds=max(interval_seconds, MIN_RECHECK_SECONDS),
                               horizon_seconds=SHARED_HORIZON_SECONDS, margin_seconds=RESET_MARGIN_SECONDS)
    obs = {"id": obs_id, "generation": 0, "component": component, "subject": scrub(subject, 200),
           "observed_at": iso(observed_at) or "", "observed_epoch": float(observed_at), "until": iso(until) or "",
           "until_epoch": float(until), "reliable": reliable, "reset_at": iso(limit.reset_at) if reliable else None,
           "reset_source": limit.reset_source if reliable else "", "limit_type": scrub(limit.limit_type, 40),
           "message": scrub(limit.message, 300), "evidence": [scrub(e, 80) for e in limit.evidence[:8]],
           "recorded_by": scrub(recorded_by, 40)}
    problem = observation_problem(obs)
    if problem:
        raise ValueError(problem)
    return obs


def known_generation(scope: Mapping[str, Any]) -> int:
    """The newest generation anything in *scope* establishes: its counter, an observation, a settlement (`resolved`,
    `cleared`) or the probe reservation. A sound scope's counter is never below it (scope_problem), so an accepted
    observation — the counter plus one — is newer than every settlement floor and never counted as settled."""
    found = [int(scope.get("generation") or 0), settled_generation(scope),
             int((scope.get("probe") or {}).get("generation") or 0)]
    found += [int(o.get("generation") or 0) for o in scope.get("observations") or [] if isinstance(o, dict)]
    return max(found)


def settled_generation(scope: Mapping[str, Any]) -> int:
    """The newest generation settled by a successful probe or an operator clear (0: none)."""
    return max(int((scope.get(k) or {}).get("generation") or 0) for k in ("resolved", "cleared"))


def counted(scope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The unsettled observations (the ones a cooldown is made of)."""
    floor = settled_generation(scope)
    return [o for o in scope.get("observations") or [] if o["generation"] > floor]


def acceptance(scope: Mapping[str, Any], obs: Mapping[str, Any], now: float) -> str:
    """Whether *obs* is added: '' (accepted), `duplicate` (the same observation is already recorded), `superseded`
    (observed at or before a successful probe's reservation or an operator clear: never resurrected) or `folded` (an
    expired observation no newer than the ones pruning dropped)."""
    if any(o["id"] == obs["id"] for o in scope.get("observations") or []):
        return "duplicate"
    if obs["observed_epoch"] <= scope["floor_epoch"]:
        return "superseded"
    if obs["until_epoch"] <= now and obs["observed_epoch"] <= scope["fold_epoch"]:
        return "folded"
    return ""


def prune(scope: dict[str, Any], now: float) -> None:
    """Bound the entry: the newest SETTLED_KEEP settled observations (all of them lie under `floor_epoch`), every
    active unsettled one, the newest EXPIRED_KEEP expired unsettled ones (older ones raise `fold_epoch`), the newest
    HISTORY_KEEP history entries."""
    floor = settled_generation(scope)
    obs = sorted(scope["observations"], key=lambda o: o["generation"])
    settled = [o for o in obs if o["generation"] <= floor][-SETTLED_KEEP:]
    expired = [o for o in obs if o["generation"] > floor and o["until_epoch"] <= now]
    dropped, expired = expired[:-EXPIRED_KEEP], expired[-EXPIRED_KEEP:]
    if dropped:
        scope["fold_epoch"] = max(scope["fold_epoch"], *(o["observed_epoch"] for o in dropped))
    active = [o for o in obs if o["generation"] > floor and o["until_epoch"] > now]
    scope["observations"] = sorted([*settled, *expired, *active], key=lambda o: o["generation"])
    scope["history"] = scope["history"][-HISTORY_KEEP:]


# -- state and admission ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class View:  # pylint: disable=too-many-instance-attributes
    """A scope's state at one instant (`view`)."""

    state: str
    until: float | None = None             # COOLING: the end of the cooldown
    generation: int = 0                    # the scope's newest generation
    source: dict[str, Any] | None = None   # the observation the cooldown ends with (COOLING), else the newest unsettled
    probe: dict[str, Any] | None = None
    unsettled: int = 0


def view(scope: Mapping[str, Any] | None, now: float, unverified_since: float = 0.0) -> View:
    """The state of *scope* at *now* (see the module docstring). *unverified_since*: the record's `rebuilt_epoch` — a
    scope that has not been verified since (no successful probe granted, no operator clear after it) is never
    AVAILABLE."""
    unverified = unverified_since > (float(scope["floor_epoch"]) if scope else 0.0)
    if not scope:
        return View(PROBE_DUE if unverified else AVAILABLE)
    open_obs = counted(scope)
    generation, probe = int(scope["generation"]), scope.get("probe")
    if not open_obs:
        return View(PROBING if probe else PROBE_DUE if unverified else AVAILABLE, generation=generation, probe=probe)
    source = max(open_obs, key=lambda o: (o["until_epoch"], o["generation"]))
    if source["until_epoch"] > now:
        return View(COOLING, source["until_epoch"], generation, source, probe, len(open_obs))
    newest = max(open_obs, key=lambda o: o["generation"])
    return View(PROBING if probe else PROBE_DUE, None, generation, newest, probe, len(open_obs))


@dataclass(frozen=True)
class Admission:
    """Whether a covered launch of the scope may start: `allow`, `defer` (until `until`, or — None — until a probe
    in progress is settled) or `probe` (it may start as the single probe: it must hold the reservation)."""

    verdict: str
    state: str
    reason: str = ""
    until: float | None = None
    generation: int = 0
    holder: str = ""
    scope: str = ""          # B5: the scope a preliminary check decided for (reports; never identity material)


def describe(obs: Mapping[str, Any] | None) -> str:
    """Where an observation came from, for people."""
    if not obs:
        return "-"
    return f"{obs['component']} {obs['subject']} at {obs['observed_at']}"


def admission(scope: Mapping[str, Any] | None, holder: str, now: float, unverified_since: float = 0.0) -> Admission:
    """The pure admission decision for a launch identified as *holder* (see the module docstring)."""
    seen = view(scope, now, unverified_since)
    if seen.state == AVAILABLE:
        return Admission(ALLOW, AVAILABLE, generation=seen.generation)
    if seen.state == COOLING:
        return Admission(DEFER, COOLING, f"the Claude Code subscription is exhausted until {iso(seen.until)} "
                                         f"(reported by {describe(seen.source)})", seen.until, seen.generation)
    probe = seen.probe or {}
    if seen.state == PROBING and probe.get("holder") != holder:
        return Admission(DEFER, PROBING, f"a probe of the Claude Code subscription is in progress "
                                         f"({probe.get('holder')}, since {probe.get('granted_at')}); no second probe "
                                         "starts",
                         None, seen.generation, str(probe.get("holder")))
    return Admission(PROBE, seen.state, "the cooldown is over: this launch is the single probe of the subscription",
                     None, int(probe.get("generation", seen.generation)), holder)
